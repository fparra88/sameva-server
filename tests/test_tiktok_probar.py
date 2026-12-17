"""
«Probar agente» de TikTok (spec 002, T6): RF-23 CA1-CA9, RF-21 CA10, RF-20 CA10.

HTTP real contra `app`; el modelo es un doble y el cliente del proveedor otro
(para comprobar que no se le llama).
"""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from config import settings
from services import creditos, limite_publico
from services.agente import comentarios, loop_agente, prompt
from session import execute, fetch_one, fetch_value

URL = "/api/tiktok/agente/probar"
PROMPT_NEGOCIO = "Somos Panadería Sol. Web: https://panaderiasol.example/menu"

pytestmark = pytest.mark.usefixtures("tiktok_habilitado", "cliente_tiktok")


class ModeloFalso:
    def __init__(self):
        self.texto = "¡Claro! Pasa por la panadería."
        self.llamadas: list[dict] = []
        self.messages = SimpleNamespace(create=self._create)

    async def _create(self, **kwargs):
        self.llamadas.append(kwargs)
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=self.texto)],
            stop_reason="end_turn",
            model="claude-sonnet-5-5",
            usage=SimpleNamespace(
                input_tokens=10, output_tokens=5, cache_read_input_tokens=0, cache_creation_input_tokens=0
            ),
        )


@pytest.fixture
def modelo(monkeypatch):
    falso = ModeloFalso()
    monkeypatch.setattr(loop_agente, "_cliente", lambda: falso)

    async def config(tenant_id):
        return {"system_prompt": PROMPT_NEGOCIO, "model": "claude-sonnet-5-5", "temperature": None}

    monkeypatch.setattr(prompt, "config_social", config)
    return falso


@pytest.fixture(autouse=True)
def _limpiar_limites():
    limite_publico.reiniciar()
    yield
    limite_publico.reiniciar()


async def _probar(http_client, headers, **cuerpo):
    cuerpo.setdefault("texto", "¿Tienen pan?")
    return await http_client.post(URL, json=cuerpo, headers=headers)


async def _tablas_tiktok(tenant_id):
    tablas = await fetch_value(
        "SELECT array_agg(table_name::text) FROM information_schema.tables "
        "WHERE table_schema = current_schema() AND table_name LIKE 'tiktok\\_%'"
    )
    total = 0
    for t in tablas or []:
        columna = await fetch_value(
            "SELECT 1 FROM information_schema.columns WHERE table_name = $1 AND column_name = 'tenant_id'", t
        )
        if columna:
            total += await fetch_value(f"SELECT COUNT(*) FROM {t} WHERE tenant_id = $1", tenant_id)
    return total


# ------------------------------------------------------------ roles y gating
async def test_owner_puede_probar(http_client, negocio_tiktok, modelo):
    r = await _probar(http_client, negocio_tiktok["headers"])
    assert r.status_code == 200, r.text


async def test_superadmin_puede_probar(http_client, negocio_tiktok, modelo):
    cabeceras, _ = await negocio_tiktok["cabeceras_de"]("superadmin")
    r = await _probar(http_client, cabeceras)
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("rol", ["member", "vendedor", "proveedor"])
async def test_otros_roles_403(rol, http_client, negocio_tiktok, modelo):
    cabeceras, _ = await negocio_tiktok["cabeceras_de"](rol)
    r = await _probar(http_client, cabeceras)
    assert r.status_code == 403
    assert modelo.llamadas == []


async def test_ver_como_403(http_client, negocio_tiktok, modelo):
    from security import crear_token_impersonacion, hash_password

    gerente_tenant, gerente_id = uuid4(), uuid4()
    email = f"gerente-{gerente_id}@operativai.test"
    await execute("INSERT INTO tenants (id, name) VALUES ($1, 'Interno')", gerente_tenant)
    await execute(
        "INSERT INTO portal_users (id, tenant_id, email, password_hash, role, is_active) "
        "VALUES ($1, $2, $3, $4, 'owner', true)",
        gerente_id, gerente_tenant, email, hash_password("x" * 12),
    )
    await execute("INSERT INTO gerencia_users (email, full_name, cargo) VALUES ($1, 'Test', 'Developer')", email)
    try:
        token, _ = crear_token_impersonacion(
            negocio_tiktok["usuario_id"], negocio_tiktok["tenant_id"], "owner", gerente_id, 30
        )
        r = await _probar(http_client, {"Authorization": f"Bearer {token}"})
        assert r.status_code == 403
        assert modelo.llamadas == []
    finally:
        await execute("DELETE FROM gerencia_users WHERE LOWER(email) = LOWER($1)", email)
        await execute("DELETE FROM tenants WHERE id = $1", gerente_tenant)


async def test_sin_familia_402(http_client, negocio_tiktok, modelo):
    await negocio_tiktok["quitar_familia"]()
    r = await _probar(http_client, negocio_tiktok["headers"])
    assert r.status_code == 402
    assert r.json()["detail"]["codigo"] == "modulo_desactivado"
    assert modelo.llamadas == []


# ------------------------------------------------------------ sin efectos
async def test_funciona_sin_cuenta_ni_canal_y_no_llama_al_proveedor(
    http_client, negocio_tiktok, modelo, cliente_tiktok, monkeypatch
):
    monkeypatch.setattr(settings, "TIKTOK_CANAL_HABILITADO", False)
    r = await _probar(http_client, negocio_tiktok["headers"])
    assert r.status_code == 200, r.text
    assert cliente_tiktok.llamadas == []


async def test_no_escribe_filas_ni_cobra_ni_registra_consumo(http_client, negocio_tiktok, modelo):
    tenant_id = negocio_tiktok["tenant_id"]
    await execute(
        """
        INSERT INTO tenant_credits (tenant_id, creditos_plan, creditos_plan_vence, creditos_disponibles)
        VALUES ($1, 0, NOW() + interval '30 days', 5)
        ON CONFLICT (tenant_id) DO UPDATE SET creditos_disponibles = 5
        """,
        tenant_id,
    )
    antes = await _tablas_tiktok(tenant_id)
    r = await _probar(http_client, negocio_tiktok["headers"])
    assert r.status_code == 200
    assert await _tablas_tiktok(tenant_id) == antes
    assert await fetch_value("SELECT COUNT(*) FROM tenant_token_usage WHERE tenant_id = $1", tenant_id) == 0
    assert await fetch_value("SELECT COUNT(*) FROM credit_transactions WHERE tenant_id = $1", tenant_id) == 0
    assert await creditos.saldo_total(tenant_id) == 5
    assert len(modelo.llamadas) == 1
    assert "tools" not in modelo.llamadas[0]


async def test_no_depende_del_tope_mensual_ni_de_los_topes_por_hora(http_client, negocio_tiktok, modelo, monkeypatch):
    from services import uso_ia

    async def agotado(*a, **k):
        raise AssertionError("«Probar agente» no debe consultar el tope mensual")

    monkeypatch.setattr(uso_ia, "uso_ciclo", agotado)
    monkeypatch.setattr(settings, "TIKTOK_AGENTE_MAX_POR_VIDEO_HORA", 1)
    monkeypatch.setattr(settings, "TIKTOK_AGENTE_MAX_POR_NEGOCIO_HORA", 1)
    for _ in range(3):
        r = await _probar(http_client, negocio_tiktok["headers"])
        assert r.status_code == 200, r.text


# ------------------------------------------------------------ respuesta
async def test_devuelve_texto_y_publicaria(http_client, negocio_tiktok, modelo):
    r = await _probar(http_client, negocio_tiktok["headers"], titulo_video="Mi video")
    cuerpo = r.json()
    assert cuerpo["texto"] == modelo.texto
    assert cuerpo["publicaria"] is True
    assert cuerpo["motivo"] is None


async def test_motivo_en_espanol_si_supera_el_limite(http_client, negocio_tiktok, modelo, monkeypatch):
    monkeypatch.setattr(settings, "TIKTOK_RESPUESTA_MAX_CARACTERES", 20)
    modelo.texto = "x" * 50
    r = await _probar(http_client, negocio_tiktok["headers"])
    cuerpo = r.json()
    assert cuerpo["publicaria"] is False
    assert cuerpo["motivo"] == "no se publicaría: supera 20 caracteres"
    assert cuerpo["texto"] == "x" * 50  # se muestra, no se recorta


async def test_motivo_por_enlace_no_permitido(http_client, negocio_tiktok, modelo):
    modelo.texto = "Visita https://malo.example"
    r = await _probar(http_client, negocio_tiktok["headers"])
    cuerpo = r.json()
    assert cuerpo["publicaria"] is False
    assert cuerpo["motivo"].startswith("no se publicaría")


async def test_salida_vacia_no_se_publicaria(http_client, negocio_tiktok, modelo):
    modelo.texto = "   "
    r = await _probar(http_client, negocio_tiktok["headers"])
    assert r.json()["publicaria"] is False
    assert r.json()["motivo"].startswith("no se publicaría")


# ------------------------------------------------------------ validación y límites
async def test_501_caracteres_es_422(http_client, negocio_tiktok, modelo):
    r = await _probar(http_client, negocio_tiktok["headers"], texto="a" * 501)
    assert r.status_code == 422
    assert modelo.llamadas == []


async def test_500_caracteres_pasa(http_client, negocio_tiktok, modelo):
    r = await _probar(http_client, negocio_tiktok["headers"], texto="a" * 500)
    assert r.status_code == 200


async def test_campos_extra_422(http_client, negocio_tiktok, modelo):
    r = await _probar(http_client, negocio_tiktok["headers"], account_id="x")
    assert r.status_code == 422


async def test_limite_por_minuto_429(http_client, negocio_tiktok, modelo, monkeypatch):
    monkeypatch.setattr(settings, "TIKTOK_PRUEBAS_POR_MINUTO", 2)
    for _ in range(2):
        assert (await _probar(http_client, negocio_tiktok["headers"])).status_code == 200
    r = await _probar(http_client, negocio_tiktok["headers"])
    assert r.status_code == 429
    assert int(r.headers["Retry-After"]) >= 1
    assert len(modelo.llamadas) == 2


async def test_sin_clave_del_modelo_mensaje_sin_500(http_client, negocio_tiktok, monkeypatch):
    def sin_clave():
        raise RuntimeError("ANTHROPIC_API_KEY sin configurar")

    monkeypatch.setattr(loop_agente, "_cliente", sin_clave)

    async def config(tenant_id):
        return {"system_prompt": PROMPT_NEGOCIO, "model": "claude-sonnet-5-5", "temperature": None}

    monkeypatch.setattr(prompt, "config_social", config)
    r = await _probar(http_client, negocio_tiktok["headers"])
    assert r.status_code == 200
    cuerpo = r.json()
    assert cuerpo["publicaria"] is False
    assert cuerpo["motivo"] == "El agente no está disponible en este momento."
    assert cuerpo["texto"] == ""
