"""
Cuentas de TikTok (spec 002, T3): vincular (RF-3), confirmar (RF-4), anti-abuso
(RF-5), reemplazo (RF-6), desconectar (RF-7), interruptor (RF-22) y estado.

HTTP real contra `app` y el doble del cliente (`ClienteTikTokFalso`): sin red.
Cada test crea sus filas con los fixtures `negocio_tiktok` / `segundo_negocio_tiktok`
(que borran lo suyo) y no cierra el pool.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

import realtime
from config import settings
from services import tiktok_cuentas
from services.tiktok_cliente import (
    AuthUrl,
    Autorizacion,
    ErrorProveedor,
    WebhookRegistrado,
)
from session import execute, fetch_all, fetch_one, fetch_value

pytestmark = pytest.mark.usefixtures("tiktok_habilitado", "cliente_tiktok")

URL_WEBHOOK = f"{settings.BASE_URL_BACKEND}/api/canales/tiktok/webhook"


# ------------------------------------------------------------------ andamiaje
@pytest.fixture
def alertas(monkeypatch):
    enviadas: list[dict] = []

    async def espia(tenant_id, tipo, titulo, mensaje, datos=None, portal_user_id=None, **_):
        enviadas.append({"tenant_id": tenant_id, "tipo": tipo, "datos": datos, "portal_user_id": portal_user_id})

    monkeypatch.setattr(realtime, "broadcast_alerta", espia)
    return enviadas


def _autoriza(cliente, account_id, nombre="Mi cuenta"):
    cliente.programar("consultar_autorizacion", lambda **kw: Autorizacion(True, account_id, nombre))


async def _vincular(http_client, negocio):
    return await http_client.post("/api/tiktok/vincular", headers=negocio["headers"])


async def _confirmar(http_client, negocio, query=""):
    return await http_client.post(f"/api/tiktok/confirmar{query}", headers=negocio["headers"])


async def _flujo(http_client, negocio, cliente, account_id, nombre="Mi cuenta"):
    _autoriza(cliente, account_id, nombre)
    r = await _vincular(http_client, negocio)
    assert r.status_code == 200, r.text
    return await _confirmar(http_client, negocio)


async def _cuentas(tenant_id):
    return await fetch_all(
        "SELECT * FROM tiktok_cuentas WHERE tenant_id = $1 ORDER BY vinculada_en", tenant_id
    )


async def _sesion(tenant_id):
    return await fetch_one(
        "SELECT * FROM tiktok_sesiones WHERE tenant_id = $1 ORDER BY creada_en DESC LIMIT 1", tenant_id
    )


async def _comentario_y_decision(negocio, cuenta, estado="pendiente", motivo=None, video="v1"):
    ahora = datetime.now(timezone.utc)
    comment_id = f"c-{uuid4().hex[:10]}"
    comentario = await fetch_value(
        """
        INSERT INTO tiktok_comentarios (tenant_id, cuenta_id, video_id, comment_id, texto,
                                        creado_tiktok, recibido_en)
        VALUES ($1, $2, $3, $4, 'hola', $5, $5) RETURNING id
        """,
        negocio["tenant_id"], cuenta["id"], video, comment_id, ahora,
    )
    decision = await fetch_value(
        """
        INSERT INTO tiktok_decisiones (tenant_id, cuenta_id, comentario_id, video_id, comment_id,
                                       estado, motivo, creada_en, actualizada_en)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $8) RETURNING id
        """,
        negocio["tenant_id"], cuenta["id"], comentario, video, comment_id, estado, motivo, ahora,
    )
    return comentario, decision


# ------------------------------------------------------------------ RF-3 vincular
async def test_vincular_devuelve_solo_la_url_y_guarda_la_sesion(http_client, negocio_tiktok, cliente_tiktok):
    antes = datetime.now(timezone.utc)
    r = await _vincular(http_client, negocio_tiktok)
    assert r.status_code == 200
    cuerpo = r.json()
    assert set(cuerpo) == {"auth_url"}
    assert cuerpo["auth_url"].startswith("https://")
    sesion = await _sesion(negocio_tiktok["tenant_id"])
    assert sesion["estado"] == "pendiente"
    assert sesion["state"] and sesion["state"] not in r.text  # el state nunca sale
    esperado = antes + timedelta(minutes=settings.TIKTOK_SESION_MINUTOS)
    assert abs((sesion["expira_en"] - esperado).total_seconds()) < 60


async def test_la_return_url_la_fija_el_servidor(http_client, negocio_tiktok, cliente_tiktok):
    r = await http_client.post(
        "/api/tiktok/vincular?return_url=https://evil.example/x",
        headers={**negocio_tiktok["headers"], "Referer": "https://evil.example/"},
    )
    assert r.status_code == 200
    llamada = cliente_tiktok.llamadas_de("crear_auth_url")[0]
    assert llamada["return_url"] == f"{settings.BASE_URL_FRONTEND}/canales?tiktok=retorno"
    r = await http_client.post(
        "/api/tiktok/vincular", json={"return_url": "https://evil.example/x"}, headers=negocio_tiktok["headers"]
    )
    assert r.status_code == 422


async def test_cinco_intentos_ajenos_bloquean_con_429_sin_llamar_a_neuroapi(
    http_client, negocio_tiktok, cliente_tiktok
):
    ahora = datetime.now(timezone.utc)
    for i in range(5):
        await execute(
            "INSERT INTO intentos_alta_ajena (tenant_id, creado_en) VALUES ($1, $2)",
            negocio_tiktok["tenant_id"], ahora - timedelta(minutes=i),
        )
    r = await _vincular(http_client, negocio_tiktok)
    assert r.status_code == 429
    assert r.json()["detail"]["codigo"] == "demasiados_intentos"
    assert int(r.headers["Retry-After"]) > 0
    assert cliente_tiktok.llamadas == []
    assert await _sesion(negocio_tiktok["tenant_id"]) is None


async def test_intentos_de_hace_mas_de_24h_no_cuentan(http_client, negocio_tiktok):
    viejo = datetime.now(timezone.utc) - timedelta(hours=25)
    for _ in range(5):
        await execute(
            "INSERT INTO intentos_alta_ajena (tenant_id, creado_en) VALUES ($1, $2)",
            negocio_tiktok["tenant_id"], viejo,
        )
    assert (await _vincular(http_client, negocio_tiktok)).status_code == 200


@pytest.mark.parametrize(
    "fallo",
    [
        ErrorProveedor("transitorio", 502, "/auth-url"),
        AuthUrl("", "state-1"),
        AuthUrl("https://auth.tiktok.test/x", ""),
        AuthUrl("http://auth.tiktok.test/x", "state-1"),
        AuthUrl("javascript:alert(1)", "state-1"),
    ],
)
async def test_si_neuroapi_falla_o_responde_mal_es_502_y_no_queda_sesion(
    fallo, http_client, negocio_tiktok, cliente_tiktok
):
    if isinstance(fallo, Exception):
        cliente_tiktok.fallar("crear_auth_url", fallo)
    else:
        cliente_tiktok.programar("crear_auth_url", lambda **kw: fallo)
    r = await _vincular(http_client, negocio_tiktok)
    assert r.status_code == 502
    assert r.json()["detail"]["mensaje"]
    assert await _sesion(negocio_tiktok["tenant_id"]) is None


async def test_una_nueva_solicitud_reemplaza_la_pendiente_anterior(http_client, negocio_tiktok):
    await _vincular(http_client, negocio_tiktok)
    primera = await _sesion(negocio_tiktok["tenant_id"])
    await _vincular(http_client, negocio_tiktok)
    filas = await fetch_all(
        "SELECT id, estado FROM tiktok_sesiones WHERE tenant_id = $1", negocio_tiktok["tenant_id"]
    )
    estados = {f["id"]: f["estado"] for f in filas}
    assert estados[primera["id"]] == "reemplazada"
    assert sorted(estados.values()) == ["pendiente", "reemplazada"]


# ------------------------------------------------------------------ RF-4 confirmar
async def test_confirmar_sin_sesion_no_hace_nada(http_client, negocio_tiktok, cliente_tiktok):
    r = await _confirmar(http_client, negocio_tiktok)
    assert r.status_code == 200
    assert r.json()["estado"] == "sin_vincular"
    assert cliente_tiktok.llamadas == []


async def test_confirmar_con_sesion_caducada_no_vincula_y_la_marca_expirada(
    http_client, negocio_tiktok, cliente_tiktok
):
    await _vincular(http_client, negocio_tiktok)
    await execute(
        "UPDATE tiktok_sesiones SET expira_en = $2 WHERE tenant_id = $1",
        negocio_tiktok["tenant_id"], datetime.now(timezone.utc) - timedelta(minutes=1),
    )
    _autoriza(cliente_tiktok, "acc-x")
    r = await _confirmar(http_client, negocio_tiktok)
    assert r.json()["estado"] == "sin_vincular"
    assert r.json()["sesion"]["estado"] == "expirada"
    assert (await _sesion(negocio_tiktok["tenant_id"]))["estado"] == "expirada"
    assert cliente_tiktok.llamadas_de("consultar_autorizacion") == []
    assert await _cuentas(negocio_tiktok["tenant_id"]) == []


async def test_n1_sin_mecanismo_la_sesion_termina_fallida_no_confirmada(http_client, negocio_tiktok):
    """El doble por defecto lanza `MecanismoNoConfirmado` (puerta N1): RF-4 CA10."""
    await _vincular(http_client, negocio_tiktok)
    r = await _confirmar(http_client, negocio_tiktok)
    assert r.status_code == 200
    sesion = await _sesion(negocio_tiktok["tenant_id"])
    assert (sesion["estado"], sesion["codigo"]) == ("fallida", "tiktok_cuenta_no_confirmada")
    assert await _cuentas(negocio_tiktok["tenant_id"]) == []


@pytest.mark.parametrize("account_id", [None, "", "   ", "x" * 65])
async def test_sin_account_id_verificable_es_fallida_no_confirmada(
    account_id, http_client, negocio_tiktok, cliente_tiktok
):
    cliente_tiktok.programar("consultar_autorizacion", lambda **kw: Autorizacion(True, account_id))
    await _vincular(http_client, negocio_tiktok)
    await _confirmar(http_client, negocio_tiktok)
    sesion = await _sesion(negocio_tiktok["tenant_id"])
    assert (sesion["estado"], sesion["codigo"]) == ("fallida", "tiktok_cuenta_no_confirmada")
    assert await _cuentas(negocio_tiktok["tenant_id"]) == []


async def test_autorizacion_pendiente_deja_la_sesion_para_volver_a_confirmar(
    http_client, negocio_tiktok, cliente_tiktok
):
    cliente_tiktok.programar("consultar_autorizacion", lambda **kw: Autorizacion(False))
    await _vincular(http_client, negocio_tiktok)
    r = await _confirmar(http_client, negocio_tiktok)
    assert r.json()["estado"] == "pendiente"
    assert (await _sesion(negocio_tiktok["tenant_id"]))["estado"] == "pendiente"
    _autoriza(cliente_tiktok, "acc-listo")
    r = await _confirmar(http_client, negocio_tiktok)
    assert r.json()["estado"] == "vinculada"


async def test_cancelada_por_el_usuario(http_client, negocio_tiktok, cliente_tiktok):
    cliente_tiktok.programar("consultar_autorizacion", lambda **kw: Autorizacion(False, cancelada=True))
    await _vincular(http_client, negocio_tiktok)
    r = await _confirmar(http_client, negocio_tiktok)
    assert r.json()["sesion"]["estado"] == "cancelada"
    assert (await _sesion(negocio_tiktok["tenant_id"]))["estado"] == "cancelada"
    # Y el portal permite reintentar.
    assert (await _vincular(http_client, negocio_tiktok)).status_code == 200


async def test_si_neuroapi_falla_al_consultar_la_sesion_sigue_pendiente(
    http_client, negocio_tiktok, cliente_tiktok
):
    cliente_tiktok.fallar("consultar_autorizacion", ErrorProveedor("transitorio", 502, "/auth-url"))
    await _vincular(http_client, negocio_tiktok)
    r = await _confirmar(http_client, negocio_tiktok)
    assert r.status_code == 502
    assert (await _sesion(negocio_tiktok["tenant_id"]))["estado"] == "pendiente"


async def test_confirmar_vincula_y_registra_el_webhook_propio(http_client, negocio_tiktok, cliente_tiktok):
    r = await _flujo(http_client, negocio_tiktok, cliente_tiktok, "acc-uno", "Tienda Uno")
    assert r.status_code == 200
    cuerpo = r.json()
    assert cuerpo["estado"] == "vinculada"
    assert cuerpo["cuenta"]["nombre_visible"] == "Tienda Uno"
    assert cuerpo["cuenta"]["agente_activo"] is False
    cuentas = await _cuentas(negocio_tiktok["tenant_id"])
    assert [(c["account_id"], c["estado"], c["agente_activo"]) for c in cuentas] == [("acc-uno", "activa", False)]
    assert cuentas[0]["webhook_registrado_en"] is not None
    sesion = await _sesion(negocio_tiktok["tenant_id"])
    assert (sesion["estado"], sesion["resultado"]) == ("completada", "vinculada")
    # GET /webhooks antes del POST, y el POST con la URL propia y el secreto global.
    metodos = [m for m, _ in cliente_tiktok.llamadas]
    assert metodos.index("listar_webhooks") < metodos.index("registrar_webhook")
    registro = cliente_tiktok.llamadas_de("registrar_webhook")
    assert registro == [
        {"account_id": "acc-uno", "url": URL_WEBHOOK, "secret": settings.NEUROAPI_TIKTOK_WEBHOOK_SECRET}
    ]
    # Ninguna credencial: la fila solo tiene identificador, nombre y fechas.
    assert "clave-de-prueba-no-real" not in str(dict(cuentas[0]))


async def test_el_cliente_no_aporta_nada_al_confirmar(http_client, negocio_tiktok, cliente_tiktok):
    _autoriza(cliente_tiktok, "acc-real")
    await _vincular(http_client, negocio_tiktok)
    sesion = await _sesion(negocio_tiktok["tenant_id"])
    r = await http_client.post(
        f"/api/tiktok/confirmar?account_id=acc-falsa&state={sesion['state']}&tenant_id={uuid4()}#account_id=otra",
        headers=negocio_tiktok["headers"],
    )
    assert r.status_code == 200
    assert [c["account_id"] for c in await _cuentas(negocio_tiktok["tenant_id"])] == ["acc-real"]
    assert cliente_tiktok.llamadas_de("consultar_autorizacion") == [{"state": sesion["state"]}]


async def test_segunda_confirmacion_del_mismo_state_no_vincula_ni_registra_otra_vez(
    http_client, negocio_tiktok, cliente_tiktok
):
    await _flujo(http_client, negocio_tiktok, cliente_tiktok, "acc-uno")
    r = await _confirmar(http_client, negocio_tiktok)
    assert r.status_code == 200
    assert len(await _cuentas(negocio_tiktok["tenant_id"])) == 1
    assert len(cliente_tiktok.llamadas_de("registrar_webhook")) == 1
    assert len(cliente_tiktok.llamadas_de("consultar_autorizacion")) == 1


async def test_confirmaciones_simultaneas_del_mismo_negocio_vinculan_una_vez(
    http_client, negocio_tiktok, cliente_tiktok
):
    _autoriza(cliente_tiktok, "acc-carrera")
    await _vincular(http_client, negocio_tiktok)
    await asyncio.gather(*[_confirmar(http_client, negocio_tiktok) for _ in range(3)])
    assert len(await _cuentas(negocio_tiktok["tenant_id"])) == 1
    assert len(cliente_tiktok.llamadas_de("registrar_webhook")) == 1


async def test_si_el_webhook_ya_existe_no_se_crea_otro(http_client, negocio_tiktok, cliente_tiktok):
    cliente_tiktok.programar("listar_webhooks", lambda **kw: [WebhookRegistrado("acc-uno", URL_WEBHOOK)])
    r = await _flujo(http_client, negocio_tiktok, cliente_tiktok, "acc-uno")
    assert r.json()["estado"] == "vinculada"
    assert cliente_tiktok.llamadas_de("registrar_webhook") == []
    cuenta = (await _cuentas(negocio_tiktok["tenant_id"]))[0]
    assert cuenta["webhook_registrado_en"] is not None


async def test_un_webhook_de_otra_cuenta_o_url_no_cuenta_como_propio(http_client, negocio_tiktok, cliente_tiktok):
    cliente_tiktok.programar(
        "listar_webhooks",
        lambda **kw: [WebhookRegistrado("acc-otra", URL_WEBHOOK), WebhookRegistrado("acc-uno", "https://otro.test/hook")],
    )
    await _flujo(http_client, negocio_tiktok, cliente_tiktok, "acc-uno")
    assert len(cliente_tiktok.llamadas_de("registrar_webhook")) == 1


async def test_si_el_registro_del_webhook_falla_queda_requiere_atencion_con_alerta(
    http_client, negocio_tiktok, cliente_tiktok, alertas
):
    cliente_tiktok.fallar("registrar_webhook", ErrorProveedor("transitorio", 502, "/webhooks/api"))
    r = await _flujo(http_client, negocio_tiktok, cliente_tiktok, "acc-uno")
    assert r.status_code == 200
    assert r.json()["estado"] == "requiere_atencion"
    assert r.json()["motivo_atencion"] == "webhook_no_registrado"
    cuenta = (await _cuentas(negocio_tiktok["tenant_id"]))[0]
    assert (cuenta["estado"], cuenta["atencion_motivo"]) == ("activa", "webhook_no_registrado")
    assert len(alertas) == 1
    assert alertas[0]["tipo"] == "tiktok_cuenta_atencion"
    assert alertas[0]["portal_user_id"] is None
    assert set(alertas[0]["datos"]) == {"cuenta_id", "motivo"}


async def test_reintentar_el_webhook_es_idempotente_y_limpia_el_estado(
    http_client, negocio_tiktok, cliente_tiktok, alertas
):
    cliente_tiktok.fallar("registrar_webhook", [ErrorProveedor("transitorio", 502, "/webhooks/api")])
    await _flujo(http_client, negocio_tiktok, cliente_tiktok, "acc-uno")
    # Mientras siga fallando: error en español, sigue marcada y no repite la alerta.
    cliente_tiktok.fallar("registrar_webhook", ErrorProveedor("transitorio", 502, "/webhooks/api"))
    r = await http_client.post("/api/tiktok/webhook/reintentar", headers=negocio_tiktok["headers"])
    assert r.status_code == 502
    assert len(alertas) == 1
    # Cuando funciona: limpia.
    cliente_tiktok.fallar("registrar_webhook", [])
    r = await http_client.post("/api/tiktok/webhook/reintentar", headers=negocio_tiktok["headers"])
    assert r.status_code == 200
    assert r.json()["estado"] == "vinculada"
    # Y repetirlo no duplica en el proveedor si ya lo lista.
    cliente_tiktok.programar("listar_webhooks", lambda **kw: [WebhookRegistrado("acc-uno", URL_WEBHOOK)])
    antes = len(cliente_tiktok.llamadas_de("registrar_webhook"))
    r = await http_client.post("/api/tiktok/webhook/reintentar", headers=negocio_tiktok["headers"])
    assert r.status_code == 200
    assert len(cliente_tiktok.llamadas_de("registrar_webhook")) == antes


async def test_una_nueva_vinculacion_limpia_el_requiere_atencion_de_la_cuenta_anterior(
    http_client, negocio_tiktok, cliente_tiktok
):
    cuenta = await negocio_tiktok["crear_cuenta"](account_id="acc-vieja")
    await execute(
        "UPDATE tiktok_cuentas SET atencion_motivo = 'autorizacion_revocada', atencion_en = now() WHERE id = $1",
        cuenta["id"],
    )
    await _flujo(http_client, negocio_tiktok, cliente_tiktok, "acc-nueva")
    r = await http_client.get("/api/tiktok/estado", headers=negocio_tiktok["headers"])
    assert r.json()["estado"] == "vinculada"
    assert r.json()["motivo_atencion"] is None


# ------------------------------------------------------------------ RF-5 anti-abuso
async def test_cuenta_activa_de_otro_negocio_se_rechaza_como_no_encontrada(
    http_client, negocio_tiktok, segundo_negocio_tiktok, cliente_tiktok
):
    await segundo_negocio_tiktok["crear_cuenta"](account_id="acc-ajena")
    r = await _flujo(http_client, negocio_tiktok, cliente_tiktok, "acc-ajena")
    assert r.status_code == 200
    cuerpo = r.json()
    assert cuerpo["estado"] == "sin_vincular"
    assert cuerpo["sesion"]["estado"] == "fallida"
    assert cuerpo["sesion"]["codigo"] == "cuenta_tiktok_no_encontrada"
    mensaje = cuerpo["sesion"]["mensaje"].lower()
    for pista in ("otro negocio", "ya está vinculada", "otra cuenta", "otro usuario"):
        assert pista not in mensaje
    assert await _cuentas(negocio_tiktok["tenant_id"]) == []
    assert cliente_tiktok.llamadas_de("registrar_webhook") == []
    assert await fetch_value(
        "SELECT count(*) FROM intentos_alta_ajena WHERE tenant_id = $1", negocio_tiktok["tenant_id"]
    ) == 1
    # La cuenta ajena no se tocó.
    assert await fetch_value(
        "SELECT estado FROM tiktok_cuentas WHERE account_id = 'acc-ajena'"
    ) == "activa"


async def test_el_quinto_intento_ajeno_bloquea_la_vinculacion(
    http_client, negocio_tiktok, segundo_negocio_tiktok, cliente_tiktok
):
    await segundo_negocio_tiktok["crear_cuenta"](account_id="acc-ajena")
    for _ in range(5):
        await _flujo(http_client, negocio_tiktok, cliente_tiktok, "acc-ajena")
    r = await _vincular(http_client, negocio_tiktok)
    assert r.status_code == 429


async def test_la_propia_cuenta_activa_es_propio_sin_duplicar_ni_contar_intento(
    http_client, negocio_tiktok, cliente_tiktok
):
    await negocio_tiktok["crear_cuenta"](account_id="acc-mia")
    r = await _flujo(http_client, negocio_tiktok, cliente_tiktok, "acc-mia")
    assert r.json()["sesion"]["resultado"] == "propio"
    assert r.json()["sesion"]["codigo"] == "cuenta_tiktok_ya_vinculada"
    assert r.json()["estado"] == "vinculada"
    assert len(await _cuentas(negocio_tiktok["tenant_id"])) == 1
    assert cliente_tiktok.llamadas_de("registrar_webhook") == []
    assert await fetch_value(
        "SELECT count(*) FROM intentos_alta_ajena WHERE tenant_id = $1", negocio_tiktok["tenant_id"]
    ) == 0


async def test_dos_negocios_a_la_vez_con_la_misma_cuenta_solo_uno_la_obtiene(
    http_client, negocio_tiktok, segundo_negocio_tiktok, cliente_tiktok
):
    _autoriza(cliente_tiktok, "acc-comun")
    await _vincular(http_client, negocio_tiktok)
    await _vincular(http_client, segundo_negocio_tiktok)
    await asyncio.gather(
        _confirmar(http_client, negocio_tiktok), _confirmar(http_client, segundo_negocio_tiktok)
    )
    activas = await fetch_all("SELECT tenant_id FROM tiktok_cuentas WHERE account_id = 'acc-comun' AND estado = 'activa'")
    assert len(activas) == 1
    ganador = activas[0]["tenant_id"]
    perdedor = (
        segundo_negocio_tiktok if ganador == negocio_tiktok["tenant_id"] else negocio_tiktok
    )
    sesion = await _sesion(perdedor["tenant_id"])
    assert (sesion["estado"], sesion["codigo"]) == ("fallida", "cuenta_tiktok_no_encontrada")
    assert len(cliente_tiktok.llamadas_de("registrar_webhook")) == 1


async def test_una_cuenta_desconectada_o_reemplazada_queda_libre(
    http_client, negocio_tiktok, segundo_negocio_tiktok, cliente_tiktok
):
    await segundo_negocio_tiktok["crear_cuenta"](account_id="acc-libre-1", estado="desconectada")
    await segundo_negocio_tiktok["crear_cuenta"](account_id="acc-libre-2", estado="reemplazada")
    r = await _flujo(http_client, negocio_tiktok, cliente_tiktok, "acc-libre-1")
    assert r.json()["estado"] == "vinculada"
    r = await _flujo(http_client, negocio_tiktok, cliente_tiktok, "acc-libre-2")
    assert r.json()["estado"] == "vinculada"


async def test_si_el_indice_unico_salta_se_responde_como_cuenta_ajena(
    http_client, negocio_tiktok, segundo_negocio_tiktok, cliente_tiktok, monkeypatch
):
    """RF-5 CA4: aunque la comprobación previa diga «libre», la violación del índice se trata como ajena."""

    async def siempre_libre(*args, **kwargs):
        return "libre"

    monkeypatch.setattr(tiktok_cuentas, "_relacion_con_cuenta", siempre_libre)
    await segundo_negocio_tiktok["crear_cuenta"](account_id="acc-dup")
    await negocio_tiktok["crear_cuenta"](account_id="acc-mia-a")
    r = await _flujo(http_client, negocio_tiktok, cliente_tiktok, "acc-dup")
    assert r.json()["sesion"]["codigo"] == "cuenta_tiktok_no_encontrada"
    # La cuenta anterior del negocio no se perdió (el reemplazo se deshizo) y el intento se contó.
    assert await fetch_value(
        "SELECT estado FROM tiktok_cuentas WHERE account_id = 'acc-mia-a'"
    ) == "activa"
    assert await fetch_value(
        "SELECT count(*) FROM intentos_alta_ajena WHERE tenant_id = $1", negocio_tiktok["tenant_id"]
    ) == 1
    assert cliente_tiktok.llamadas_de("registrar_webhook") == []


# ------------------------------------------------------------------ RF-6 reemplazo
async def test_vincular_otra_cuenta_reemplaza_a_la_anterior_en_una_transaccion(
    http_client, negocio_tiktok, cliente_tiktok
):
    a = await negocio_tiktok["crear_cuenta"](account_id="acc-a", agente_activo=True)
    comentario, decision = await _comentario_y_decision(negocio_tiktok, a)
    await _flujo(http_client, negocio_tiktok, cliente_tiktok, "acc-b")
    cuentas = {c["account_id"]: c for c in await _cuentas(negocio_tiktok["tenant_id"])}
    assert cuentas["acc-a"]["estado"] == "reemplazada" and cuentas["acc-a"]["cerrada_en"] is not None
    assert cuentas["acc-b"]["estado"] == "activa"
    assert cuentas["acc-b"]["agente_activo"] is False  # nace apagado
    # Los datos de A se conservan pero no se ven; la decisión pendiente se cierra.
    assert await fetch_value("SELECT count(*) FROM tiktok_comentarios WHERE id = $1", comentario) == 1
    fila = await fetch_one("SELECT estado, motivo FROM tiktok_decisiones WHERE id = $1", decision)
    assert (fila["estado"], fila["motivo"]) == ("omitido", "cuenta_inactiva")
    estado = (await http_client.get("/api/tiktok/estado", headers=negocio_tiktok["headers"])).json()
    assert estado["cuenta"]["agente_activo"] is False
    # No se intenta borrar el webhook de A en NeuroAPI.
    assert all(m != "borrar_webhook" for m, _ in cliente_tiktok.llamadas)


async def test_si_b_es_rechazada_a_sigue_activa_sin_cambios(
    http_client, negocio_tiktok, segundo_negocio_tiktok, cliente_tiktok
):
    a = await negocio_tiktok["crear_cuenta"](account_id="acc-a", agente_activo=True)
    _, decision = await _comentario_y_decision(negocio_tiktok, a)
    await segundo_negocio_tiktok["crear_cuenta"](account_id="acc-b-ajena")
    r = await _flujo(http_client, negocio_tiktok, cliente_tiktok, "acc-b-ajena")
    assert r.json()["sesion"]["codigo"] == "cuenta_tiktok_no_encontrada"
    fila = await fetch_one("SELECT estado, agente_activo FROM tiktok_cuentas WHERE id = $1", a["id"])
    assert (fila["estado"], fila["agente_activo"]) == ("activa", True)
    assert await fetch_value("SELECT estado FROM tiktok_decisiones WHERE id = $1", decision) == "pendiente"


# ------------------------------------------------------------------ RF-7 desconectar
async def test_desconectar_deja_la_cuenta_inactiva_cierra_pendientes_y_no_borra_datos(
    http_client, negocio_tiktok, cliente_tiktok
):
    cuenta = await negocio_tiktok["crear_cuenta"](agente_activo=True)
    comentario, pendiente = await _comentario_y_decision(negocio_tiktok, cuenta)
    _, en_curso = await _comentario_y_decision(negocio_tiktok, cuenta, estado="en_curso")
    r = await http_client.post("/api/tiktok/desconectar", headers=negocio_tiktok["headers"])
    assert r.status_code == 200
    assert "revoc" in r.json()["mensaje"].lower()  # RF-7 CA5
    fila = await fetch_one("SELECT estado, cerrada_en FROM tiktok_cuentas WHERE id = $1", cuenta["id"])
    assert fila["estado"] == "desconectada" and fila["cerrada_en"] is not None
    assert await fetch_value("SELECT estado FROM tiktok_decisiones WHERE id = $1", pendiente) == "omitido"
    assert await fetch_value("SELECT motivo FROM tiktok_decisiones WHERE id = $1", pendiente) == "cuenta_inactiva"
    # `en_curso` se cierra en su siguiente control (plan §11.9): aquí no se toca.
    assert await fetch_value("SELECT estado FROM tiktok_decisiones WHERE id = $1", en_curso) == "en_curso"
    assert await fetch_value("SELECT count(*) FROM tiktok_comentarios WHERE id = $1", comentario) == 1
    assert cliente_tiktok.llamadas == []  # no llama al proveedor


async def test_desconectar_es_idempotente_y_sin_cuenta_es_200(http_client, negocio_tiktok):
    assert (await http_client.post("/api/tiktok/desconectar", headers=negocio_tiktok["headers"])).status_code == 200
    await negocio_tiktok["crear_cuenta"]()
    for _ in range(2):
        r = await http_client.post("/api/tiktok/desconectar", headers=negocio_tiktok["headers"])
        assert r.status_code == 200
    assert await fetch_value(
        "SELECT count(*) FROM tiktok_cuentas WHERE tenant_id = $1 AND estado = 'desconectada'",
        negocio_tiktok["tenant_id"],
    ) == 1


async def test_desconectar_no_exige_familia_ni_canal(http_client, negocio_tiktok, monkeypatch):
    await negocio_tiktok["crear_cuenta"]()
    await negocio_tiktok["quitar_familia"]()
    monkeypatch.setattr(settings, "TIKTOK_CANAL_HABILITADO", False)
    r = await http_client.post("/api/tiktok/desconectar", headers=negocio_tiktok["headers"])
    assert r.status_code == 200
    assert await fetch_value(
        "SELECT estado FROM tiktok_cuentas WHERE tenant_id = $1", negocio_tiktok["tenant_id"]
    ) == "desconectada"


async def test_desconectar_limpia_el_requiere_atencion(http_client, negocio_tiktok):
    cuenta = await negocio_tiktok["crear_cuenta"]()
    await execute(
        "UPDATE tiktok_cuentas SET atencion_motivo = 'fallas_sostenidas', atencion_en = now() WHERE id = $1",
        cuenta["id"],
    )
    r = await http_client.get("/api/tiktok/estado", headers=negocio_tiktok["headers"])
    assert r.json()["estado"] == "requiere_atencion"
    assert r.json()["motivo_atencion"] == "fallas_sostenidas"
    await http_client.post("/api/tiktok/desconectar", headers=negocio_tiktok["headers"])
    r = await http_client.get("/api/tiktok/estado", headers=negocio_tiktok["headers"])
    assert r.json()["estado"] == "sin_vincular"


async def test_tras_desconectar_se_puede_vincular_otra_vez(http_client, negocio_tiktok, cliente_tiktok):
    await negocio_tiktok["crear_cuenta"](account_id="acc-vieja")
    await http_client.post("/api/tiktok/desconectar", headers=negocio_tiktok["headers"])
    r = await _flujo(http_client, negocio_tiktok, cliente_tiktok, "acc-vieja")
    assert r.json()["estado"] == "vinculada"


# ------------------------------------------------------------------ RF-22 interruptor
async def test_el_interruptor_persiste_y_deja_bitacora(http_client, negocio_tiktok):
    cuenta = await negocio_tiktok["crear_cuenta"]()
    r = await http_client.put("/api/tiktok/agente", json={"activo": True}, headers=negocio_tiktok["headers"])
    assert r.status_code == 200
    assert r.json()["agente_activo"] is True
    assert await fetch_value("SELECT agente_activo FROM tiktok_cuentas WHERE id = $1", cuenta["id"]) is True
    await http_client.put("/api/tiktok/agente", json={"activo": False}, headers=negocio_tiktok["headers"])
    filas = await fetch_all(
        "SELECT valor, portal_user_id, cuenta_id, creado_en FROM tiktok_agente_cambios "
        "WHERE tenant_id = $1 ORDER BY id",
        negocio_tiktok["tenant_id"],
    )
    assert [f["valor"] for f in filas] == [True, False]
    assert all(f["portal_user_id"] == negocio_tiktok["usuario_id"] for f in filas)
    assert all(f["cuenta_id"] == cuenta["id"] and f["creado_en"] is not None for f in filas)
    estado = (await http_client.get("/api/tiktok/estado", headers=negocio_tiktok["headers"])).json()
    assert estado["cuenta"]["agente_activo"] is False


async def test_repetir_el_mismo_valor_no_duplica_la_bitacora(http_client, negocio_tiktok):
    await negocio_tiktok["crear_cuenta"]()
    for _ in range(2):
        r = await http_client.put("/api/tiktok/agente", json={"activo": True}, headers=negocio_tiktok["headers"])
        assert r.status_code == 200
    assert await fetch_value(
        "SELECT count(*) FROM tiktok_agente_cambios WHERE tenant_id = $1", negocio_tiktok["tenant_id"]
    ) == 1


async def test_apagar_cierra_las_pendientes_con_agente_apagado(http_client, negocio_tiktok):
    cuenta = await negocio_tiktok["crear_cuenta"](agente_activo=True)
    _, pendiente = await _comentario_y_decision(negocio_tiktok, cuenta)
    _, en_curso = await _comentario_y_decision(negocio_tiktok, cuenta, estado="en_curso")
    await http_client.put("/api/tiktok/agente", json={"activo": False}, headers=negocio_tiktok["headers"])
    fila = await fetch_one("SELECT estado, motivo FROM tiktok_decisiones WHERE id = $1", pendiente)
    assert (fila["estado"], fila["motivo"]) == ("omitido", "agente_apagado")
    assert await fetch_value("SELECT estado FROM tiktok_decisiones WHERE id = $1", en_curso) == "en_curso"


async def test_encender_no_toca_las_decisiones_anteriores(http_client, negocio_tiktok):
    cuenta = await negocio_tiktok["crear_cuenta"]()
    _, vieja = await _comentario_y_decision(negocio_tiktok, cuenta, estado="omitido", motivo="agente_apagado")
    await http_client.put("/api/tiktok/agente", json={"activo": True}, headers=negocio_tiktok["headers"])
    assert await fetch_value("SELECT estado FROM tiktok_decisiones WHERE id = $1", vieja) == "omitido"


@pytest.mark.parametrize("cuerpo", [{"activo": "si"}, {"activo": None}, {}, {"activo": True, "extra": 1}])
async def test_el_interruptor_valida_el_cuerpo(cuerpo, http_client, negocio_tiktok):
    await negocio_tiktok["crear_cuenta"]()
    r = await http_client.put("/api/tiktok/agente", json=cuerpo, headers=negocio_tiktok["headers"])
    assert r.status_code == 422


# ------------------------------------------------------------------ estado
async def test_estado_es_lectura_pura_y_solo_trae_datos_del_negocio(
    http_client, negocio_tiktok, segundo_negocio_tiktok, cliente_tiktok
):
    await segundo_negocio_tiktok["crear_cuenta"](nombre="Cuenta ajena")
    r = await http_client.get("/api/tiktok/estado", headers=negocio_tiktok["headers"])
    assert r.status_code == 200
    cuerpo = r.json()
    assert cuerpo["incluido_en_plan"] is True and cuerpo["disponible"] is True
    assert cuerpo["estado"] == "sin_vincular" and cuerpo["cuenta"] is None
    assert cuerpo["mensajes_directos"] == "pendiente_aprobacion"
    assert cuerpo["max_caracteres_respuesta"] == settings.TIKTOK_RESPUESTA_MAX_CARACTERES
    assert "Cuenta ajena" not in r.text
    assert cliente_tiktok.llamadas == []


async def test_estado_pendiente_y_vinculada(http_client, negocio_tiktok, cliente_tiktok):
    await _vincular(http_client, negocio_tiktok)
    r = await http_client.get("/api/tiktok/estado", headers=negocio_tiktok["headers"])
    assert r.json()["estado"] == "pendiente"
    assert r.json()["sesion"]["estado"] == "pendiente"
    assert "state" not in str(r.json()) and "auth_url" not in r.text
    await _flujo(http_client, negocio_tiktok, cliente_tiktok, "acc-x")
    r = await http_client.get("/api/tiktok/estado", headers=negocio_tiktok["headers"])
    assert r.json()["estado"] == "vinculada"
    assert set(r.json()["cuenta"]) >= {"nombre_visible", "agente_activo", "vinculada_en"}
    assert "acc-x" not in r.text  # el identificador interno de TikTok no sale al portal


async def test_estado_ignora_los_parametros_de_la_url_de_retorno(http_client, negocio_tiktok):
    r = await http_client.get(
        "/api/tiktok/estado?tiktok=retorno&code=abc&state=xyz&account_id=acc-falsa",
        headers=negocio_tiktok["headers"],
    )
    assert r.status_code == 200
    assert r.json()["estado"] == "sin_vincular"
    assert await _cuentas(negocio_tiktok["tenant_id"]) == []
