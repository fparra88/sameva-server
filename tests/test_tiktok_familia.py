"""
Spec 002 (canal TikTok), T1: la familia opcional `tiktok` y el tipo de alerta
`tiktok_cuenta_atencion`.

`tiktok` no es una herramienta: se enciende por plan como `db_externa`,
`multimedia`, `archivos` o `cotizaciones`, y `familia_de*` no la conoce.
"""

import re
from uuid import uuid4

import pytest

from session import execute, fetch_all, fetch_one, fetch_value

# Batería de entradas cuyo resultado no debe cambiar (RF-1 CA6).
CASOS_FAMILIA = [
    ("calendario", "crear_reserva", "calendario"),
    ("calendario", "consultar_servicios", "calendario"),
    ("cualquiera", "reagendar_reserva", "calendario"),
    ("sql_lectura", "x", "sql_lectura"),
    ("http_generico", "x", "http"),
    ("http_post_json", "x", "http"),
    ("google_sheets", "x", "google_sheets"),
    ("google_docs", "x", "google_docs"),
    ("db_externa", "x", "db_externa"),
    ("tiktok", "x", None),
    ("desconocido", "x", None),
]


def test_tiktok_es_opcional_y_no_esta_en_el_catalogo_por_defecto() -> None:
    from services.numeros_reglas import FAMILIAS_CATALOGO, FAMILIAS_HERRAMIENTAS, FAMILIAS_OPCIONALES

    assert "tiktok" in FAMILIAS_OPCIONALES
    assert "tiktok" not in FAMILIAS_HERRAMIENTAS
    assert "tiktok" in FAMILIAS_CATALOGO


def test_tiktok_esta_en_las_familias_del_esquema_de_planes() -> None:
    import schemas

    assert "tiktok" in schemas._FAMILIAS_PLAN
    assert schemas._validar_familias_plan(["tiktok", "calendario"]) == ["calendario", "tiktok"]


def test_tiktok_no_es_base_ni_otra_familia_de_herramientas() -> None:
    from routers import gerencia_planes

    assert "tiktok" not in gerencia_planes._OTRAS_FAMILIAS
    assert "tiktok" not in gerencia_planes._FAMILIAS_BASE


async def test_el_panel_ofrece_tiktok(http_client, db) -> None:
    from routers.gerencia_planes import familias_herramientas

    assert "tiktok" in (await familias_herramientas())["familias"]


async def test_los_cuatro_sitios_de_la_familia_coinciden(db) -> None:
    """Lista opcional, esquema, panel y CHECK en BD tienen el mismo conjunto (RF-1 CA5)."""
    import schemas
    from routers.gerencia_planes import familias_herramientas
    from services.numeros_reglas import FAMILIAS_CATALOGO

    definicion = await fetch_value(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'plan_herramientas_familia_check'"
    )
    en_check = set(re.findall(r"'([a-z_]+)'", definicion))
    assert en_check == set(FAMILIAS_CATALOGO)
    assert set(schemas._FAMILIAS_PLAN) == set(FAMILIAS_CATALOGO)
    assert set((await familias_herramientas())["familias"]) == set(FAMILIAS_CATALOGO)


@pytest.mark.parametrize("tipo,clave,esperada", CASOS_FAMILIA)
def test_familia_de_python_no_cambia(tipo, clave, esperada) -> None:
    from services.herramientas_plan import familia_de

    assert familia_de(tipo, clave) == esperada


@pytest.mark.parametrize("tipo,clave,esperada", CASOS_FAMILIA)
async def test_familia_de_herramienta_sql_no_cambia(db, tipo, clave, esperada) -> None:
    assert await fetch_value("SELECT familia_de_herramienta($1, $2)", tipo, clave) == esperada


async def test_ningun_plan_trae_tiktok_por_defecto(db) -> None:
    # Planes existentes: la migración no siembra la familia.
    assert await fetch_value("SELECT COUNT(*) FROM plan_herramientas WHERE familia = 'tiktok'") == 0


async def test_un_plan_nuevo_no_trae_tiktok(http_client, db) -> None:
    from security import crear_access_token, hash_password

    tid, uid = uuid4(), uuid4()
    email = f"gerente-{uid}@ejemplo.com"
    nombre = f"plan-tiktok-{uuid4().hex[:12]}"
    await execute("INSERT INTO tenants (id, name) VALUES ($1, 'Interno')", tid)
    await execute(
        "INSERT INTO portal_users (id, tenant_id, email, password_hash, role, is_active) "
        "VALUES ($1,$2,$3,$4,'owner',true)",
        uid, tid, email, hash_password("x" * 12),
    )
    await execute("INSERT INTO gerencia_users (email, full_name, cargo) VALUES ($1,'Test','QA')", email)
    headers = {"Authorization": f"Bearer {crear_access_token(uid, tid, 'owner')}"}
    try:
        r = await http_client.post(
            "/api/gerencia/planes", json={"nombre": nombre, "precio_monthly": "199.00"}, headers=headers
        )
        assert r.status_code == 201, r.text
        assert "tiktok" not in r.json()["herramientas_plan"]
        assert await fetch_value("SELECT COUNT(*) FROM plan_herramientas WHERE plan_nombre = $1 AND familia = 'tiktok'", nombre) == 0
        # Pero gerencia sí puede marcarla.
        r = await http_client.patch(
            f"/api/gerencia/planes/{nombre}", json={"herramientas_plan": ["tiktok"]}, headers=headers
        )
        assert r.status_code == 200, r.text
        assert r.json()["herramientas_plan"] == ["tiktok"]
        # Y no cuenta como herramienta: no enciende herramientas_activo ni calendario.
        assert r.json()["herramientas_activo"] is False
        assert r.json()["calendario_activo"] is False
    finally:
        await execute("DELETE FROM planes WHERE nombre = $1", nombre)
        await execute("DELETE FROM gerencia_users WHERE LOWER(email) = LOWER($1)", email)
        await execute("DELETE FROM gerencia_auditoria WHERE actor_email = $1", email)
        await execute("DELETE FROM tenants WHERE id = $1", tid)


# ---------- alerta ----------
def test_el_tipo_de_alerta_cae_en_la_categoria_canales() -> None:
    from services.preferencias_correo import CATEGORIA_POR_TIPO, CATEGORIAS_POR_ID

    assert CATEGORIA_POR_TIPO["tiktok_cuenta_atencion"] == "canales"
    assert "TikTok" in CATEGORIAS_POR_ID["canales"].descripcion


def test_tipoalerta_acepta_el_tipo_nuevo() -> None:
    from schemas import TipoAlerta

    assert TipoAlerta("tiktok_cuenta_atencion").value == "tiktok_cuenta_atencion"


async def test_crear_alerta_acepta_el_tipo_nuevo(tenant_y_usuario) -> None:
    from routers.alertas import crear_alerta

    tenant_id = tenant_y_usuario["tenant_id"]
    alerta = await crear_alerta(
        tenant_id, "tiktok_cuenta_atencion", "Cuenta de TikTok", "Requiere atención", {"motivo": "prueba"}
    )
    try:
        assert alerta.tipo.value == "tiktok_cuenta_atencion"
    finally:
        await execute("DELETE FROM alertas WHERE tenant_id = $1", tenant_id)
