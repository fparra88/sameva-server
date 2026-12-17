"""
Webhook propio de TikTok (spec 002, T4): RF-8, RF-9, RF-10, RF-11, RF-29 CA2,
NF4, NF5, NF8, NF10, NF12, NF17 CA6.

HTTP real contra `app` y BD real; sin red. `lanzar` (el agente) se captura con
`monkeypatch` y la emisión en tiempo real también: el agente llega en T7.
"""

import asyncio
import hashlib
import hmac
import json
import logging
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

import realtime
from config import settings
from main import app
from services import limite_publico, tiktok_agente, tiktok_webhook
from session import execute, fetch_all, fetch_one, fetch_value

URL = "/api/canales/tiktok/webhook"
SECRETO = "secreto-de-prueba-no-real"

pytestmark = pytest.mark.usefixtures("tiktok_habilitado")


# ------------------------------------------------------------ fixtures
@pytest.fixture(autouse=True)
def _limpiar_limite():
    limite_publico.reiniciar()
    yield
    limite_publico.reiniciar()


@pytest.fixture
def lanzados(monkeypatch):
    """Sustituye `lanzar`: guarda los ids de decisión que se habrían procesado."""
    ids: list = []
    monkeypatch.setattr(tiktok_agente, "lanzar", lambda decision_id: ids.append(decision_id))
    return ids


@pytest.fixture
def emisiones(monkeypatch):
    """Sustituye `emitir_tiktok`: guarda (tenant, evento, video, comentario)."""
    registro: list = []

    async def emitir(tenant_id, evento, video_id, comment_id):
        registro.append((tenant_id, evento, video_id, comment_id))

    monkeypatch.setattr(realtime, "emitir_tiktok", emitir)
    return registro


@pytest.fixture
async def http():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


def _firmar(cuerpo: bytes, secreto: str = SECRETO) -> str:
    return hmac.new(secreto.encode(), cuerpo, hashlib.sha256).hexdigest()


def _crudo(account_id: str, comment_id: str, **data) -> bytes:
    """Cuerpo con espacios y claves en orden distinto al que daría `json.dumps` simple."""
    base = {
        "video_id": "video-1",
        "comment_id": comment_id,
        "parent_comment_id": None,
        "text": "hola",
        "create_time": 1797328800,
        "user": {"open_id": "open-autor", "display_name": "Nombre Secreto"},
    }
    base.update(data)
    cuerpo = {"data": base, "account_id": account_id, "event": "tiktok.comment.created"}
    return json.dumps(cuerpo, indent=2, ensure_ascii=False).encode("utf-8")


def _cab(cuerpo: bytes, delivery_id=None, firma=None) -> dict:
    cab = {"content-type": "application/json", "x-neuroapi-signature": firma or _firmar(cuerpo)}
    if delivery_id is not None:
        cab["x-neuroapi-delivery-id"] = delivery_id
    return cab


async def _n(tabla: str, tenant_id) -> int:
    return await fetch_value(f"SELECT count(*) FROM {tabla} WHERE tenant_id = $1", tenant_id)


@pytest.fixture
async def cuenta(negocio_tiktok):
    return await negocio_tiktok["crear_cuenta"]()


# ------------------------------------------------------------ 1. orden y respuestas
async def test_sin_secreto_503(http, monkeypatch):
    monkeypatch.setattr(settings, "NEUROAPI_TIKTOK_WEBHOOK_SECRET", "")
    r = await http.post(URL, content=b"{}", headers=_cab(b"{}"))
    assert r.status_code == 503


async def test_canal_apagado_503(http, monkeypatch):
    monkeypatch.setattr(settings, "TIKTOK_CANAL_HABILITADO", False)
    cuerpo = b"{}"
    r = await http.post(URL, content=cuerpo, headers=_cab(cuerpo))
    assert r.status_code == 503
    assert r.json() == {"detail": "tiktok_no_configurado"}


async def test_413_por_content_length(http, monkeypatch):
    monkeypatch.setattr(settings, "TIKTOK_WEBHOOK_MAX_BYTES", 200)
    cuerpo = b"x" * 201
    r = await http.post(URL, content=cuerpo, headers=_cab(cuerpo))
    assert r.status_code == 413


async def test_413_por_chunks_sin_cabecera_y_sin_leer_de_mas(http, monkeypatch):
    monkeypatch.setattr(settings, "TIKTOK_WEBHOOK_MAX_BYTES", 50)
    leidos = 0

    async def flujo():
        nonlocal leidos
        for _ in range(500):
            leidos += 1
            yield b"x"

    r = await http.post(URL, content=flujo(), headers={"x-neuroapi-signature": "0" * 64})
    assert r.status_code == 413
    assert leidos <= 51  # nunca más de C3 + 1 bytes


async def test_firma_ausente_o_invalida_401_sin_registrar_id(http, cuenta, negocio_tiktok, lanzados):
    cuerpo = _crudo(cuenta["account_id"], "c-1")
    ident = str(uuid4())
    r1 = await http.post(URL, content=cuerpo, headers={"x-neuroapi-delivery-id": ident})
    r2 = await http.post(URL, content=cuerpo, headers=_cab(cuerpo, ident, firma="a" * 64))
    r3 = await http.post(URL, content=cuerpo + b" ", headers=_cab(cuerpo, ident))  # cuerpo alterado
    assert (r1.status_code, r2.status_code, r3.status_code) == (401, 401, 401)
    assert await _n("tiktok_entregas", negocio_tiktok["tenant_id"]) == 0
    assert await _n("tiktok_comentarios", negocio_tiktok["tenant_id"]) == 0
    assert lanzados == []


async def test_base64_rechazado(http, cuenta, negocio_tiktok):
    cuerpo = _crudo(cuenta["account_id"], "c-1")
    b64 = base64_de(cuerpo)
    r = await http.post(URL, content=cuerpo, headers=_cab(cuerpo, str(uuid4()), firma=b64))
    assert r.status_code == 401
    assert await _n("tiktok_comentarios", negocio_tiktok["tenant_id"]) == 0


def base64_de(cuerpo: bytes) -> str:
    import base64

    return base64.b64encode(hmac.new(SECRETO.encode(), cuerpo, hashlib.sha256).digest()).decode()


@pytest.mark.parametrize("variante", ["minusculas", "mayusculas", "prefijo", "prefijo_mayusculas"])
async def test_formatos_de_firma_aceptados(http, cuenta, negocio_tiktok, lanzados, emisiones, variante):
    cuerpo = _crudo(cuenta["account_id"], f"c-{variante}")
    firma = _firmar(cuerpo)
    firma = {
        "minusculas": firma,
        "mayusculas": firma.upper(),
        "prefijo": "sha256=" + firma,
        "prefijo_mayusculas": "sha256=" + firma.upper(),
    }[variante]
    r = await http.post(URL, content=cuerpo, headers=_cab(cuerpo, str(uuid4()), firma=firma))
    assert r.status_code == 200
    assert r.json() == {"recibido": True}
    assert await _n("tiktok_comentarios", negocio_tiktok["tenant_id"]) == 1


async def test_firma_sobre_bytes_originales_no_sobre_json_reserializado(
    http, cuenta, negocio_tiktok, lanzados
):
    # `_crudo` usa indent=2 y `data` antes que `account_id`: la firma solo vale para esos bytes.
    cuerpo = _crudo(cuenta["account_id"], "c-bytes")
    assert b"\n" in cuerpo and cuerpo.index(b'"data"') < cuerpo.index(b'"account_id"')
    r = await http.post(URL, content=cuerpo, headers=_cab(cuerpo, str(uuid4())))
    assert r.status_code == 200
    assert await _n("tiktok_comentarios", negocio_tiktok["tenant_id"]) == 1
    assert len(lanzados) == 1


# ------------------------------------------------------------ 2. límite por IP
async def test_limite_por_ip_solo_firmas_invalidas_y_xff_falsificado_no_bloquea_validas(
    http, cuenta, negocio_tiktok, monkeypatch, lanzados
):
    monkeypatch.setattr(settings, "TIKTOK_WEBHOOK_MAX_FIRMAS_INVALIDAS_MINUTO_IP", 3)
    monkeypatch.setattr(settings, "TIKTOK_PROXIES_CONFIANZA", "")
    malo = _crudo(cuenta["account_id"], "c-malo")
    for _ in range(3):
        r = await http.post(URL, content=malo, headers=_cab(malo, firma="b" * 64))
        assert r.status_code == 401
    r = await http.post(URL, content=malo, headers=_cab(malo, firma="b" * 64))
    assert r.status_code == 429
    assert int(r.headers["retry-after"]) >= 1

    # Misma IP, X-Forwarded-For falsificado y firma VÁLIDA: se procesa.
    bueno = _crudo(cuenta["account_id"], "c-bueno")
    cab = _cab(bueno, str(uuid4()))
    cab["x-forwarded-for"] = "203.0.113.50"
    r = await http.post(URL, content=bueno, headers=cab)
    assert r.status_code == 200
    assert await _n("tiktok_comentarios", negocio_tiktok["tenant_id"]) == 1
    # y la válida sin XFF también (la IP acumulada no la bloquea)
    otro = _crudo(cuenta["account_id"], "c-bueno-2")
    r = await http.post(URL, content=otro, headers=_cab(otro, str(uuid4())))
    assert r.status_code == 200


async def test_ip_sin_proxies_de_confianza_es_la_del_socket(http, monkeypatch):
    monkeypatch.setattr(settings, "TIKTOK_PROXIES_CONFIANZA", "")
    cuerpo = b"{}"
    cab = _cab(cuerpo, firma="c" * 64)
    cab["x-forwarded-for"] = "198.51.100.7, 10.0.0.1"
    r = await http.post(URL, content=cuerpo, headers=cab)
    assert r.status_code == 401
    claves = [k for k in limite_publico._golpes if k.startswith("tiktok_firma_invalida:")]
    assert claves == ["tiktok_firma_invalida:127.0.0.1"]


async def test_ip_con_proxy_de_confianza_usa_el_primer_xff(http, monkeypatch):
    monkeypatch.setattr(settings, "TIKTOK_PROXIES_CONFIANZA", "127.0.0.1")
    cuerpo = b"{}"
    cab = _cab(cuerpo, firma="c" * 64)
    cab["x-forwarded-for"] = "198.51.100.7, 10.0.0.1"
    r = await http.post(URL, content=cuerpo, headers=cab)
    assert r.status_code == 401
    claves = [k for k in limite_publico._golpes if k.startswith("tiktok_firma_invalida:")]
    assert claves == ["tiktok_firma_invalida:198.51.100.7"]


# ------------------------------------------------------------ 3. contrato del evento
def _sobre(cuenta_id, **cambios):
    cuerpo = json.loads(_crudo(cuenta_id, "c-x"))
    for clave, valor in cambios.items():
        if clave in ("video_id", "comment_id", "text", "parent_comment_id"):
            if valor is _FALTA:
                cuerpo["data"].pop(clave, None)
            else:
                cuerpo["data"][clave] = valor
        elif valor is _FALTA:
            cuerpo.pop(clave, None)
        else:
            cuerpo[clave] = valor
    return json.dumps(cuerpo).encode()


_FALTA = object()


@pytest.mark.parametrize(
    "construir",
    [
        lambda a: b"[1, 2, 3]",
        lambda a: b'"texto"',
        lambda a: b"no es json",
        lambda a: _sobre(a, event="tiktok.comment.updated"),
        lambda a: _sobre(a, event="tiktok.comment.deleted"),
        lambda a: _sobre(a, event="tiktok.account.deauthorized"),
        lambda a: _sobre(a, account_id=_FALTA),
        lambda a: _sobre(a, video_id=_FALTA),
        lambda a: _sobre(a, comment_id=_FALTA),
        lambda a: _sobre(a, comment_id=12345),
        lambda a: _sobre(a, video_id=""),
        lambda a: _sobre(a, comment_id="x" * 65),
        lambda a: _sobre(a, parent_comment_id=77),
    ],
)
async def test_eventos_ignorados_200_sin_efecto_y_sin_registrar_id(
    http, cuenta, negocio_tiktok, lanzados, emisiones, construir
):
    cuerpo = construir(cuenta["account_id"])
    r = await http.post(URL, content=cuerpo, headers=_cab(cuerpo, str(uuid4())))
    assert r.status_code == 200
    tid = negocio_tiktok["tenant_id"]
    for tabla in ("tiktok_comentarios", "tiktok_decisiones", "tiktok_entregas", "tiktok_videos"):
        assert await _n(tabla, tid) == 0
    assert lanzados == [] and emisiones == []


@pytest.mark.parametrize("estado", ["desconectada", "reemplazada"])
async def test_cuenta_desconectada_o_reemplazada_200_sin_efecto(
    http, negocio_tiktok, lanzados, emisiones, estado
):
    cta = await negocio_tiktok["crear_cuenta"](estado=estado)
    cuerpo = _crudo(cta["account_id"], "c-1")
    r = await http.post(URL, content=cuerpo, headers=_cab(cuerpo, str(uuid4())))
    assert r.status_code == 200
    assert await _n("tiktok_comentarios", negocio_tiktok["tenant_id"]) == 0
    assert await _n("tiktok_entregas", negocio_tiktok["tenant_id"]) == 0
    assert lanzados == [] and emisiones == []


async def test_cuenta_desconocida_200_sin_efecto(http, negocio_tiktok, lanzados, emisiones):
    cuerpo = _crudo("no-existe-" + uuid4().hex[:8], "c-1")
    r = await http.post(URL, content=cuerpo, headers=_cab(cuerpo, str(uuid4())))
    assert r.status_code == 200
    assert lanzados == [] and emisiones == []
    assert await _n("tiktok_entregas", negocio_tiktok["tenant_id"]) == 0


async def test_negocio_sin_la_familia_200_sin_guardar_emitir_ni_lanzar(
    http, cuenta, negocio_tiktok, lanzados, emisiones
):
    await negocio_tiktok["quitar_familia"]()
    cuerpo = _crudo(cuenta["account_id"], "c-1")
    r = await http.post(URL, content=cuerpo, headers=_cab(cuerpo, str(uuid4())))
    assert r.status_code == 200
    tid = negocio_tiktok["tenant_id"]
    for tabla in ("tiktok_comentarios", "tiktok_decisiones", "tiktok_entregas", "tiktok_videos"):
        assert await _n(tabla, tid) == 0
    assert lanzados == [] and emisiones == []


async def test_se_guardan_los_campos_del_comentario_sin_avatar(http, cuenta, negocio_tiktok, lanzados):
    cuerpo = _crudo(cuenta["account_id"], "c-campos", text="Hola mundo", video_id="v-77")
    antes = datetime.now(timezone.utc)
    r = await http.post(URL, content=cuerpo, headers=_cab(cuerpo, str(uuid4())))
    assert r.status_code == 200
    fila = await fetch_one(
        "SELECT * FROM tiktok_comentarios WHERE tenant_id = $1", negocio_tiktok["tenant_id"]
    )
    assert fila["cuenta_id"] == cuenta["id"]
    assert (fila["video_id"], fila["comment_id"], fila["texto"]) == ("v-77", "c-campos", "Hola mundo")
    assert fila["parent_comment_id"] is None
    assert (fila["autor_open_id"], fila["autor_nombre"]) == ("open-autor", "Nombre Secreto")
    assert fila["creado_tiktok"] == datetime.fromtimestamp(1797328800, tz=timezone.utc)
    assert fila["recibido_en"] >= antes
    assert "avatar_url" not in dict(fila)
    dec = await fetch_one("SELECT * FROM tiktok_decisiones WHERE tenant_id = $1", negocio_tiktok["tenant_id"])
    assert dec["estado"] == "pendiente" and dec["en_rafaga"] is False
    assert dec["comentario_id"] == fila["id"] and dec["id"] == lanzados[0]


async def test_texto_recortado_a_c18(http, cuenta, negocio_tiktok, monkeypatch):
    monkeypatch.setattr(settings, "TIKTOK_COMENTARIO_MAX_CARACTERES_GUARDADOS", 10)
    cuerpo = _crudo(cuenta["account_id"], "c-largo", text="0123456789ABCDEFG")
    await http.post(URL, content=cuerpo, headers=_cab(cuerpo, str(uuid4())))
    texto = await fetch_value("SELECT texto FROM tiktok_comentarios WHERE tenant_id = $1", negocio_tiktok["tenant_id"])
    assert texto == "0123456789"


async def test_texto_vacio_o_ausente_se_guarda_vacio(http, cuenta, negocio_tiktok, lanzados):
    c1 = _crudo(cuenta["account_id"], "c-vacio", text="")
    c2 = _sobre(cuenta["account_id"], comment_id="c-sin-texto", text=_FALTA)
    for c in (c1, c2):
        r = await http.post(URL, content=c, headers=_cab(c, str(uuid4())))
        assert r.status_code == 200
    textos = await fetch_all("SELECT texto FROM tiktok_comentarios WHERE tenant_id = $1", negocio_tiktok["tenant_id"])
    assert [t["texto"] for t in textos] == ["", ""]
    assert len(lanzados) == 2


async def test_create_time_ilegible_usa_la_recepcion(http, cuenta, negocio_tiktok):
    cuerpo = _crudo(cuenta["account_id"], "c-fecha", create_time="no es una fecha")
    await http.post(URL, content=cuerpo, headers=_cab(cuerpo, str(uuid4())))
    fila = await fetch_one(
        "SELECT creado_tiktok, recibido_en FROM tiktok_comentarios WHERE tenant_id = $1",
        negocio_tiktok["tenant_id"],
    )
    assert fila["creado_tiktok"] == fila["recibido_en"]


async def test_parent_comment_id_se_guarda_vinculado(http, cuenta, negocio_tiktok):
    cuerpo = _crudo(cuenta["account_id"], "c-hijo", parent_comment_id="c-padre")
    await http.post(URL, content=cuerpo, headers=_cab(cuerpo, str(uuid4())))
    padre = await fetch_value(
        "SELECT parent_comment_id FROM tiktok_comentarios WHERE tenant_id = $1", negocio_tiktok["tenant_id"]
    )
    assert padre == "c-padre"


async def test_video_desconocido_se_registra_sin_titulo_y_el_conocido_no_se_toca(
    http, cuenta, negocio_tiktok
):
    tid = negocio_tiktok["tenant_id"]
    await execute(
        "INSERT INTO tiktok_videos (tenant_id, cuenta_id, video_id, titulo, visto_en) VALUES ($1,$2,'v-conocido','Mi video',now())",
        tid, cuenta["id"],
    )
    for video in ("v-nuevo", "v-conocido"):
        cuerpo = _crudo(cuenta["account_id"], f"c-{video}", video_id=video)
        await http.post(URL, content=cuerpo, headers=_cab(cuerpo, str(uuid4())))
    filas = {f["video_id"]: f["titulo"] for f in await fetch_all("SELECT video_id, titulo FROM tiktok_videos WHERE tenant_id = $1", tid)}
    assert filas == {"v-nuevo": None, "v-conocido": "Mi video"}


# ------------------------------------------------------------ 4. idempotencia
async def test_misma_entrega_dos_veces_una_sola(http, cuenta, negocio_tiktok, lanzados, emisiones):
    cuerpo = _crudo(cuenta["account_id"], "c-dup")
    cab = _cab(cuerpo, str(uuid4()))
    r1 = await http.post(URL, content=cuerpo, headers=cab)
    r2 = await http.post(URL, content=cuerpo, headers=cab)
    assert (r1.status_code, r2.status_code) == (200, 200)
    tid = negocio_tiktok["tenant_id"]
    assert await _n("tiktok_comentarios", tid) == 1
    assert await _n("tiktok_decisiones", tid) == 1
    assert await _n("tiktok_entregas", tid) == 1
    assert len(lanzados) == 1 and len(emisiones) == 1


async def test_dos_entregas_simultaneas_con_el_mismo_id_solo_procesa_una(
    http, cuenta, negocio_tiktok, lanzados, emisiones
):
    cuerpo = _crudo(cuenta["account_id"], "c-carrera")
    cab = _cab(cuerpo, str(uuid4()))
    rs = await asyncio.gather(*[http.post(URL, content=cuerpo, headers=cab) for _ in range(4)])
    assert [r.status_code for r in rs] == [200] * 4
    tid = negocio_tiktok["tenant_id"]
    assert await _n("tiktok_comentarios", tid) == 1
    assert await _n("tiktok_entregas", tid) == 1
    assert len(lanzados) == 1 and len(emisiones) == 1


@pytest.mark.parametrize("ident", [None, "no-es-uuid", "1234"])
async def test_sin_id_o_id_no_uuid_se_procesa_sin_dejar_id(
    http, cuenta, negocio_tiktok, lanzados, emisiones, ident
):
    cuerpo = _crudo(cuenta["account_id"], "c-sin-id")
    cab = _cab(cuerpo, ident)
    r1 = await http.post(URL, content=cuerpo, headers=cab)
    r2 = await http.post(URL, content=cuerpo, headers=cab)  # repetición: la frena el comentario único
    assert (r1.status_code, r2.status_code) == (200, 200)
    tid = negocio_tiktok["tenant_id"]
    assert await _n("tiktok_comentarios", tid) == 1
    assert await _n("tiktok_decisiones", tid) == 1
    assert len(lanzados) == 1 and len(emisiones) == 1
    # Dos registros mínimos de conteo, ninguno con id.
    assert await fetch_value("SELECT count(*) FROM tiktok_entregas WHERE tenant_id = $1 AND delivery_id IS NULL", tid) == 2


async def test_mismo_comentario_con_otro_id_no_duplica_nada(
    http, cuenta, negocio_tiktok, lanzados, emisiones
):
    cuerpo = _crudo(cuenta["account_id"], "c-replay")
    await http.post(URL, content=cuerpo, headers=_cab(cuerpo, str(uuid4())))
    r = await http.post(URL, content=cuerpo, headers=_cab(cuerpo, str(uuid4())))
    assert r.status_code == 200
    tid = negocio_tiktok["tenant_id"]
    assert await _n("tiktok_comentarios", tid) == 1
    assert await _n("tiktok_decisiones", tid) == 1
    assert len(lanzados) == 1 and len(emisiones) == 1


async def test_comentario_traido_antes_por_refresco_no_se_duplica_y_si_crea_decision(
    http, cuenta, negocio_tiktok, lanzados, emisiones
):
    tid = negocio_tiktok["tenant_id"]
    antes = datetime(2026, 12, 14, 8, 0, tzinfo=timezone.utc)
    await execute(
        """
        INSERT INTO tiktok_comentarios (tenant_id, cuenta_id, video_id, comment_id, texto, creado_tiktok,
                                        recibido_en, like_count, oculto_local)
        VALUES ($1, $2, 'video-1', 'c-previo', 'texto viejo', $3, $3, 4, true)
        """,
        tid, cuenta["id"], antes,
    )
    cuerpo = _crudo(cuenta["account_id"], "c-previo", text="texto nuevo")
    r = await http.post(URL, content=cuerpo, headers=_cab(cuerpo, str(uuid4())))
    assert r.status_code == 200
    assert await _n("tiktok_comentarios", tid) == 1
    fila = await fetch_one("SELECT * FROM tiktok_comentarios WHERE tenant_id = $1", tid)
    assert fila["texto"] == "texto nuevo"          # campo del proveedor actualizado
    assert fila["like_count"] == 4                  # lo que el webhook no trae no se pisa
    assert fila["oculto_local"] is True             # estado local intacto
    assert fila["recibido_en"] == antes
    assert await _n("tiktok_decisiones", tid) == 1
    assert len(lanzados) == 1 and len(emisiones) == 1


async def test_fallo_de_bd_503_y_el_id_queda_libre(
    http, cuenta, negocio_tiktok, lanzados, emisiones, monkeypatch
):
    cuerpo = _crudo(cuenta["account_id"], "c-falla")
    cab = _cab(cuerpo, str(uuid4()))
    original = tiktok_webhook._guardar_comentario

    async def roto(*a, **k):
        raise RuntimeError("fallo simulado de base de datos")

    monkeypatch.setattr(tiktok_webhook, "_guardar_comentario", roto)
    r = await http.post(URL, content=cuerpo, headers=cab)
    assert r.status_code == 503
    assert "fallo simulado" not in r.text
    tid = negocio_tiktok["tenant_id"]
    assert await _n("tiktok_entregas", tid) == 0     # el id no quedó registrado
    assert await _n("tiktok_comentarios", tid) == 0
    assert lanzados == [] and emisiones == []

    monkeypatch.setattr(tiktok_webhook, "_guardar_comentario", original)
    r = await http.post(URL, content=cuerpo, headers=cab)  # el reintento de NeuroAPI
    assert r.status_code == 200
    assert await _n("tiktok_comentarios", tid) == 1
    assert len(lanzados) == 1


# ------------------------------------------------------------ 5. ráfaga
async def _enviar_n(http, cuenta, n, prefijo, con_id=True):
    cuerpos = [_crudo(cuenta["account_id"], f"{prefijo}-{i}") for i in range(n)]
    return await asyncio.gather(
        *[
            http.post(URL, content=c, headers=_cab(c, str(uuid4()) if con_id else None))
            for c in cuerpos
        ]
    )


async def test_rafaga_exacta_con_varios_procesos_simulados(
    http, cuenta, negocio_tiktok, monkeypatch, lanzados, emisiones
):
    monkeypatch.setattr(settings, "TIKTOK_WEBHOOK_MAX_POR_MINUTO_CUENTA", 5)
    rs = await _enviar_n(http, cuenta, 6, "r")
    assert [r.status_code for r in rs] == [200] * 6
    tid = negocio_tiktok["tenant_id"]
    marcadas = await fetch_all(
        "SELECT en_rafaga, creada_en FROM tiktok_decisiones WHERE tenant_id = $1 ORDER BY creada_en", tid
    )
    assert len(marcadas) == 6
    assert [m["en_rafaga"] for m in marcadas] == [False] * 5 + [True]   # solo la última
    assert await _n("tiktok_comentarios", tid) == 6                    # todas se guardan
    assert len(emisiones) == 6 and len(lanzados) == 6                   # y se emiten, también la marcada


async def test_duplicadas_ignoradas_y_otras_cuentas_no_cuentan_para_la_rafaga(
    http, cuenta, negocio_tiktok, segundo_negocio_tiktok, monkeypatch, lanzados
):
    monkeypatch.setattr(settings, "TIKTOK_WEBHOOK_MAX_POR_MINUTO_CUENTA", 5)
    otra = await segundo_negocio_tiktok["crear_cuenta"]()
    await _enviar_n(http, otra, 8, "otra")                            # otra cuenta: no cuenta
    primero = _crudo(cuenta["account_id"], "n-0")
    ident = str(uuid4())
    for _ in range(4):                                                 # duplicadas por id
        await http.post(URL, content=primero, headers=_cab(primero, ident))
    for i in range(3):                                                 # ignoradas
        ignorado = _sobre(cuenta["account_id"], event="tiktok.comment.deleted")
        await http.post(URL, content=ignorado, headers=_cab(ignorado, str(uuid4())))
    await _enviar_n(http, cuenta, 4, "n-x")                            # 1 + 4 = 5 válidas
    tid = negocio_tiktok["tenant_id"]
    assert await _n("tiktok_decisiones", tid) == 5
    assert await fetch_value("SELECT count(*) FROM tiktok_decisiones WHERE tenant_id = $1 AND en_rafaga", tid) == 0
    ultimo = _crudo(cuenta["account_id"], "n-sexto")
    await http.post(URL, content=ultimo, headers=_cab(ultimo, str(uuid4())))
    assert await fetch_value("SELECT count(*) FROM tiktok_decisiones WHERE tenant_id = $1 AND en_rafaga", tid) == 1


async def test_las_entregas_sin_id_si_cuentan_para_la_rafaga(http, cuenta, negocio_tiktok, monkeypatch):
    monkeypatch.setattr(settings, "TIKTOK_WEBHOOK_MAX_POR_MINUTO_CUENTA", 3)
    for i in range(3):
        c = _crudo(cuenta["account_id"], f"s-{i}")
        await http.post(URL, content=c, headers=_cab(c))
    c = _crudo(cuenta["account_id"], "s-con-id")
    r = await http.post(URL, content=c, headers=_cab(c, str(uuid4())))
    assert r.status_code == 200
    tid = negocio_tiktok["tenant_id"]
    marcado = await fetch_value("SELECT en_rafaga FROM tiktok_decisiones WHERE tenant_id = $1 AND comment_id = 's-con-id'", tid)
    assert marcado is True


# ------------------------------------------------------------ 6. tiempo real y agente
async def test_emite_solo_ids_a_la_sala_del_negocio(http, cuenta, negocio_tiktok, monkeypatch, lanzados):
    llamadas: list = []

    async def emit(evento, datos, room=None, **k):
        llamadas.append((evento, datos, room))

    monkeypatch.setattr(realtime.sio, "emit", emit)
    cuerpo = _crudo(cuenta["account_id"], "c-rt", video_id="v-rt", text="texto privado")
    r = await http.post(URL, content=cuerpo, headers=_cab(cuerpo, str(uuid4())))
    assert r.status_code == 200
    assert llamadas == [
        (
            "tiktok_comentario_nuevo",
            {"video_id": "v-rt", "comment_id": "c-rt"},
            realtime._sala(negocio_tiktok["tenant_id"]),
        )
    ]
    texto = json.dumps(llamadas)
    assert "texto privado" not in texto and "Nombre Secreto" not in texto and "open-autor" not in texto


async def test_emitir_tiktok_nunca_lanza(monkeypatch):
    async def roto(*a, **k):
        raise RuntimeError("socket caído")

    monkeypatch.setattr(realtime.sio, "emit", roto)
    await realtime.emitir_tiktok(uuid4(), "tiktok_comentario_nuevo", "v", "c")


async def test_fallo_de_emision_no_cambia_el_200_ni_lo_guardado(
    http, cuenta, negocio_tiktok, lanzados, monkeypatch
):
    async def roto(*a, **k):
        raise RuntimeError("fallo de emisión")

    monkeypatch.setattr(realtime, "emitir_tiktok", roto)
    cuerpo = _crudo(cuenta["account_id"], "c-emit")
    r = await http.post(URL, content=cuerpo, headers=_cab(cuerpo, str(uuid4())))
    assert r.status_code == 200
    assert await _n("tiktok_comentarios", negocio_tiktok["tenant_id"]) == 1
    assert len(lanzados) == 1


async def test_el_200_no_espera_al_agente(http, cuenta, negocio_tiktok, emisiones, monkeypatch):
    liberar = asyncio.Event()
    tareas: list[asyncio.Task] = []

    def lanzar_lento(decision_id):
        async def procesar():
            await liberar.wait()

        tareas.append(asyncio.create_task(procesar()))

    monkeypatch.setattr(tiktok_agente, "lanzar", lanzar_lento)
    cuerpo = _crudo(cuenta["account_id"], "c-lento")
    r = await asyncio.wait_for(http.post(URL, content=cuerpo, headers=_cab(cuerpo, str(uuid4()))), timeout=10)
    assert r.status_code == 200
    assert len(tareas) == 1 and not tareas[0].done()   # el agente sigue bloqueado
    liberar.set()
    await tareas[0]


async def test_un_fallo_al_lanzar_el_agente_no_cambia_el_200(http, cuenta, negocio_tiktok, emisiones, monkeypatch):
    def roto(decision_id):
        raise RuntimeError("no se pudo lanzar")

    monkeypatch.setattr(tiktok_agente, "lanzar", roto)
    cuerpo = _crudo(cuenta["account_id"], "c-lanza")
    r = await http.post(URL, content=cuerpo, headers=_cab(cuerpo, str(uuid4())))
    assert r.status_code == 200
    assert await _n("tiktok_comentarios", negocio_tiktok["tenant_id"]) == 1


async def test_lanzar_guarda_la_tarea_y_registra_el_fallo_sin_propagarlo(monkeypatch, caplog):
    async def procesar(decision_id):
        raise ValueError("boom")

    monkeypatch.setattr(tiktok_agente, "procesar", procesar)
    ident = uuid4()
    with caplog.at_level(logging.DEBUG):
        tiktok_agente.lanzar(ident)
        assert len(tiktok_agente._EN_CURSO) == 1
        await asyncio.gather(*list(tiktok_agente._EN_CURSO))
        await asyncio.sleep(0)
    assert len(tiktok_agente._EN_CURSO) == 0
    assert str(ident) in caplog.text


# ------------------------------------------------------------ 7. sin efectos de chat, Connect, logs
async def test_sin_efectos_de_chat_y_logs_sin_texto_ni_nombres(
    http, cuenta, negocio_tiktok, lanzados, emisiones, caplog
):
    tid = negocio_tiktok["tenant_id"]
    antes = [await _n(t, tid) for t in ("users", "conversations", "messages")]
    cuerpo = _crudo(cuenta["account_id"], "c-log", text="Secreto del comentario XYZ")
    ident = str(uuid4())
    with caplog.at_level(logging.DEBUG):
        await http.post(URL, content=cuerpo, headers=_cab(cuerpo, ident))
        malo = _cab(cuerpo, str(uuid4()), firma="d" * 64)
        await http.post(URL, content=cuerpo, headers=malo)
    despues = [await _n(t, tid) for t in ("users", "conversations", "messages")]
    assert antes == despues
    assert "Secreto del comentario XYZ" not in caplog.text
    assert "Nombre Secreto" not in caplog.text
    assert "open-autor" not in caplog.text


async def test_connect_no_procesa_eventos_tiktok(http, cuenta, negocio_tiktok, lanzados, monkeypatch):
    from routers import canales_neuroapi_webhook as connect

    monkeypatch.setattr(settings, "NEUROAPI_CONNECT_WEBHOOK_SECRET", "secreto-connect-prueba")

    async def no_debe_llamarse(*a, **k):
        raise AssertionError("un evento tiktok.* llegó a la rama de mensajería")

    monkeypatch.setattr(connect, "_reenviar_mensaje", no_debe_llamarse)
    monkeypatch.setattr(connect, "_reenviar_mensaje_instagram", no_debe_llamarse)
    monkeypatch.setattr(connect, "_entregar", no_debe_llamarse)

    cuerpo = _crudo(cuenta["account_id"], "c-connect")
    firma = "sha256=" + hmac.new(b"secreto-connect-prueba", cuerpo, hashlib.sha256).hexdigest()
    r = await http.post(
        "/api/canales/whatsapp/neuroapi/webhook",
        content=cuerpo,
        headers={"content-type": "application/json", "x-hub-signature-256": firma},
    )
    assert r.status_code == 200
    assert r.json() == {"recibido": True}
    tid = negocio_tiktok["tenant_id"]
    assert await _n("tiktok_comentarios", tid) == 0
    assert await _n("tiktok_entregas", tid) == 0
    assert lanzados == []


async def test_aislamiento_el_negocio_sale_solo_de_la_cuenta(
    http, cuenta, negocio_tiktok, segundo_negocio_tiktok, lanzados
):
    """NF17 CA6: nada en el cuerpo puede mover un comentario a otro negocio."""
    cuerpo = json.loads(_crudo(cuenta["account_id"], "c-aisla"))
    cuerpo["tenant_id"] = str(segundo_negocio_tiktok["tenant_id"])
    crudo = json.dumps(cuerpo).encode()
    r = await http.post(URL, content=crudo, headers=_cab(crudo, str(uuid4())))
    assert r.status_code == 200
    assert await _n("tiktok_comentarios", negocio_tiktok["tenant_id"]) == 1
    assert await _n("tiktok_comentarios", segundo_negocio_tiktok["tenant_id"]) == 0
