"""
Spec 002 (canal TikTok), T2: salud de la cuenta (`services/tiktok_salud.py`).

BD real; el proveedor no existe (se lanzan `ErrorProveedor` a mano) y
`broadcast_alerta` está espiado. Cada test borra lo suyo y no cierra el pool.
"""

import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi import HTTPException

import realtime
from config import settings
from services import tiktok_cliente as tc
from services import tiktok_salud as salud
from services.tiktok_cliente import ErrorProveedor
from session import execute, fetch_all, fetch_one, fetch_value

CON_SELECTOR = ["/videos", "/comments", "/comments/replies", "/comments/reply", "/comments/hide"]
CON_RECURSO = ["/comments", "/comments/replies", "/comments/reply", "/comments/hide"]
PLATAFORMA = "tiktok_clave_plataforma"


# ------------------------------------------------------------------ andamiaje
@pytest.fixture(autouse=True)
def _config(monkeypatch):
    for nombre, valor in {
        "TIKTOK_FALLAS_PARA_ATENCION": 5,
        "TIKTOK_VENTANA_FALLAS_MINUTOS": 30,
        "TIKTOK_403_VIDEOS_PARA_REVOCADA": 2,
        "TIKTOK_401_VENTANA_MINUTOS": 10,
        "TIKTOK_401_NEGOCIOS_PARA_PLATAFORMA": 2,
        "TIKTOK_SELECTOR_CUENTA": "cabecera:x-tiktok-account",
        "TIKTOK_UNA_CUENTA_POR_CLAVE": False,
    }.items():
        monkeypatch.setattr(settings, nombre, valor)


@pytest.fixture(autouse=True)
async def _limpieza_global(db):
    async def limpiar():
        await execute("DELETE FROM gerencia_alertas WHERE tipo = $1", PLATAFORMA)
        await execute("UPDATE tiktok_plataforma_estado SET clave_invalida_desde = NULL WHERE id = 1")

    await limpiar()
    yield
    await limpiar()


@pytest.fixture
def alertas(monkeypatch):
    enviadas: list[dict] = []

    async def espia(tenant_id, tipo, titulo, mensaje, datos=None, portal_user_id=None, **_):
        enviadas.append(
            {"tenant_id": tenant_id, "tipo": tipo, "titulo": titulo, "mensaje": mensaje,
             "datos": datos, "portal_user_id": portal_user_id}
        )

    monkeypatch.setattr(realtime, "broadcast_alerta", espia)
    return enviadas


@pytest.fixture
async def fabrica(db):
    """Crea negocios con una cuenta activa de TikTok; borra todo al terminar."""
    tenants: list = []

    async def crear() -> dict:
        tenant_id = uuid4()
        await execute("INSERT INTO tenants (id, name) VALUES ($1, 'Test TikTok')", tenant_id)
        tenants.append(tenant_id)
        fila = await fetch_one(
            """
            INSERT INTO tiktok_cuentas (tenant_id, account_id, vinculada_en)
            VALUES ($1, $2, $3) RETURNING id, tenant_id, account_id
            """,
            tenant_id, f"acct-{uuid4().hex[:12]}", datetime(2026, 12, 1, tzinfo=timezone.utc),
        )
        return dict(fila)

    yield crear
    for tenant_id in tenants:
        await execute("DELETE FROM tenants WHERE id = $1", tenant_id)


@pytest.fixture
async def cuenta(fabrica):
    return await fabrica()


async def estado(cuenta: dict):
    return await fetch_one("SELECT * FROM tiktok_cuentas WHERE id = $1", cuenta["id"])


async def abiertas_de_plataforma() -> int:
    return await fetch_value(
        "SELECT count(*) FROM gerencia_alertas WHERE tipo = $1 AND tenant_id IS NULL AND revisada_en IS NULL",
        PLATAFORMA,
    )


async def golpear(cuenta, endpoint: str, ahora, error: Exception | None = None):
    """Hace una llamada por `tiktok_salud.llamar`; devuelve el error (o None si salió bien)."""

    async def coro():
        if error is not None:
            raise error
        return "ok"

    try:
        await salud.llamar(cuenta, endpoint, coro(), ahora)
    except (ErrorProveedor, tc.SelectorNoConfigurado) as exc:
        return exc
    return None


def err(clase: str, status, endpoint: str) -> ErrorProveedor:
    return ErrorProveedor(clase, status, endpoint)


# --------------------------------------------------------------------- 401
@pytest.mark.parametrize("endpoint", CON_SELECTOR)
async def test_401_en_cada_endpoint_con_selector_marca_revocada_y_alerta_una_vez(
    cuenta, alertas, ahora_fijo, endpoint
):
    exc = await golpear(cuenta, endpoint, ahora_fijo, err("autorizacion", 401, endpoint))
    assert isinstance(exc, ErrorProveedor) and exc.clave_plataforma is False
    fila = await estado(cuenta)
    assert fila["atencion_motivo"] == "autorizacion_revocada"
    assert fila["atencion_por_401"] is True and fila["atencion_en"] == ahora_fijo
    assert len(alertas) == 1
    assert alertas[0]["tipo"] == "tiktok_cuenta_atencion"
    assert alertas[0]["tenant_id"] == cuenta["tenant_id"]


async def test_un_segundo_401_no_repite_la_alerta(cuenta, alertas, ahora_fijo):
    await golpear(cuenta, "/videos", ahora_fijo, err("autorizacion", 401, "/videos"))
    await golpear(cuenta, "/comments", ahora_fijo + timedelta(minutes=1), err("autorizacion", 401, "/comments"))
    assert len(alertas) == 1
    assert (await estado(cuenta))["atencion_motivo"] == "autorizacion_revocada"


async def test_limpiar_y_volver_a_fallar_alerta_de_nuevo(cuenta, alertas, ahora_fijo):
    await golpear(cuenta, "/videos", ahora_fijo, err("autorizacion", 401, "/videos"))
    assert await salud.limpiar_atencion(cuenta["id"]) is True
    assert (await estado(cuenta))["atencion_motivo"] is None
    await golpear(cuenta, "/videos", ahora_fijo + timedelta(minutes=1), err("autorizacion", 401, "/videos"))
    assert len(alertas) == 2


async def test_la_alerta_es_del_negocio_sin_usuario_y_solo_con_ids_y_motivo(cuenta, alertas, ahora_fijo):
    await golpear(cuenta, "/videos", ahora_fijo, err("autorizacion", 401, "/videos"))
    a = alertas[0]
    assert a["portal_user_id"] is None
    assert a["datos"] == {"cuenta_id": str(cuenta["id"]), "motivo": "autorizacion_revocada"}
    assert "cuenta de TikTok" in a["mensaje"] or "cuenta de TikTok" in a["titulo"]


# ---------------------------------------------------------------- 403
async def test_dos_403_consecutivos_en_videos_marcan_revocada(cuenta, alertas, ahora_fijo):
    primero = await golpear(cuenta, "/videos", ahora_fijo, err("consulta_prohibida", 403, "/videos"))
    assert primero.clase == "consulta_prohibida"
    assert (await estado(cuenta))["atencion_motivo"] is None
    assert (await estado(cuenta))["fallos_403_videos"] == 1
    segundo = await golpear(cuenta, "/videos", ahora_fijo, err("consulta_prohibida", 403, "/videos"))
    assert segundo.clase == "autorizacion"
    fila = await estado(cuenta)
    assert fila["atencion_motivo"] == "autorizacion_revocada" and fila["atencion_por_401"] is False
    assert len(alertas) == 1


async def test_un_exito_en_videos_reinicia_el_contador_de_403(cuenta, alertas, ahora_fijo):
    await golpear(cuenta, "/videos", ahora_fijo, err("consulta_prohibida", 403, "/videos"))
    assert await golpear(cuenta, "/videos", ahora_fijo) is None
    assert (await estado(cuenta))["fallos_403_videos"] == 0
    await golpear(cuenta, "/videos", ahora_fijo, err("consulta_prohibida", 403, "/videos"))
    assert (await estado(cuenta))["atencion_motivo"] is None and alertas == []


async def test_un_exito_en_otro_endpoint_no_reinicia_el_contador_de_403(cuenta, alertas, ahora_fijo):
    await golpear(cuenta, "/videos", ahora_fijo, err("consulta_prohibida", 403, "/videos"))
    await golpear(cuenta, "/comments", ahora_fijo)
    assert (await estado(cuenta))["fallos_403_videos"] == 1


@pytest.mark.parametrize("endpoint", CON_RECURSO)
async def test_403_por_recurso_ni_marca_ni_suma(cuenta, alertas, ahora_fijo, endpoint):
    for i in range(6):
        exc = await golpear(cuenta, endpoint, ahora_fijo + timedelta(seconds=i), err("recurso", 403, endpoint))
        assert exc.clase == "recurso"
    fila = await estado(cuenta)
    assert fila["atencion_motivo"] is None
    assert fila["fallos_403_videos"] == 0 and fila["fallos_consecutivos"] == 0
    assert alertas == []


# --------------------------------------------------------- fallos sostenidos
async def test_c9_fallos_5xx_en_c10_minutos_marcan_fallas_sostenidas(cuenta, alertas, ahora_fijo):
    for i in range(4):
        await golpear(cuenta, "/videos", ahora_fijo + timedelta(minutes=i), err("transitorio", 500, "/videos"))
        assert (await estado(cuenta))["atencion_motivo"] is None
    await golpear(cuenta, "/videos", ahora_fijo + timedelta(minutes=4), err("transitorio", None, "/videos"))
    fila = await estado(cuenta)
    assert fila["atencion_motivo"] == "fallas_sostenidas" and fila["atencion_por_401"] is False
    assert len(alertas) == 1 and alertas[0]["datos"]["motivo"] == "fallas_sostenidas"
    # Los siguientes fallos no repiten la alerta mientras siga marcada.
    await golpear(cuenta, "/videos", ahora_fijo + timedelta(minutes=5), err("transitorio", 502, "/videos"))
    assert len(alertas) == 1


async def test_un_exito_reinicia_la_cuenta_de_fallos(cuenta, alertas, ahora_fijo):
    for i in range(4):
        await golpear(cuenta, "/videos", ahora_fijo + timedelta(minutes=i), err("transitorio", 500, "/videos"))
    assert await golpear(cuenta, "/comments", ahora_fijo + timedelta(minutes=5)) is None
    fila = await estado(cuenta)
    assert fila["fallos_consecutivos"] == 0 and fila["primer_fallo_en"] is None
    for i in range(4):
        await golpear(cuenta, "/videos", ahora_fijo + timedelta(minutes=6 + i), err("transitorio", 500, "/videos"))
    assert (await estado(cuenta))["atencion_motivo"] is None and alertas == []


async def test_fallos_fuera_de_la_ventana_no_se_acumulan(cuenta, alertas, ahora_fijo):
    for i in range(4):
        await golpear(cuenta, "/videos", ahora_fijo + timedelta(minutes=i), err("transitorio", 500, "/videos"))
    await golpear(cuenta, "/videos", ahora_fijo + timedelta(minutes=31), err("transitorio", 500, "/videos"))
    fila = await estado(cuenta)
    assert fila["fallos_consecutivos"] == 1 and fila["atencion_motivo"] is None and alertas == []


@pytest.mark.parametrize(
    "clase, status, endpoint",
    [
        ("solicitud", 400, "/comments/reply"),
        ("limite", 429, "/videos"),
        ("dm_pendiente", 503, "/conversations"),
        ("dm_pendiente", 503, "/send"),
    ],
)
async def test_400_429_y_el_503_de_dm_no_cuentan(cuenta, alertas, ahora_fijo, clase, status, endpoint):
    for i in range(12):
        exc = await golpear(cuenta, endpoint, ahora_fijo + timedelta(seconds=i), err(clase, status, endpoint))
        assert exc.clase == clase
    fila = await estado(cuenta)
    assert fila["atencion_motivo"] is None and fila["fallos_consecutivos"] == 0
    assert alertas == []


async def test_un_fallo_del_selector_no_cuenta_y_se_propaga(cuenta, alertas, ahora_fijo):
    exc = await golpear(cuenta, "/videos", ahora_fijo, tc.SelectorNoConfigurado())
    assert isinstance(exc, tc.SelectorNoConfigurado)
    fila = await estado(cuenta)
    assert fila["fallos_consecutivos"] == 0 and fila["atencion_motivo"] is None


# -------------------------------------------------- éxito: qué limpia y qué no
async def test_una_llamada_exitosa_limpia_revocada_y_fallas_pero_no_webhook(cuenta, alertas, ahora_fijo):
    for motivo, limpia in [
        ("autorizacion_revocada", True), ("fallas_sostenidas", True), ("webhook_no_registrado", False),
    ]:
        await execute(
            "UPDATE tiktok_cuentas SET atencion_motivo = $2, atencion_en = $3, atencion_por_401 = true WHERE id = $1",
            cuenta["id"], motivo, ahora_fijo,
        )
        assert await golpear(cuenta, "/comments", ahora_fijo) is None
        fila = await estado(cuenta)
        assert (fila["atencion_motivo"] is None) is limpia
        if limpia:
            assert fila["atencion_en"] is None and fila["atencion_por_401"] is False
        else:
            assert fila["atencion_motivo"] == "webhook_no_registrado"


async def test_auth_url_exitoso_no_limpia_nada(cuenta, alertas, ahora_fijo):
    await execute(
        "UPDATE tiktok_cuentas SET atencion_motivo = 'autorizacion_revocada', atencion_en = $2 WHERE id = $1",
        cuenta["id"], ahora_fijo,
    )
    assert await golpear(cuenta, "/auth-url", ahora_fijo) is None
    assert (await estado(cuenta))["atencion_motivo"] == "autorizacion_revocada"


async def test_limpiar_atencion_puede_limitarse_a_ciertos_motivos(cuenta, ahora_fijo):
    await execute(
        "UPDATE tiktok_cuentas SET atencion_motivo = 'webhook_no_registrado', atencion_en = $2 WHERE id = $1",
        cuenta["id"], ahora_fijo,
    )
    assert await salud.limpiar_atencion(cuenta["id"], ("autorizacion_revocada",)) is False
    assert (await estado(cuenta))["atencion_motivo"] == "webhook_no_registrado"
    assert await salud.limpiar_atencion(cuenta["id"], ("webhook_no_registrado",)) is True
    assert await salud.limpiar_atencion(cuenta["id"]) is False


async def test_marcar_atencion_no_pisa_un_motivo_existente(cuenta, alertas, ahora_fijo):
    assert await salud.marcar_atencion(cuenta, "webhook_no_registrado", False, ahora_fijo) is True
    assert await salud.marcar_atencion(cuenta, "autorizacion_revocada", True, ahora_fijo) is False
    assert (await estado(cuenta))["atencion_motivo"] == "webhook_no_registrado"
    assert len(alertas) == 1


async def test_marcar_atencion_solo_actua_sobre_cuentas_activas(cuenta, alertas, ahora_fijo):
    await execute("UPDATE tiktok_cuentas SET estado = 'desconectada', cerrada_en = $2 WHERE id = $1",
                  cuenta["id"], ahora_fijo)
    assert await salud.marcar_atencion(cuenta, "autorizacion_revocada", True, ahora_fijo) is False
    assert alertas == []


async def test_un_fallo_al_emitir_la_alerta_no_rompe_la_llamada(cuenta, monkeypatch, ahora_fijo):
    async def revienta(*a, **k):
        raise RuntimeError("sin tiempo real")

    monkeypatch.setattr(realtime, "broadcast_alerta", revienta)
    exc = await golpear(cuenta, "/videos", ahora_fijo, err("autorizacion", 401, "/videos"))
    assert isinstance(exc, ErrorProveedor)
    assert (await estado(cuenta))["atencion_motivo"] == "autorizacion_revocada"


# -------------------------------------------------- clave de plataforma (CA15)
async def test_401_en_c26_negocios_dentro_de_c25_es_clave_de_plataforma(fabrica, alertas, ahora_fijo):
    a, b = await fabrica(), await fabrica()
    exc_a = await golpear(a, "/videos", ahora_fijo, err("autorizacion", 401, "/videos"))
    assert exc_a.clave_plataforma is False
    assert (await estado(a))["atencion_motivo"] == "autorizacion_revocada"
    assert len(alertas) == 1  # R5: la alerta del primer negocio ya salió

    exc_b = await golpear(b, "/comments", ahora_fijo + timedelta(minutes=1), err("autorizacion", 401, "/comments"))
    assert exc_b.clave_plataforma is True
    for c in (a, b):
        fila = await estado(c)
        assert fila["atencion_motivo"] is None and fila["atencion_por_401"] is False and fila["atencion_en"] is None
    assert len(alertas) == 1
    assert await abiertas_de_plataforma() == 1
    alerta = await fetch_one("SELECT * FROM gerencia_alertas WHERE tipo = $1", PLATAFORMA)
    assert alerta["tenant_id"] is None
    detalle = alerta["detalle"] if isinstance(alerta["detalle"], dict) else json.loads(alerta["detalle"])
    assert set(detalle) == {"negocios", "ventana_min"}
    assert await fetch_value("SELECT clave_invalida_desde FROM tiktok_plataforma_estado WHERE id = 1") is not None


async def test_con_la_clasificacion_vigente_otro_401_no_marca_ni_alerta(fabrica, alertas, ahora_fijo):
    a, b, c = await fabrica(), await fabrica(), await fabrica()
    await golpear(a, "/videos", ahora_fijo, err("autorizacion", 401, "/videos"))
    await golpear(b, "/videos", ahora_fijo + timedelta(minutes=1), err("autorizacion", 401, "/videos"))
    exc = await golpear(c, "/videos", ahora_fijo + timedelta(minutes=2), err("autorizacion", 401, "/videos"))
    assert exc.clave_plataforma is True
    exc = await golpear(b, "/videos", ahora_fijo + timedelta(minutes=3), err("autorizacion", 401, "/videos"))
    assert exc.clave_plataforma is True
    assert (await estado(c))["atencion_motivo"] is None and (await estado(b))["atencion_motivo"] is None
    assert await abiertas_de_plataforma() == 1
    assert len(alertas) == 1


async def test_fuera_de_la_ventana_c25_cada_cuenta_se_marca_por_su_lado(fabrica, alertas, ahora_fijo):
    a, b = await fabrica(), await fabrica()
    await golpear(a, "/videos", ahora_fijo, err("autorizacion", 401, "/videos"))
    exc = await golpear(b, "/videos", ahora_fijo + timedelta(minutes=11), err("autorizacion", 401, "/videos"))
    assert exc.clave_plataforma is False
    assert (await estado(a))["atencion_motivo"] == "autorizacion_revocada"
    assert (await estado(b))["atencion_motivo"] == "autorizacion_revocada"
    assert len(alertas) == 2 and await abiertas_de_plataforma() == 0


async def test_401_del_mismo_negocio_dos_veces_no_son_dos_negocios(cuenta, alertas, ahora_fijo):
    await golpear(cuenta, "/videos", ahora_fijo, err("autorizacion", 401, "/videos"))
    exc = await golpear(cuenta, "/comments", ahora_fijo + timedelta(minutes=1), err("autorizacion", 401, "/comments"))
    assert exc.clave_plataforma is False and await abiertas_de_plataforma() == 0


async def test_la_reversion_solo_toca_marcas_por_401_de_la_ventana(fabrica, alertas, ahora_fijo):
    a, b, c, d = await fabrica(), await fabrica(), await fabrica(), await fabrica()
    # a: revocada por dos 403 (no es de un 401). c: webhook_no_registrado. d: fallas_sostenidas.
    await golpear(a, "/videos", ahora_fijo, err("consulta_prohibida", 403, "/videos"))
    await golpear(a, "/videos", ahora_fijo, err("consulta_prohibida", 403, "/videos"))
    await execute("UPDATE tiktok_cuentas SET atencion_motivo = 'webhook_no_registrado', atencion_en = $2 WHERE id = $1",
                  c["id"], ahora_fijo)
    await execute("UPDATE tiktok_cuentas SET atencion_motivo = 'fallas_sostenidas', atencion_en = $2 WHERE id = $1",
                  d["id"], ahora_fijo)
    # b y a (de nuevo) sufren un 401: dos negocios -> clasificación.
    await golpear(b, "/videos", ahora_fijo, err("autorizacion", 401, "/videos"))
    exc = await golpear(a, "/videos", ahora_fijo + timedelta(minutes=1), err("autorizacion", 401, "/videos"))
    assert exc.clave_plataforma is True
    assert (await estado(b))["atencion_motivo"] is None  # marcada por 401 dentro de la ventana: se revierte
    assert (await estado(a))["atencion_motivo"] == "autorizacion_revocada"  # por 403: no se toca
    assert (await estado(c))["atencion_motivo"] == "webhook_no_registrado"
    assert (await estado(d))["atencion_motivo"] == "fallas_sostenidas"


async def test_un_401_en_auth_url_es_alerta_de_plataforma_sin_marcar_cuentas(cuenta, alertas, ahora_fijo):
    exc = await golpear(None, "/auth-url", ahora_fijo, err("autorizacion", 401, "/auth-url"))
    assert exc.clave_plataforma is True
    assert await abiertas_de_plataforma() == 1
    assert (await estado(cuenta))["atencion_motivo"] is None and alertas == []
    # Otro 401 en /auth-url con la clasificación vigente no abre otra alerta.
    await golpear(None, "/auth-url", ahora_fijo + timedelta(minutes=1), err("autorizacion", 401, "/auth-url"))
    assert await abiertas_de_plataforma() == 1


async def test_una_llamada_exitosa_levanta_la_clasificacion(fabrica, alertas, ahora_fijo):
    a, b = await fabrica(), await fabrica()
    await golpear(a, "/videos", ahora_fijo, err("autorizacion", 401, "/videos"))
    await golpear(b, "/videos", ahora_fijo, err("autorizacion", 401, "/videos"))
    assert await fetch_value("SELECT clave_invalida_desde FROM tiktok_plataforma_estado WHERE id = 1") is not None
    assert await golpear(a, "/videos", ahora_fijo + timedelta(minutes=2)) is None
    assert await fetch_value("SELECT clave_invalida_desde FROM tiktok_plataforma_estado WHERE id = 1") is None
    # La alerta de plataforma abierta no se duplica aunque se vuelva a clasificar.
    await golpear(a, "/videos", ahora_fijo + timedelta(minutes=3), err("autorizacion", 401, "/videos"))
    await golpear(b, "/videos", ahora_fijo + timedelta(minutes=3), err("autorizacion", 401, "/videos"))
    assert await abiertas_de_plataforma() == 1


async def test_auth_url_exitoso_no_levanta_la_clasificacion(cuenta, ahora_fijo):
    await golpear(None, "/auth-url", ahora_fijo, err("autorizacion", 401, "/auth-url"))
    assert await golpear(cuenta, "/auth-url", ahora_fijo + timedelta(minutes=1)) is None
    assert await fetch_value("SELECT clave_invalida_desde FROM tiktok_plataforma_estado WHERE id = 1") is not None


async def test_modo_una_cuenta_por_clave_marca_la_cuenta_y_crea_la_alerta_de_plataforma(
    cuenta, alertas, ahora_fijo, monkeypatch
):
    monkeypatch.setattr(settings, "TIKTOK_SELECTOR_CUENTA", "")
    monkeypatch.setattr(settings, "TIKTOK_UNA_CUENTA_POR_CLAVE", True)
    exc = await golpear(cuenta, "/videos", ahora_fijo, err("autorizacion", 401, "/videos"))
    assert exc.clave_plataforma is False
    assert (await estado(cuenta))["atencion_motivo"] == "autorizacion_revocada"
    assert len(alertas) == 1
    assert await abiertas_de_plataforma() == 1
    await golpear(cuenta, "/comments", ahora_fijo + timedelta(minutes=1), err("autorizacion", 401, "/comments"))
    assert await abiertas_de_plataforma() == 1 and len(alertas) == 1


# ------------------------------------------------------------ traducción (RF-17)
@pytest.mark.parametrize(
    "clase, status, codigo, mensaje, estado_http",
    [
        ("solicitud", 400, "tiktok_solicitud_rechazada", "TikTok no aceptó la solicitud", 502),
        ("autorizacion", 401, "tiktok_requiere_atencion", "La conexión con TikTok necesita atención", 409),
        ("consulta_prohibida", 403, "tiktok_consulta_prohibida", "TikTok no permitió la consulta", 502),
        ("recurso", 403, "tiktok_recurso_no_disponible",
         "TikTok no permite esa acción sobre este video o comentario (puede ser privado o haber sido borrado)", 409),
        ("limite", 429, "tiktok_limite", "TikTok pidió esperar unos segundos", 429),
        ("transitorio", 500, "tiktok_no_responde", "TikTok no responde por ahora", 502),
    ],
)
def test_a_http_traduce_con_los_mensajes_de_rf_17(clase, status, codigo, mensaje, estado_http):
    http = salud.a_http(ErrorProveedor(clase, status, "/videos"))
    assert isinstance(http, HTTPException)
    assert http.status_code == estado_http
    assert http.detail == {"codigo": codigo, "mensaje": mensaje}


def test_a_http_con_clave_de_plataforma_dice_que_no_esta_disponible():
    error = ErrorProveedor("autorizacion", 401, "/videos")
    error.clave_plataforma = True
    http = salud.a_http(error)
    assert http.detail["mensaje"] == "TikTok no está disponible por ahora"
    assert http.status_code == 503


def test_a_http_sin_selector_es_503_no_configurado():
    http = salud.a_http(tc.SelectorNoConfigurado())
    assert http.status_code == 503 and http.detail["codigo"] == "tiktok_no_configurado"


def test_a_http_nunca_devuelve_500_ni_el_detalle_del_proveedor():
    for clase in ("solicitud", "autorizacion", "consulta_prohibida", "recurso", "limite", "transitorio", "dm_pendiente"):
        http = salud.a_http(ErrorProveedor(clase, 418, "/videos"))
        assert http.status_code != 500
        assert set(http.detail) == {"codigo", "mensaje"}


async def test_las_filas_de_la_base_no_acumulan_alertas_de_cuenta_de_otros_tests(db):
    # Sanidad de la limpieza: ninguna alerta de plataforma abierta sobrevive entre tests.
    assert await abiertas_de_plataforma() == 0
    assert await fetch_all("SELECT 1 FROM tiktok_plataforma_estado WHERE id = 1")
