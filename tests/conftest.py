"""
Fixtures compartidas para tests.

Maneja:
- Inicialización y limpieza del pool de BD
- Creación de usuarios/tenants de prueba
- JWT válidos para tests
- AsyncClient para llamadas HTTP
"""

import asyncio
import os
from uuid import uuid4

# El canal TikTok nace apagado: un `.env` local con el canal encendido no debe
# cambiar los valores por defecto que asumen los tests ni exigir sus claves en
# `settings.validate()`. Va antes de importar `config` (load_dotenv no pisa lo
# que ya está en el entorno); los tests que lo necesitan lo encienden con monkeypatch.
os.environ["TIKTOK_CANAL_HABILITADO"] = "false"

import pytest
import pytest_asyncio
from argon2 import PasswordHasher
from httpx import AsyncClient, ASGITransport

import security
from main import app, socket_app
from security import crear_access_token, hash_password
from session import (
    close_pool,
    execute,
    fetch_all,
    fetch_one,
    fetch_value,
    init_pool,
)


# ============================================================
# UN SOLO EVENT LOOP Y UN SOLO POOL POR SESIÓN
# ============================================================
# Antes cada test tenía su loop y abría/cerraba el pool (2 conexiones,
# ~250 ms en Windows): con ~1500 tests de BD eran ~6 min solo en eso. Un
# pool de asyncpg está atado al loop que lo creó, así que compartir el pool
# exige compartir el loop. Todos los tests async y todos los fixtures async
# (ver `asyncio_default_fixture_loop_scope` en pytest.ini) corren en el loop
# de la sesión.
def pytest_collection_modifyitems(items):
    loop_de_sesion = pytest.mark.asyncio(loop_scope="session")
    for item in items:
        if pytest_asyncio.is_async_test(item):
            item.add_marker(loop_de_sesion, append=False)


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def _pool_de_sesion():
    """Se abre la primera vez que un test pide `db`: los tests puros no necesitan Postgres."""
    await init_pool()
    yield
    await close_pool()


@pytest.fixture
async def db(_pool_de_sesion):
    """El pool compartido de la sesión. Cada test sigue limpiando sus propias filas."""
    yield


@pytest_asyncio.fixture(autouse=True)
async def _sin_tareas_sueltas():
    """
    Con un loop por test, cerrarlo cancelaba lo que el test dejara corriendo
    (avisos push, correo espejo, la espera de ráfaga del agente...). Con el
    loop compartido eso hay que hacerlo a mano: si no, una tarea de un test
    seguiría viva en el siguiente, ya con los monkeypatch deshechos, y podría
    llegar a un servicio real o escribir en la BD de otro test.

    Autouse se arma antes que los fixtures del test y se desarma después, así
    que esto corre cuando ya terminaron los teardowns del test.
    """
    yield
    actual = asyncio.current_task()
    sueltas = [t for t in asyncio.all_tasks() if t is not actual and not t.done()]
    for tarea in sueltas:
        tarea.cancel()
    if sueltas:
        await asyncio.gather(*sueltas, return_exceptions=True)


@pytest.fixture(scope="session", autouse=True)
def _argon2_barato():
    """
    Argon2 con los parámetros de producción cuesta ~70 ms por hash y otro
    tanto por verificación; los tests crean usuarios y hacen login cientos
    de veces. Acá basta con que sea argon2id y verifique: los parámetros van
    dentro del propio hash, así que `verify_password` sigue funcionando con
    cualquier hash existente. Producción no se toca (security._hasher).
    """
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(security, "_hasher", PasswordHasher(time_cost=1, memory_cost=8, parallelism=1))
        yield


@pytest.fixture
async def tenant_y_usuario(db):
    """
    Crea un tenant y un usuario de prueba en BD.
    Devuelve dict con: tenant_id, usuario_id, email, role, token.

    Borra el tenant al terminar (CASCADE se lleva portal_users, alertas,
    etc.): sin esto, cada corrida de tests deja un tenant huérfano en la
    base — así se acumularon ~70 tenants "test-*@ejemplo.com" en desarrollo
    antes de que esto tuviera teardown.
    """
    tenant_id = uuid4()
    usuario_id = uuid4()
    email = f"test-{usuario_id}@ejemplo.com"
    role = "owner"

    # Crear tenant
    await execute(
        """
        INSERT INTO tenants (id, name)
        VALUES ($1, $2)
        ON CONFLICT (id) DO NOTHING
        """,
        tenant_id,
        "Test Tenant",
    )

    # Crear usuario del portal
    password_hash = hash_password("test_password")
    await execute(
        """
        INSERT INTO portal_users (id, tenant_id, email, password_hash, role, is_active)
        VALUES ($1, $2, $3, $4, $5, $6)
        ON CONFLICT (id) DO NOTHING
        """,
        usuario_id,
        tenant_id,
        email,
        password_hash,
        role,
        True,
    )

    # Generar token
    token = crear_access_token(usuario_id, tenant_id, role)

    yield {
        "tenant_id": tenant_id,
        "usuario_id": usuario_id,
        "email": email,
        "role": role,
        "token": token,
    }

    await execute("DELETE FROM tenants WHERE id = $1", tenant_id)


@pytest.fixture
async def http_client():
    """AsyncClient para hacer requests HTTP a la app."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


@pytest.fixture
async def headers_autenticado(tenant_y_usuario):
    """Headers HTTP con token válido."""
    return {"Authorization": f"Bearer {tenant_y_usuario['token']}"}


@pytest.fixture
async def clean_alertas(db, tenant_y_usuario):
    """
    Limpia la tabla de alertas para el tenant de prueba.
    Útil al inicio y fin de cada test.
    """
    tenant_id = tenant_y_usuario["tenant_id"]
    await execute("DELETE FROM alertas WHERE tenant_id = $1", tenant_id)
    yield
    # Limpiar después del test también
    await execute("DELETE FROM alertas WHERE tenant_id = $1", tenant_id)


@pytest.fixture
async def plan_enterprise(tenant_y_usuario):
    """
    Suscripción 'activa' al plan enterprise (incluye todas las herramientas).

    Los tests de un módulo (calendario, reportes, canales...) prueban su
    lógica, no el cobro: sin plan vigente, services/acceso_plan.py les
    respondería 402 antes de llegar a lo que quieren probar. Los tests del
    gate por plan (test_bloqueo_plan.py) NO lo usan: arman cada caso a mano.
    Se activa por archivo con `pytestmark = pytest.mark.usefixtures(...)`.
    """
    await execute(
        """
        INSERT INTO tenant_subscriptions (tenant_id, plan, estado, precio_monthly)
        VALUES ($1, 'enterprise', 'activa', 299.99)
        """,
        tenant_y_usuario["tenant_id"],
    )
    return tenant_y_usuario


@pytest.fixture
async def precios_stripe(db):
    """
    Price IDs de prueba (price_test_<plan>) en todos los planes, y al
    terminar los que había antes. Con Stripe activo, contratar un plan sin
    Price es un 409 (services/stripe_suscripciones.py), así que cualquier
    test que llegue al checkout de una suscripción lo necesita.
    """
    previos = await fetch_all("SELECT nombre, stripe_price_id FROM planes")
    await execute("UPDATE planes SET stripe_price_id = 'price_test_' || nombre")
    yield {f["nombre"]: f"price_test_{f['nombre']}" for f in previos}
    for f in previos:
        await execute(
            "UPDATE planes SET stripe_price_id = $2 WHERE nombre = $1",
            f["nombre"],
            f["stripe_price_id"],
        )


@pytest.fixture(autouse=True)
def sin_correo_real(monkeypatch):
    """
    Ningún test manda correo real. `backend/.env` trae SMTP y, desde la spec
    004, cada alerta lanza un correo espejo a las cuentas de la BD: sin esto,
    los tests que crean alertas escribirían a personas reales.

    Doble defensa: se blanquea el SMTP de `config.settings` (sin host,
    `enviar_correo` solo escribe en el log) y se sustituye
    `services.correo._enviar_sync`, el único punto que abre la conexión, por
    un doble que no envía nada. Devuelve la lista de mensajes que habrían
    salido (solo se llena si un test fuerza un SMTP "configurado").
    """
    from config import settings
    from services import correo

    monkeypatch.setattr(settings, "SMTP_HOST", "")
    monkeypatch.setattr(settings, "SMTP_USER", "")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "")

    bloqueados: list = []
    monkeypatch.setattr(correo, "_enviar_sync", bloqueados.append)
    return bloqueados


@pytest.fixture(autouse=True)
def sin_push_ni_tareas_colgadas(monkeypatch):
    """
    `PUSH_ACTIVO` es `true` por defecto: un test que cancela una reserva con
    `broadcast_alerta` real dejaba una tarea de push en el set global
    `services.push._tareas`, y el siguiente test (test_push) lo veía sucio.
    Por defecto ningún test programa push; los que lo prueban fijan su propio
    valor con monkeypatch. También se vacía el set de `correo_espejo` (tareas
    que pudieron quedar de un test con otro loop).
    """
    from services import correo_espejo, push

    monkeypatch.setattr(push.settings, "PUSH_ACTIVO", False)
    push._tareas.clear()
    correo_espejo._tareas.clear()
    yield
    push._tareas.clear()
    correo_espejo._tareas.clear()


@pytest.fixture(autouse=True)
def _sin_principal_de_gerencia(monkeypatch):
    """
    El .env real puede traer GERENCIA_PRINCIPAL_EMAIL; los tests que no hablan del
    principal no deben depender de él. Los que sí, lo fijan con su propio monkeypatch.
    """
    from config import settings

    monkeypatch.setattr(settings, "GERENCIA_PRINCIPAL_EMAIL", "")


# ============================================================
# TikTok (spec 002)
# ============================================================
@pytest.fixture
def ahora_fijo():
    """Reloj fijo (UTC) para los tests de reglas y de salud del canal TikTok."""
    from datetime import datetime, timezone

    return datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def tiktok_habilitado(monkeypatch):
    """
    Enciende el canal TikTok SOLO dentro del test (nunca en el entorno real) con
    claves de mentira y un selector de cuenta de prueba. No es autouse.
    """
    from config import settings

    monkeypatch.setattr(settings, "NEUROAPI_TIKTOK_KEY", "clave-de-prueba-no-real")
    monkeypatch.setattr(settings, "NEUROAPI_TIKTOK_WEBHOOK_SECRET", "secreto-de-prueba-no-real")
    monkeypatch.setattr(settings, "TIKTOK_CANAL_HABILITADO", True)
    monkeypatch.setattr(settings, "TIKTOK_SELECTOR_CUENTA", "cabecera:x-tiktok-account")
    monkeypatch.setattr(settings, "TIKTOK_UNA_CUENTA_POR_CLAVE", False)
    monkeypatch.setattr(settings, "AGENTE_EN_CODIGO", True)
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "x")
    return settings


@pytest.fixture
def cliente_tiktok(monkeypatch):
    """Instala un `ClienteTikTokFalso` como `tiktok_cliente.obtener_cliente()`."""
    from services import tiktok_cliente
    from tests.doubles_tiktok import ClienteTikTokFalso

    falso = ClienteTikTokFalso()
    monkeypatch.setattr(tiktok_cliente, "obtener_cliente", lambda: falso)
    return falso


@pytest.fixture
def entrega_firmada():
    """
    `entrega_firmada(cuenta, **campos) -> (cuerpo_bytes, cabeceras)`. `cuenta` es el
    `account_id` (o un mapeo con `account_id`); firma con el secreto vigente de
    `settings` salvo que se pase `secreto=`.
    """
    from config import settings
    from tests.doubles_tiktok import construir_entrega_firmada

    def _construir(cuenta, **campos):
        account_id = cuenta["account_id"] if hasattr(cuenta, "keys") else cuenta
        secreto = campos.pop("secreto", settings.NEUROAPI_TIKTOK_WEBHOOK_SECRET)
        return construir_entrega_firmada(account_id, secreto=secreto, **campos)

    return _construir


# ------------------------------------------------------------
# TikTok: negocios con la familia `tiktok` (spec 002, T3)
# ------------------------------------------------------------
async def _equipar_negocio_tiktok(tenant_id, usuario_id, token):
    """
    Plan propio (inactivo, precio alto: no cambia «el plan más bajo activo» de
    los demás tests) con la familia `tiktok`, suscripción activa del negocio y
    utilidades para el test: cuentas, usuarios de otros roles y quitar/poner la
    familia. Devuelve el diccionario del negocio; `_desmontar_negocio_tiktok`
    borra solo lo que se creó aquí.
    """
    plan = f"tiktok-test-{uuid4().hex[:10]}"
    await execute(
        "INSERT INTO planes (nombre, precio_monthly, activo) VALUES ($1, 9999, false)", plan
    )
    await execute("INSERT INTO plan_herramientas (plan_nombre, familia) VALUES ($1, 'tiktok')", plan)
    await execute(
        """
        INSERT INTO tenant_subscriptions (tenant_id, plan, estado, precio_monthly, origen)
        VALUES ($1, $2, 'activa', 10, 'pago')
        """,
        tenant_id,
        plan,
    )

    async def crear_cuenta(account_id=None, estado="activa", agente_activo=False, nombre="Cuenta de prueba"):
        from datetime import datetime, timezone

        account_id = account_id or f"acc-{uuid4().hex[:12]}"
        fila = await fetch_one(
            """
            INSERT INTO tiktok_cuentas (tenant_id, account_id, nombre_visible, estado,
                                        agente_activo, vinculada_en)
            VALUES ($1, $2, $3, $4, $5, $6)
            RETURNING id, tenant_id, account_id, estado
            """,
            tenant_id, account_id, nombre, estado, agente_activo, datetime.now(timezone.utc),
        )
        return dict(fila)

    async def cabeceras_de(rol):
        uid = uuid4()
        await execute(
            """
            INSERT INTO portal_users (id, tenant_id, email, password_hash, role, is_active)
            VALUES ($1, $2, $3, $4, $5, true)
            """,
            uid, tenant_id, f"{rol}-{uid}@ejemplo.com", hash_password("x" * 12), rol,
        )
        return {"Authorization": f"Bearer {crear_access_token(uid, tenant_id, rol)}"}, uid

    async def quitar_familia():
        await execute(
            "DELETE FROM plan_herramientas WHERE plan_nombre = $1 AND familia = 'tiktok'", plan
        )

    async def dar_familia():
        await execute(
            "INSERT INTO plan_herramientas (plan_nombre, familia) VALUES ($1, 'tiktok') "
            "ON CONFLICT DO NOTHING",
            plan,
        )

    return {
        "tenant_id": tenant_id,
        "usuario_id": usuario_id,
        "token": token,
        "headers": {"Authorization": f"Bearer {token}"},
        "plan": plan,
        "crear_cuenta": crear_cuenta,
        "cabeceras_de": cabeceras_de,
        "quitar_familia": quitar_familia,
        "dar_familia": dar_familia,
    }


async def _desmontar_negocio_tiktok(negocio):
    await execute("DELETE FROM tenants WHERE id = $1", negocio["tenant_id"])
    await execute("DELETE FROM tenant_subscriptions WHERE plan = $1", negocio["plan"])
    await execute("DELETE FROM plan_herramientas WHERE plan_nombre = $1", negocio["plan"])
    await execute("DELETE FROM planes WHERE nombre = $1", negocio["plan"])


@pytest.fixture
async def negocio_tiktok(tenant_y_usuario):
    """El negocio de `tenant_y_usuario` con un plan que incluye la familia `tiktok`."""
    negocio = await _equipar_negocio_tiktok(
        tenant_y_usuario["tenant_id"], tenant_y_usuario["usuario_id"], tenant_y_usuario["token"]
    )
    yield negocio
    # El tenant lo borra `tenant_y_usuario`; aquí solo el plan y la suscripción.
    await execute("DELETE FROM tenant_subscriptions WHERE plan = $1", negocio["plan"])
    await execute("DELETE FROM plan_herramientas WHERE plan_nombre = $1", negocio["plan"])
    await execute("DELETE FROM planes WHERE nombre = $1", negocio["plan"])


@pytest.fixture
async def segundo_negocio_tiktok(db):
    """Otro negocio (tenant + owner + plan con `tiktok`), para aislamiento y NF17."""
    tenant_id, usuario_id = uuid4(), uuid4()
    await execute("INSERT INTO tenants (id, name) VALUES ($1, 'Segundo negocio')", tenant_id)
    await execute(
        """
        INSERT INTO portal_users (id, tenant_id, email, password_hash, role, is_active)
        VALUES ($1, $2, $3, $4, 'owner', true)
        """,
        usuario_id, tenant_id, f"segundo-{usuario_id}@ejemplo.com", hash_password("x" * 12),
    )
    negocio = await _equipar_negocio_tiktok(
        tenant_id, usuario_id, crear_access_token(usuario_id, tenant_id, "owner")
    )
    yield negocio
    await _desmontar_negocio_tiktok(negocio)
