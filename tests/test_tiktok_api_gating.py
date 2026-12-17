"""
Gating de TikTok (spec 002, T3): RF-1 CA1-CA3, CA7-CA11, NF3, NF17 CA2 y CA7.

HTTP real contra `app` con el doble del cliente. Las operaciones que llegan en
T5/T6 (listar, responder, ocultar/mostrar, «Probar agente») se prueban contra una
mini-app que cuelga las MISMAS dependencias (`exigir_tiktok(modo)`) con los mismos
roles: así la tabla de RF-1 CA1 queda cubierta celda por celda desde ya y T5/T6
solo tienen que montar la dependencia correcta en sus rutas.
"""

from uuid import uuid4

import pytest
from fastapi import APIRouter, Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, ConfigDict

from config import settings
from deps import gerencia_actual, negocio_actual
from security import crear_token_impersonacion
from services.tiktok_cuentas import exigir_tiktok
from session import execute, fetch_one, fetch_value

pytestmark = pytest.mark.usefixtures("tiktok_habilitado", "cliente_tiktok")


# ------------------------------------------------------------ mini-app (T5/T6)
class _Cuerpo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    texto: str


def _mini_app() -> FastAPI:
    app = FastAPI()
    r = APIRouter(prefix="/api/tiktok", dependencies=[Depends(negocio_actual)])

    @r.get("/videos", dependencies=[Depends(exigir_tiktok("lectura_proveedor"))])
    async def listar():
        return {"ok": True}

    @r.post("/comentarios/{comment_id}/responder", dependencies=[Depends(exigir_tiktok("escritura_proveedor"))])
    async def responder(comment_id: str, cuerpo: _Cuerpo):
        return {"ok": True}

    @r.post("/comentarios/{comment_id}/moderacion", dependencies=[Depends(exigir_tiktok("escritura_proveedor"))])
    async def moderar(comment_id: str, cuerpo: _Cuerpo):
        return {"ok": True}

    @r.post(
        "/agente/probar",
        dependencies=[Depends(gerencia_actual), Depends(exigir_tiktok("probar"))],
    )
    async def probar(cuerpo: _Cuerpo):
        return {"ok": True}

    app.include_router(r)
    return app


@pytest.fixture
async def mini():
    async with AsyncClient(transport=ASGITransport(app=_mini_app()), base_url="http://test") as c:
        yield c


# operación -> (cliente, método, ruta, cuerpo)
_OPERACIONES = {
    "estado": ("app", "GET", "/api/tiktok/estado", None),
    "vincular": ("app", "POST", "/api/tiktok/vincular", None),
    "confirmar": ("app", "POST", "/api/tiktok/confirmar", None),
    "reintentar_webhook": ("app", "POST", "/api/tiktok/webhook/reintentar", None),
    "interruptor": ("app", "PUT", "/api/tiktok/agente", {"activo": True}),
    "desconectar": ("app", "POST", "/api/tiktok/desconectar", None),
    "borrar_datos": ("app", "DELETE", "/api/tiktok/datos", None),
    "listar_videos": ("mini", "GET", "/api/tiktok/videos", None),
    "responder": ("mini", "POST", "/api/tiktok/comentarios/c1/responder", {"texto": "hola"}),
    "ocultar": ("mini", "POST", "/api/tiktok/comentarios/c1/moderacion", {"texto": "x"}),
    "probar_agente": ("mini", "POST", "/api/tiktok/agente/probar", {"texto": "hola"}),
}

# Columnas: (sin familia, con familia y sin cuenta, canal no habilitado).
_ESPERADO = {
    "estado": (200, 200, 200),
    "vincular": (402, 200, 503),
    "confirmar": (402, 200, 503),
    "reintentar_webhook": (402, 409, 503),
    "interruptor": (402, 409, 409),
    "desconectar": (200, 200, 200),
    "borrar_datos": (200, 200, 200),
    "listar_videos": (402, 409, 503),
    "responder": (402, 409, 503),
    "ocultar": (402, 409, 503),
    "probar_agente": (402, 200, 200),
}


async def _llamar(operacion, http_client, mini, headers):
    cliente, metodo, ruta, cuerpo = _OPERACIONES[operacion]
    c = http_client if cliente == "app" else mini
    kwargs = {"headers": headers}
    if cuerpo is not None:
        kwargs["json"] = cuerpo
    return await c.request(metodo, ruta, **kwargs)


def _sin_canal(monkeypatch):
    monkeypatch.setattr(settings, "TIKTOK_CANAL_HABILITADO", False)


# ------------------------------------------------------------ tabla RF-1 CA1
@pytest.mark.parametrize("operacion", list(_OPERACIONES))
async def test_columna_sin_la_familia(operacion, http_client, mini, negocio_tiktok):
    await negocio_tiktok["quitar_familia"]()
    r = await _llamar(operacion, http_client, mini, negocio_tiktok["headers"])
    assert r.status_code == _ESPERADO[operacion][0], r.text
    if r.status_code == 402:
        detalle = r.json()["detail"]
        assert detalle["codigo"] == "modulo_desactivado"
        assert detalle["modulo"] == "tiktok"
        assert detalle["mensaje"]


@pytest.mark.parametrize("operacion", list(_OPERACIONES))
async def test_columna_con_familia_y_sin_cuenta(operacion, http_client, mini, negocio_tiktok):
    r = await _llamar(operacion, http_client, mini, negocio_tiktok["headers"])
    assert r.status_code == _ESPERADO[operacion][1], r.text
    if r.status_code == 409:
        assert r.json()["detail"]["codigo"] == "tiktok_sin_cuenta"


@pytest.mark.parametrize("operacion", list(_OPERACIONES))
async def test_columna_canal_no_habilitado(operacion, http_client, mini, negocio_tiktok, monkeypatch):
    _sin_canal(monkeypatch)
    r = await _llamar(operacion, http_client, mini, negocio_tiktok["headers"])
    assert r.status_code == _ESPERADO[operacion][2], r.text
    if r.status_code == 503:
        assert r.json()["detail"]["codigo"] == "tiktok_no_configurado"
    if r.status_code == 409:
        assert r.json()["detail"]["codigo"] == "tiktok_sin_cuenta"


@pytest.mark.parametrize("operacion", list(_OPERACIONES))
async def test_ninguna_celda_da_500_ni_403_generico(operacion, http_client, mini, negocio_tiktok, monkeypatch):
    for preparar in ("sin_familia", "sin_cuenta", "sin_canal", "con_cuenta"):
        if preparar == "sin_familia":
            await negocio_tiktok["quitar_familia"]()
        elif preparar == "sin_cuenta":
            await negocio_tiktok["dar_familia"]()
        elif preparar == "sin_canal":
            _sin_canal(monkeypatch)
        else:
            monkeypatch.setattr(settings, "TIKTOK_CANAL_HABILITADO", True)
            await negocio_tiktok["crear_cuenta"]()
        r = await _llamar(operacion, http_client, mini, negocio_tiktok["headers"])
        assert r.status_code in (200, 402, 409, 503), (preparar, r.text)  # ni 500 ni 422/404 inesperados
        assert r.status_code != 403, (preparar, r.text)


async def test_con_cuenta_y_canal_las_operaciones_con_proveedor_pasan_el_gating(
    http_client, mini, negocio_tiktok
):
    await negocio_tiktok["crear_cuenta"]()
    for operacion in ("listar_videos", "responder", "ocultar", "probar_agente", "reintentar_webhook"):
        r = await _llamar(operacion, http_client, mini, negocio_tiktok["headers"])
        assert r.status_code == 200, (operacion, r.text)


async def test_interruptor_con_canal_apagado_y_con_cuenta_esta_permitido(
    http_client, negocio_tiktok, monkeypatch, cliente_tiktok
):
    await negocio_tiktok["crear_cuenta"]()
    _sin_canal(monkeypatch)
    r = await http_client.put("/api/tiktok/agente", json={"activo": True}, headers=negocio_tiktok["headers"])
    assert r.status_code == 200
    assert cliente_tiktok.llamadas == []  # no llama al proveedor


async def test_estado_sin_familia_no_trae_datos_de_cuenta_aunque_exista(http_client, negocio_tiktok):
    await negocio_tiktok["crear_cuenta"](nombre="Mi cuenta")
    await negocio_tiktok["quitar_familia"]()
    r = await http_client.get("/api/tiktok/estado", headers=negocio_tiktok["headers"])
    assert r.status_code == 200
    cuerpo = r.json()
    assert cuerpo["incluido_en_plan"] is False
    assert "cuenta" not in cuerpo and "estado" not in cuerpo
    assert "Mi cuenta" not in r.text


async def test_la_familia_marcada_por_gerencia_se_ve_en_la_siguiente_peticion(http_client, negocio_tiktok):
    await negocio_tiktok["quitar_familia"]()
    r = await http_client.post("/api/tiktok/vincular", headers=negocio_tiktok["headers"])
    assert r.status_code == 402
    await negocio_tiktok["dar_familia"]()
    r = await http_client.post("/api/tiktok/vincular", headers=negocio_tiktok["headers"])
    assert r.status_code == 200


async def test_el_gating_va_antes_que_la_validacion_del_cuerpo(http_client, mini, negocio_tiktok, monkeypatch):
    """Cuerpo inválido y sin familia: 402, no 422. Con familia y sin cuenta: 409, no 422."""
    await negocio_tiktok["quitar_familia"]()
    for c, ruta, metodo in (
        (http_client, "/api/tiktok/agente", "PUT"),
        (mini, "/api/tiktok/comentarios/c1/responder", "POST"),
    ):
        r = await c.request(metodo, ruta, json={"basura": 1}, headers=negocio_tiktok["headers"])
        assert r.status_code == 402, r.text
    await negocio_tiktok["dar_familia"]()
    for c, ruta, metodo in (
        (http_client, "/api/tiktok/agente", "PUT"),
        (mini, "/api/tiktok/comentarios/c1/responder", "POST"),
    ):
        r = await c.request(metodo, ruta, json={"basura": 1}, headers=negocio_tiktok["headers"])
        assert r.status_code == 409, r.text
    await negocio_tiktok["crear_cuenta"]()
    for c, ruta, metodo in (
        (http_client, "/api/tiktok/agente", "PUT"),
        (mini, "/api/tiktok/comentarios/c1/responder", "POST"),
    ):
        r = await c.request(metodo, ruta, json={"basura": 1}, headers=negocio_tiktok["headers"])
        assert r.status_code == 422, r.text
    _sin_canal(monkeypatch)
    r = await mini.post(
        "/api/tiktok/comentarios/c1/responder", json={"basura": 1}, headers=negocio_tiktok["headers"]
    )
    assert r.status_code == 503


async def test_409_sin_cuenta_solo_con_el_canal_disponible(http_client, mini, negocio_tiktok, monkeypatch):
    _sin_canal(monkeypatch)
    r = await mini.get("/api/tiktok/videos", headers=negocio_tiktok["headers"])
    assert r.status_code == 503
    monkeypatch.setattr(settings, "TIKTOK_CANAL_HABILITADO", True)
    r = await mini.get("/api/tiktok/videos", headers=negocio_tiktok["headers"])
    assert r.status_code == 409
    assert r.json()["detail"]["codigo"] == "tiktok_sin_cuenta"


async def test_sin_claves_el_canal_no_esta_disponible_aunque_este_habilitado(
    http_client, negocio_tiktok, monkeypatch
):
    monkeypatch.setattr(settings, "NEUROAPI_TIKTOK_KEY", "")
    r = await http_client.get("/api/tiktok/estado", headers=negocio_tiktok["headers"])
    assert r.json()["disponible"] is False
    r = await http_client.post("/api/tiktok/vincular", headers=negocio_tiktok["headers"])
    assert r.status_code == 503
    assert r.json()["detail"]["codigo"] == "tiktok_no_configurado"


# ------------------------------------------------------------ RF-1 CA11 / NF17 CA7
async def test_modo_una_cuenta_por_clave_b_recibe_lo_mismo_que_con_el_canal_apagado(
    http_client, mini, negocio_tiktok, segundo_negocio_tiktok, monkeypatch
):
    """A tiene la única cuenta; B (con la familia) recibe byte a byte lo de «canal no habilitado»."""
    await segundo_negocio_tiktok["crear_cuenta"]()  # A
    monkeypatch.setattr(settings, "TIKTOK_UNA_CUENTA_POR_CLAVE", True)
    b = negocio_tiktok["headers"]

    con_excepcion = {}
    for operacion in _OPERACIONES:
        r = await _llamar(operacion, http_client, mini, b)
        con_excepcion[operacion] = (r.status_code, r.content)

    # Referencia: B con C22 falso y sin ninguna cuenta en la plataforma.
    await execute("DELETE FROM tiktok_cuentas WHERE tenant_id = $1", segundo_negocio_tiktok["tenant_id"])
    await execute("DELETE FROM tiktok_sesiones WHERE tenant_id = $1", negocio_tiktok["tenant_id"])
    monkeypatch.setattr(settings, "TIKTOK_CANAL_HABILITADO", False)
    referencia = {}
    for operacion in _OPERACIONES:
        r = await _llamar(operacion, http_client, mini, b)
        referencia[operacion] = (r.status_code, r.content)

    for operacion in _OPERACIONES:
        assert con_excepcion[operacion] == referencia[operacion], operacion
    # Nunca 409 en operaciones con proveedor.
    for operacion in ("vincular", "reintentar_webhook", "listar_videos", "responder", "ocultar"):
        assert con_excepcion[operacion][0] == 503, operacion


async def test_modo_una_cuenta_si_a_desconecta_b_recupera_el_canal(
    http_client, negocio_tiktok, segundo_negocio_tiktok, monkeypatch
):
    cuenta_a = await segundo_negocio_tiktok["crear_cuenta"]()
    monkeypatch.setattr(settings, "TIKTOK_UNA_CUENTA_POR_CLAVE", True)
    r = await http_client.get("/api/tiktok/estado", headers=negocio_tiktok["headers"])
    assert r.json()["disponible"] is False
    r = await http_client.post("/api/tiktok/desconectar", headers=segundo_negocio_tiktok["headers"])
    assert r.status_code == 200
    r = await http_client.get("/api/tiktok/estado", headers=negocio_tiktok["headers"])
    assert r.json()["disponible"] is True
    r = await http_client.post("/api/tiktok/vincular", headers=negocio_tiktok["headers"])
    assert r.status_code == 200
    assert cuenta_a["account_id"]


async def test_modo_una_cuenta_el_dueno_de_la_cuenta_no_ve_la_excepcion(
    http_client, negocio_tiktok, monkeypatch
):
    await negocio_tiktok["crear_cuenta"]()
    monkeypatch.setattr(settings, "TIKTOK_UNA_CUENTA_POR_CLAVE", True)
    r = await http_client.get("/api/tiktok/estado", headers=negocio_tiktok["headers"])
    assert r.json()["disponible"] is True
    assert r.json()["estado"] == "vinculada"


# ------------------------------------------------------------ roles y sesión «ver como»
_RUTAS_CONFIG = ("vincular", "confirmar", "reintentar_webhook", "interruptor", "desconectar", "borrar_datos")


@pytest.mark.parametrize("operacion", _RUTAS_CONFIG)
async def test_member_no_configura(operacion, http_client, negocio_tiktok):
    await negocio_tiktok["crear_cuenta"]()
    cabeceras, _ = await negocio_tiktok["cabeceras_de"]("member")
    cliente, metodo, ruta, cuerpo = _OPERACIONES[operacion]
    r = await http_client.request(metodo, ruta, headers=cabeceras, **({"json": cuerpo} if cuerpo else {}))
    assert r.status_code == 403


async def test_member_si_ve_el_estado(http_client, negocio_tiktok):
    cabeceras, _ = await negocio_tiktok["cabeceras_de"]("member")
    r = await http_client.get("/api/tiktok/estado", headers=cabeceras)
    assert r.status_code == 200


@pytest.mark.parametrize("rol", ["vendedor", "proveedor"])
@pytest.mark.parametrize("operacion", [o for o, v in _OPERACIONES.items() if v[0] == "app"])
async def test_vendedor_y_proveedor_no_entran_a_nada(rol, operacion, http_client, negocio_tiktok):
    cabeceras, _ = await negocio_tiktok["cabeceras_de"](rol)
    cliente, metodo, ruta, cuerpo = _OPERACIONES[operacion]
    r = await http_client.request(metodo, ruta, headers=cabeceras, **({"json": cuerpo} if cuerpo else {}))
    assert r.status_code == 403


@pytest.fixture
async def ver_como(negocio_tiktok):
    """Sesión de «ver como» de solo lectura sobre el negocio (un gerente de plataforma)."""
    from security import hash_password

    gerente_tenant = uuid4()
    gerente_id = uuid4()
    email = f"gerente-{gerente_id}@operativai.test"
    await execute("INSERT INTO tenants (id, name) VALUES ($1, 'Interno')", gerente_tenant)
    await execute(
        """
        INSERT INTO portal_users (id, tenant_id, email, password_hash, role, is_active)
        VALUES ($1, $2, $3, $4, 'owner', true)
        """,
        gerente_id, gerente_tenant, email, hash_password("x" * 12),
    )
    await execute("INSERT INTO gerencia_users (email, full_name, cargo) VALUES ($1, 'Test', 'Developer')", email)
    token, _ = crear_token_impersonacion(
        negocio_tiktok["usuario_id"], negocio_tiktok["tenant_id"], "owner", gerente_id, 30
    )
    yield {"Authorization": f"Bearer {token}"}
    await execute("DELETE FROM gerencia_users WHERE LOWER(email) = LOWER($1)", email)
    await execute("DELETE FROM tenants WHERE id = $1", gerente_tenant)


async def test_ver_como_lee_el_estado_pero_toda_escritura_es_403(http_client, negocio_tiktok, ver_como):
    await negocio_tiktok["crear_cuenta"]()
    r = await http_client.get("/api/tiktok/estado", headers=ver_como)
    assert r.status_code == 200
    for operacion in _RUTAS_CONFIG:
        cliente, metodo, ruta, cuerpo = _OPERACIONES[operacion]
        r = await http_client.request(metodo, ruta, headers=ver_como, **({"json": cuerpo} if cuerpo else {}))
        assert r.status_code == 403, operacion
    # Y no hizo nada: la cuenta sigue activa.
    assert await fetch_value(
        "SELECT estado FROM tiktok_cuentas WHERE tenant_id = $1", negocio_tiktok["tenant_id"]
    ) == "activa"


async def test_ver_como_ni_siquiera_con_la_mini_app_escribe(mini, negocio_tiktok, ver_como):
    await negocio_tiktok["crear_cuenta"]()
    # La mini-app no pasa por `usuario_actual` de escritura distinta: es la misma dependencia.
    r = await mini.post("/api/tiktok/comentarios/c1/responder", json={"texto": "x"}, headers=ver_como)
    assert r.status_code == 403


# ------------------------------------------------------------ sin token y campos ajenos
@pytest.mark.parametrize("operacion", [o for o, v in _OPERACIONES.items() if v[0] == "app"])
async def test_sin_token_401(operacion, http_client):
    cliente, metodo, ruta, cuerpo = _OPERACIONES[operacion]
    r = await http_client.request(metodo, ruta, **({"json": cuerpo} if cuerpo else {}))
    assert r.status_code == 401


async def test_todas_las_rutas_de_tiktok_del_router_exigen_token():
    """Las rutas `*tiktok*` registradas en `app` (menos el webhook, de T4) piden JWT."""
    from main import app

    rutas = [
        r for r in app.routes
        if "tiktok" in getattr(r, "path", "") and "/canales/tiktok/webhook" not in r.path
    ]
    assert rutas
    for ruta in rutas:
        nombres = {d.call.__name__ for d in ruta.dependant.dependencies}
        # negocio_actual cuelga de usuario_actual, que exige el token.
        assert "negocio_actual" in nombres or "usuario_actual" in nombres, ruta.path


@pytest.mark.parametrize(
    "ruta,metodo",
    [
        ("/api/tiktok/vincular", "POST"),
        ("/api/tiktok/confirmar", "POST"),
        ("/api/tiktok/webhook/reintentar", "POST"),
        ("/api/tiktok/desconectar", "POST"),
        ("/api/tiktok/agente", "PUT"),
        ("/api/tiktok/datos", "DELETE"),
    ],
)
async def test_campos_ajenos_en_el_cuerpo_dan_422_sin_efecto(ruta, metodo, http_client, negocio_tiktok, cliente_tiktok):
    cuenta = await negocio_tiktok["crear_cuenta"]()
    otro = f"acc-{uuid4().hex[:8]}"
    cuerpo = {"account_id": otro, "tenant_id": str(uuid4())}
    if metodo == "PUT":
        cuerpo["activo"] = True
    r = await http_client.request(metodo, ruta, json=cuerpo, headers=negocio_tiktok["headers"])
    assert r.status_code == 422, r.text
    assert cliente_tiktok.llamadas == []
    fila = await fetch_one(
        "SELECT estado, agente_activo, account_id FROM tiktok_cuentas WHERE tenant_id = $1",
        negocio_tiktok["tenant_id"],
    )
    assert fila["estado"] == "activa" and fila["agente_activo"] is False
    assert fila["account_id"] == cuenta["account_id"]


async def test_el_estado_ignora_query_y_cabeceras_de_cuenta_o_negocio(http_client, negocio_tiktok, segundo_negocio_tiktok):
    await segundo_negocio_tiktok["crear_cuenta"](nombre="Ajena")
    r = await http_client.get(
        f"/api/tiktok/estado?tenant_id={segundo_negocio_tiktok['tenant_id']}&account_id=x",
        headers={**negocio_tiktok["headers"], "X-Tenant-Id": str(segundo_negocio_tiktok["tenant_id"])},
    )
    assert r.status_code == 200
    assert r.json()["estado"] == "sin_vincular"
    assert "Ajena" not in r.text
