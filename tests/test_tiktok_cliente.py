"""
Spec 002 (canal TikTok), T2: cliente HTTP hacia NeuroAPI.

Sin red: el cliente REAL corre sobre `httpx.MockTransport`, así que lo que se
comprueba es la petición que de verdad saldría (NF17 CA1, NF6, RF-3 CA5/CA9).
"""

import json
import logging
import re
from pathlib import Path

import httpx
import pytest

from config import settings
from services import tiktok_cliente as tc
from services import tiktok_reglas as reglas

BASE = "https://neuro.test/api/v1"
RAIZ = f"{BASE}/neuroapi/tiktok"
CLAVE = "clave-de-prueba-no-real"
SECRETO_CUERPO = "CUERPO-SECRETO-DEL-PROVEEDOR"


@pytest.fixture(autouse=True)
def _config(monkeypatch):
    monkeypatch.setattr(settings, "NEUROAPI_API_BASE_URL", BASE)
    monkeypatch.setattr(settings, "NEUROAPI_TIKTOK_KEY", CLAVE)
    monkeypatch.setattr(settings, "NEUROAPI_TIKTOK_WEBHOOK_SECRET", "secreto-global")
    monkeypatch.setattr(settings, "TIKTOK_SELECTOR_CUENTA", "cabecera:x-tiktok-account")
    monkeypatch.setattr(settings, "TIKTOK_UNA_CUENTA_POR_CLAVE", False)
    monkeypatch.setattr(settings, "TIKTOK_TIMEOUT_SEGUNDOS", 15)


class Servidor:
    """Transporte falso: registra cada petición y responde lo programado."""

    def __init__(self, status: int = 200, cuerpo=None, excepcion: Exception | None = None):
        self.status = status
        self.cuerpo = cuerpo if cuerpo is not None else {"success": True, "data": {"comment_id": "nuevo", "status": "PUBLISHED"}}
        self.excepcion = excepcion
        self.peticiones: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.peticiones.append(request)
        if self.excepcion:
            raise self.excepcion
        if isinstance(self.cuerpo, (bytes, str)):
            return httpx.Response(self.status, content=self.cuerpo)
        return httpx.Response(self.status, json=self.cuerpo)

    def cliente(self) -> tc.ClienteHttp:
        return tc.ClienteHttp(transport=httpx.MockTransport(self))

    @property
    def ultima(self) -> httpx.Request:
        return self.peticiones[-1]


# Las cinco rutas con selector: (nombre, llamada, método, ruta bajo la base)
CINCO = [
    ("videos", lambda c, cuenta: c.listar_videos(cuenta, max_count=20, cursor=None), "GET", "/videos"),
    ("comentarios", lambda c, cuenta: c.listar_comentarios(cuenta, "v1", cursor=None), "GET", "/comments"),
    ("respuestas", lambda c, cuenta: c.listar_respuestas(cuenta, "v1", "c1"), "GET", "/comments/c1/replies"),
    ("responder", lambda c, cuenta: c.responder(cuenta, "v1", "c1", "hola"), "POST", "/comments/reply"),
    ("moderar", lambda c, cuenta: c.moderar(cuenta, "v1", "c1", "HIDE"), "POST", "/comments/hide"),
]
IDS_CINCO = [c[0] for c in CINCO]


def _json_de(peticion: httpx.Request) -> dict:
    return json.loads(peticion.content) if peticion.content else {}


def _selector_visto(peticion: httpx.Request, ubicacion: str, nombre: str):
    if ubicacion == "cabecera":
        return peticion.headers.get(nombre)
    if ubicacion == "consulta":
        return peticion.url.params.get(nombre)
    return _json_de(peticion).get(nombre)


# ------------------------------------------------------------ las cinco rutas
@pytest.mark.parametrize("nombre, llamar, metodo, ruta", CINCO, ids=IDS_CINCO)
async def test_la_url_cuelga_de_la_base_de_neuroapi_y_lleva_la_clave(nombre, llamar, metodo, ruta):
    servidor = Servidor()
    await llamar(servidor.cliente(), "cuenta-A")
    assert len(servidor.peticiones) == 1
    peticion = servidor.ultima
    assert peticion.method == metodo
    assert str(peticion.url).split("?")[0] == RAIZ + ruta
    assert peticion.headers["x-api-key"] == CLAVE


@pytest.mark.parametrize("nombre, llamar, metodo, ruta", CINCO, ids=IDS_CINCO)
@pytest.mark.parametrize(
    "selector, ubicacion, campo",
    [
        ("cabecera:x-tiktok-account", "cabecera", "x-tiktok-account"),
        ("consulta:account", "consulta", "account"),
        ("cuerpo:cuenta_tiktok", "cuerpo", "cuenta_tiktok"),
    ],
)
async def test_el_selector_va_donde_dice_la_configuracion(
    monkeypatch, nombre, llamar, metodo, ruta, selector, ubicacion, campo
):
    monkeypatch.setattr(settings, "TIKTOK_SELECTOR_CUENTA", selector)
    servidor = Servidor()
    await llamar(servidor.cliente(), "cuenta-A")
    assert _selector_visto(servidor.ultima, ubicacion, campo) == "cuenta-A"
    # y solo ahí
    otras = {"cabecera", "consulta", "cuerpo"} - {ubicacion}
    for otra in otras:
        assert _selector_visto(servidor.ultima, otra, campo) in (None, "")


@pytest.mark.parametrize("nombre, llamar, metodo, ruta", CINCO, ids=IDS_CINCO)
@pytest.mark.parametrize("selector", ["cabecera:x-cuenta", "consulta:cuenta", "cuerpo:cuenta"])
async def test_dos_cuentas_distintas_nunca_intercambian_selector(
    monkeypatch, nombre, llamar, metodo, ruta, selector
):
    monkeypatch.setattr(settings, "TIKTOK_SELECTOR_CUENTA", selector)
    ubicacion, campo = selector.split(":")
    servidor = Servidor()
    cliente = servidor.cliente()
    await llamar(cliente, "cuenta-A")
    await llamar(cliente, "cuenta-B")
    await llamar(cliente, "cuenta-A")
    vistos = [_selector_visto(p, ubicacion, campo) for p in servidor.peticiones]
    assert vistos == ["cuenta-A", "cuenta-B", "cuenta-A"]
    for p in servidor.peticiones:
        assert b"cuenta-A" not in p.content or b"cuenta-B" not in p.content


@pytest.mark.parametrize("nombre, llamar, metodo, ruta", CINCO, ids=IDS_CINCO)
@pytest.mark.parametrize("selector", ["", "   ", "invento", "cabecera:", "otro:x"])
async def test_sin_selector_valido_no_sale_ninguna_peticion(monkeypatch, nombre, llamar, metodo, ruta, selector):
    monkeypatch.setattr(settings, "TIKTOK_SELECTOR_CUENTA", selector)
    servidor = Servidor()
    with pytest.raises(tc.SelectorNoConfigurado):
        await llamar(servidor.cliente(), "cuenta-A")
    assert servidor.peticiones == []


@pytest.mark.parametrize("nombre, llamar, metodo, ruta", CINCO, ids=IDS_CINCO)
async def test_modo_una_cuenta_por_clave_no_envia_selector(monkeypatch, nombre, llamar, metodo, ruta):
    monkeypatch.setattr(settings, "TIKTOK_SELECTOR_CUENTA", "")
    monkeypatch.setattr(settings, "TIKTOK_UNA_CUENTA_POR_CLAVE", True)
    servidor = Servidor()
    await llamar(servidor.cliente(), "cuenta-A")
    assert len(servidor.peticiones) == 1
    peticion = servidor.ultima
    assert "cuenta-A" not in str(peticion.url)
    assert b"cuenta-A" not in peticion.content
    assert "cuenta-A" not in " ".join(peticion.headers.values())


def test_aplicar_selector_escribe_solo_en_el_lugar_configurado(monkeypatch):
    monkeypatch.setattr(settings, "TIKTOK_SELECTOR_CUENTA", "consulta:acct")
    cabeceras, consulta, cuerpo = {}, {}, {}
    tc.aplicar_selector("cuenta-A", cabeceras, consulta, cuerpo)
    assert (cabeceras, consulta, cuerpo) == ({}, {"acct": "cuenta-A"}, {})


def test_aplicar_selector_sin_configurar_lanza(monkeypatch):
    monkeypatch.setattr(settings, "TIKTOK_SELECTOR_CUENTA", "")
    with pytest.raises(tc.SelectorNoConfigurado):
        tc.aplicar_selector("cuenta-A", {}, {}, {})


# --------------------------------------------------------- /auth-url y webhooks
async def test_auth_url_no_lleva_webhook_secret_ni_account_id():
    servidor = Servidor(cuerpo={"success": True, "data": {"auth_url": "https://t.example/a", "state": "s1"}})
    res = await servidor.cliente().crear_auth_url("https://app.test/portal/canales")
    peticion = servidor.ultima
    assert (res.auth_url, res.state) == ("https://t.example/a", "s1")
    assert str(peticion.url).split("?")[0] == RAIZ + "/auth-url"
    assert dict(peticion.url.params) == {"return_url": "https://app.test/portal/canales"}
    textos = str(peticion.url) + peticion.content.decode() + json.dumps(dict(peticion.headers))
    assert "webhook_secret" not in textos
    assert "account_id" not in textos
    assert "secreto-global" not in textos
    assert peticion.headers["x-api-key"] == CLAVE
    assert "x-tiktok-account" not in peticion.headers


async def test_auth_url_sin_datos_devuelve_vacios_para_que_el_servicio_decida():
    servidor = Servidor(cuerpo={"success": False})
    res = await servidor.cliente().crear_auth_url("https://app.test/x")
    assert res.auth_url == "" and res.state == ""


async def test_registrar_webhook_envia_exactamente_account_id_url_y_secret():
    servidor = Servidor()
    await servidor.cliente().registrar_webhook("cuenta-A", "https://api.test/api/canales/tiktok/webhook", "sec")
    peticion = servidor.ultima
    assert peticion.method == "POST"
    assert str(peticion.url) == RAIZ + "/webhooks/api"
    assert _json_de(peticion) == {
        "account_id": "cuenta-A",
        "url": "https://api.test/api/canales/tiktok/webhook",
        "secret": "sec",
    }
    assert "x-tiktok-account" not in peticion.headers


async def test_listar_webhooks_no_lleva_selector_y_lee_la_lista():
    servidor = Servidor(cuerpo={"success": True, "data": [{"account_id": "A", "url": "https://x/y"}, {"nada": 1}]})
    res = await servidor.cliente().listar_webhooks()
    assert str(servidor.ultima.url) == RAIZ + "/webhooks"
    assert "x-tiktok-account" not in servidor.ultima.headers
    assert [(w.account_id, w.url) for w in res] == [("A", "https://x/y")]


async def test_listar_webhooks_acepta_la_lista_dentro_de_webhooks():
    servidor = Servidor(cuerpo={"data": {"webhooks": [{"account_id": "A", "url": "u"}]}})
    res = await servidor.cliente().listar_webhooks()
    assert [w.account_id for w in res] == ["A"]


# ------------------------------------------------------------ lectura de datos
async def test_listar_videos_parsea_y_no_guarda_portada():
    servidor = Servidor(
        cuerpo={
            "success": True,
            "data": {
                "videos": [
                    {"id": "v1", "title": "T", "cover_image_url": "https://x/c.jpg", "share_url": "https://x/v", "create_time": 1}
                ],
                "cursor": "sig",
                "has_more": True,
            },
        }
    )
    pagina = await servidor.cliente().listar_videos("cuenta-A", max_count=7, cursor="ini")
    assert dict(servidor.ultima.url.params) == {"max_count": "7", "cursor": "ini"}
    assert pagina.cursor == "sig" and pagina.has_more is True
    video = pagina.videos[0]
    assert (video.id, video.title, video.share_url, video.create_time) == ("v1", "T", "https://x/v", 1)
    assert not hasattr(video, "cover_image_url")


async def test_listar_comentarios_pide_respuestas_y_descarta_avatar():
    servidor = Servidor(
        cuerpo={
            "data": {
                "comments": [
                    {
                        "id": "c1", "video_id": "v1", "text": "hola", "create_time": 5, "like_count": 2,
                        "reply_count": 1, "status": "PUBLIC",
                        "user": {"open_id": "o1", "display_name": "Ana", "avatar_url": "https://x/a.jpg"},
                        "replies": [{"id": "c2", "video_id": "v1", "text": "r", "user": {"open_id": "o2"}}],
                    },
                    {"sin_id": True},
                ],
                "cursor": None,
                "has_more": False,
            }
        }
    )
    pagina = await servidor.cliente().listar_comentarios("cuenta-A", "v1", cursor=None)
    params = dict(servidor.ultima.url.params)
    assert params == {"video_id": "v1", "include_replies": "true"}
    assert len(pagina.comentarios) == 1
    c = pagina.comentarios[0]
    assert (c.id, c.video_id, c.text, c.like_count, c.reply_count, c.status) == ("c1", "v1", "hola", 2, 1, "PUBLIC")
    assert (c.open_id, c.display_name) == ("o1", "Ana")
    assert [x.id for x in c.replies] == ["c2"]
    assert not hasattr(c, "avatar_url")


async def test_listar_respuestas_escapa_el_id_y_lleva_el_video():
    servidor = Servidor(cuerpo={"data": {"comments": [{"id": "r1", "video_id": "v1", "text": "x"}]}})
    res = await servidor.cliente().listar_respuestas("cuenta-A", "v1", "a/b c")
    assert str(servidor.ultima.url).split("?")[0] == RAIZ + "/comments/a%2Fb%20c/replies"
    assert dict(servidor.ultima.url.params) == {"video_id": "v1"}
    assert [c.id for c in res] == ["r1"]


async def test_responder_y_moderar_envian_el_cuerpo_documentado():
    servidor = Servidor(cuerpo={"success": True, "data": {"comment_id": "nuevo", "status": "PUBLISHED"}})
    cliente = servidor.cliente()
    res = await cliente.responder("cuenta-A", "v1", "c1", "gracias")
    assert (res.comment_id, res.status) == ("nuevo", "PUBLISHED")
    assert _json_de(servidor.ultima) == {"video_id": "v1", "comment_id": "c1", "text": "gracias"}
    await cliente.moderar("cuenta-A", "v1", "c1", "UNHIDE")
    assert _json_de(servidor.ultima) == {"video_id": "v1", "comment_id": "c1", "action": "UNHIDE"}


async def test_responder_sin_id_devuelto_es_error_transitorio():
    servidor = Servidor(cuerpo={"success": True, "data": {}})
    with pytest.raises(tc.ErrorProveedor) as exc:
        await servidor.cliente().responder("cuenta-A", "v1", "c1", "hola")
    assert exc.value.clase == "transitorio"


async def test_moderar_rechaza_acciones_desconocidas_sin_enviar():
    servidor = Servidor()
    with pytest.raises(ValueError):
        await servidor.cliente().moderar("cuenta-A", "v1", "c1", "BORRAR")
    assert servidor.peticiones == []


# --------------------------------------------------------------------- errores
@pytest.mark.parametrize(
    "status, clase",
    [(400, "solicitud"), (401, "autorizacion"), (429, "limite"), (500, "transitorio"), (502, "transitorio"),
     (503, "transitorio"), (504, "transitorio")],
)
@pytest.mark.parametrize("nombre, llamar, metodo, ruta", CINCO, ids=IDS_CINCO)
async def test_errores_http_se_traducen_a_error_proveedor_con_la_clase_correcta(
    nombre, llamar, metodo, ruta, status, clase
):
    servidor = Servidor(status=status, cuerpo={"error": SECRETO_CUERPO})
    with pytest.raises(tc.ErrorProveedor) as exc:
        await llamar(servidor.cliente(), "cuenta-A")
    assert exc.value.clase == clase
    assert exc.value.status == status
    assert exc.value.endpoint in reglas.ENDPOINTS_CON_SELECTOR
    assert SECRETO_CUERPO not in str(exc.value) and SECRETO_CUERPO not in repr(exc.value)


@pytest.mark.parametrize(
    "nombre, llamar, metodo, ruta, endpoint",
    [
        ("videos", CINCO[0][1], "GET", "/videos", "/videos"),
        ("comentarios", CINCO[1][1], "GET", "/comments", "/comments"),
        ("respuestas", CINCO[2][1], "GET", "/x", "/comments/replies"),
        ("responder", CINCO[3][1], "POST", "/x", "/comments/reply"),
        ("moderar", CINCO[4][1], "POST", "/x", "/comments/hide"),
    ],
)
async def test_403_depende_del_endpoint(nombre, llamar, metodo, ruta, endpoint):
    servidor = Servidor(status=403)
    with pytest.raises(tc.ErrorProveedor) as exc:
        await llamar(servidor.cliente(), "cuenta-A")
    assert exc.value.endpoint == endpoint
    assert exc.value.clase == ("consulta_prohibida" if endpoint == "/videos" else "recurso")


@pytest.mark.parametrize("excepcion", [httpx.ReadTimeout("t"), httpx.ConnectTimeout("t"), httpx.ConnectError("c")])
async def test_tiempo_agotado_y_errores_de_conexion_son_transitorios(excepcion):
    servidor = Servidor(excepcion=excepcion)
    with pytest.raises(tc.ErrorProveedor) as exc:
        await servidor.cliente().listar_videos("cuenta-A", max_count=20, cursor=None)
    assert exc.value.clase == "transitorio" and exc.value.status is None


async def test_no_sigue_redirecciones():
    contador = {"n": 0}

    def manejar(request: httpx.Request) -> httpx.Response:
        contador["n"] += 1
        return httpx.Response(302, headers={"location": "https://otro.test/robar"})

    cliente = tc.ClienteHttp(transport=httpx.MockTransport(manejar))
    with pytest.raises(tc.ErrorProveedor):
        await cliente.listar_videos("cuenta-A", max_count=20, cursor=None)
    assert contador["n"] == 1


async def test_el_cuerpo_del_proveedor_no_aparece_en_el_log(caplog):
    caplog.set_level(logging.DEBUG)
    servidor = Servidor(status=500, cuerpo={"detalle": SECRETO_CUERPO})
    with pytest.raises(tc.ErrorProveedor):
        await servidor.cliente().responder("cuenta-A", "v1", "c1", "texto-del-comentario")
    servidor_ok = Servidor(cuerpo={"data": {"comment_id": "n", "status": "PUBLISHED", "eco": SECRETO_CUERPO}})
    await servidor_ok.cliente().responder("cuenta-A", "v1", "c1", "texto-del-comentario")
    assert SECRETO_CUERPO not in caplog.text
    assert "texto-del-comentario" not in caplog.text
    assert CLAVE not in caplog.text
    assert "secreto-global" not in caplog.text


async def test_respuesta_exitosa_que_no_es_json_es_transitoria():
    servidor = Servidor(status=200, cuerpo="<html>no soy json</html>")
    with pytest.raises(tc.ErrorProveedor) as exc:
        await servidor.cliente().listar_videos("cuenta-A", max_count=20, cursor=None)
    assert exc.value.clase == "transitorio"


# ------------------------------------------------------------------------- DMs
@pytest.fixture
def llamadas_dm():
    return [
        lambda c: c.listar_conversaciones_dm("cuenta-A"),
        lambda c: c.enviar_dm_texto("cuenta-A", "destino", "hola"),
    ]


async def test_dm_503_con_el_codigo_es_no_disponible_aun(llamadas_dm):
    for llamar in llamadas_dm:
        servidor = Servidor(status=503, cuerpo={"success": False, "code": "TIKTOK_MESSAGING_PENDING_APPROVAL"})
        res = await llamar(servidor.cliente())
        assert res.no_disponible_aun is True


@pytest.mark.parametrize(
    "cuerpo",
    [{"success": False}, {"code": "OTRO"}, "no es json", b"", {"code": None}],
)
async def test_dm_503_sin_el_codigo_o_con_cuerpo_ilegible_es_transitorio(llamadas_dm, cuerpo):
    for llamar in llamadas_dm:
        servidor = Servidor(status=503, cuerpo=cuerpo)
        with pytest.raises(tc.ErrorProveedor) as exc:
            await llamar(servidor.cliente())
        assert exc.value.clase == "transitorio"


async def test_dm_exitoso_devuelve_los_datos(llamadas_dm):
    servidor = Servidor(cuerpo={"success": True, "data": {"conversaciones": []}})
    res = await llamadas_dm[0](servidor.cliente())
    assert res.no_disponible_aun is False


async def test_dm_usa_el_selector_de_cuenta():
    servidor = Servidor(cuerpo={"success": True, "data": {}})
    await servidor.cliente().listar_conversaciones_dm("cuenta-A")
    assert servidor.ultima.headers["x-tiktok-account"] == "cuenta-A"


def test_ningun_router_job_ni_servicio_llama_a_las_operaciones_de_dm():
    raiz = Path(__file__).resolve().parent.parent
    ofensores = []
    for carpeta in ("routers", "jobs", "services"):
        for archivo in (raiz / carpeta).rglob("*.py"):
            if archivo.name == "tiktok_cliente.py":
                continue
            fuente = archivo.read_text(encoding="utf-8")
            if re.search(r"listar_conversaciones_dm|enviar_dm_texto", fuente):
                ofensores.append(str(archivo.relative_to(raiz)))
    assert ofensores == []


# ------------------------------------------------------------------ N1 y fábrica
async def test_n1_pendiente_de_confirmar():
    """Documenta la puerta N1: el cliente real no sabe cómo obtener el account_id."""
    servidor = Servidor()
    with pytest.raises(tc.MecanismoNoConfirmado):
        await servidor.cliente().consultar_autorizacion("state-1")
    assert servidor.peticiones == []


def test_obtener_cliente_devuelve_una_sola_instancia_por_proceso(monkeypatch):
    monkeypatch.setattr(tc, "_cliente", None)
    a = tc.obtener_cliente()
    b = tc.obtener_cliente()
    assert a is b and isinstance(a, tc.ClienteHttp)
