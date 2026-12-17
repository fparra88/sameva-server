"""
Catálogo de planes (routers/gerencia_planes.py), administrado desde el
panel de plataforma.

Lo que se cubre:
1. La puerta — mismo nivel que el resto de /gerencia/*.
2. Alta: valida, guarda con los defaults correctos y rechaza nombres
   repetidos.
3. Actualización parcial: None = no tocar, y hace falta al menos un campo.
4. Que el plan que ve un tenant en /api/pagos/catalogo (filtrado a activos)
   siga viendo lo mismo después de que gerencia edite el catálogo.
5. Bitácora.
"""

from decimal import Decimal
from uuid import uuid4

import pytest

from security import crear_access_token, hash_password
from session import execute, fetch_one


# ------------------------------------------------------------
# Fixtures
# ------------------------------------------------------------
@pytest.fixture
async def gerente(db):
    tid = uuid4()
    uid = uuid4()
    email = f"gerente-{uid}@ejemplo.com"

    await execute("INSERT INTO tenants (id, name) VALUES ($1, 'Interno')", tid)
    await execute(
        """
        INSERT INTO portal_users (id, tenant_id, email, password_hash, role, is_active)
        VALUES ($1, $2, $3, $4, 'owner', true)
        """,
        uid,
        tid,
        email,
        hash_password("x" * 12),
    )
    await execute(
        "INSERT INTO gerencia_users (email, full_name, cargo) VALUES ($1, 'Test', 'QA')",
        email,
    )

    yield {
        "email": email,
        "headers": {"Authorization": f"Bearer {crear_access_token(uid, tid, 'owner')}"},
    }

    await execute("DELETE FROM gerencia_users WHERE LOWER(email) = LOWER($1)", email)
    await execute("DELETE FROM gerencia_auditoria WHERE actor_email = $1", email)
    await execute("DELETE FROM tenants WHERE id = $1", tid)


@pytest.fixture
async def nombre_plan(db):
    """Nombre único por test; el teardown lo borra pase lo que pase."""
    nombre = f"plan-prueba-{uuid4().hex[:16]}"
    yield nombre
    await execute("DELETE FROM planes WHERE nombre = $1", nombre)


async def _crear(headers_o_client, headers=None, **overrides):
    """Atajo: crea un plan con valores razonables por defecto."""
    http_client = headers_o_client
    body = {
        "nombre": overrides.pop("nombre"),
        "precio_monthly": overrides.pop("precio_monthly", "199.00"),
        **overrides,
    }
    return await http_client.post("/api/gerencia/planes", json=body, headers=headers)


# ------------------------------------------------------------
# 1. La puerta
# ------------------------------------------------------------
@pytest.mark.asyncio
async def test_un_owner_de_tenant_no_entra(http_client, headers_autenticado):
    for metodo, ruta in (
        ("get", "/api/gerencia/planes"),
        ("post", "/api/gerencia/planes"),
        ("patch", "/api/gerencia/planes/lo-que-sea"),
    ):
        r = await getattr(http_client, metodo)(ruta, headers=headers_autenticado)
        assert r.status_code == 403, ruta


@pytest.mark.asyncio
async def test_sin_token_no_entra(http_client):
    r = await http_client.get("/api/gerencia/planes")
    assert r.status_code == 401


# ------------------------------------------------------------
# 2. Alta
# ------------------------------------------------------------
@pytest.mark.asyncio
async def test_crear_un_plan_con_los_defaults(http_client, gerente, nombre_plan):
    r = await _crear(http_client, gerente["headers"], nombre=nombre_plan, precio_monthly="49.90")
    assert r.status_code == 201

    d = r.json()
    assert d["nombre"] == nombre_plan
    assert Decimal(d["precio_monthly"]) == Decimal("49.90")
    assert d["precio_annual"] is None
    assert d["activo"] is True
    assert d["agente_ia_activo"] is True
    assert d["gestion_vendedores_activo"] is True
    assert Decimal(d["creditos_incluidos_mensual"]) == Decimal("100")
    assert d["orden"] == 0
    assert d["max_vendedores"] is None  # sin tope, como enterprise


@pytest.mark.asyncio
async def test_no_se_puede_repetir_nombre(http_client, gerente, nombre_plan):
    primero = await _crear(http_client, gerente["headers"], nombre=nombre_plan)
    assert primero.status_code == 201

    repetido = await _crear(http_client, gerente["headers"], nombre=nombre_plan)
    assert repetido.status_code == 409


@pytest.mark.asyncio
async def test_precio_negativo_se_rechaza(http_client, gerente, nombre_plan):
    r = await _crear(http_client, gerente["headers"], nombre=nombre_plan, precio_monthly="-1")
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_el_alta_queda_en_la_bitacora(http_client, gerente, nombre_plan):
    await _crear(http_client, gerente["headers"], nombre=nombre_plan, precio_monthly="99")

    asiento = await fetch_one(
        "SELECT actor_email, detalle FROM gerencia_auditoria "
        "WHERE accion = 'plan_creado' ORDER BY created_at DESC LIMIT 1",
    )
    assert asiento["actor_email"] == gerente["email"]
    assert asiento["detalle"]["nombre"] == nombre_plan


# ------------------------------------------------------------
# 3. Actualización parcial
# ------------------------------------------------------------
@pytest.mark.asyncio
async def test_actualizar_solo_toca_los_campos_enviados(http_client, gerente, nombre_plan):
    await _crear(
        http_client,
        gerente["headers"],
        nombre=nombre_plan,
        precio_monthly="199",
        descripcion="original",
        orden=5,
    )

    r = await http_client.patch(
        f"/api/gerencia/planes/{nombre_plan}",
        json={"precio_monthly": "249.00"},
        headers=gerente["headers"],
    )
    assert r.status_code == 200

    d = r.json()
    assert Decimal(d["precio_monthly"]) == Decimal("249.00")
    # No se tocaron: siguen igual que al crear.
    assert d["descripcion"] == "original"
    assert d["orden"] == 5


@pytest.mark.asyncio
async def test_la_matriz_de_herramientas_se_crea_y_se_edita(http_client, gerente, nombre_plan):
    r = await _crear(
        http_client,
        gerente["headers"],
        nombre=nombre_plan,
        calendario_activo=False,
        crm_campo_activo=False,
    )
    assert r.status_code == 201
    d = r.json()
    assert d["calendario_activo"] is False
    assert d["crm_campo_activo"] is False
    assert d["herramientas_activo"] is True  # default

    r = await http_client.patch(
        f"/api/gerencia/planes/{nombre_plan}",
        json={"calendario_activo": True},
        headers=gerente["headers"],
    )
    assert r.status_code == 200
    d = r.json()
    assert d["calendario_activo"] is True
    # Lo que no se mandó queda como estaba.
    assert d["crm_campo_activo"] is False


@pytest.mark.asyncio
async def test_nombre_de_plan_mas_largo_que_la_suscripcion_se_rechaza(http_client, gerente):
    """tenant_subscriptions.plan es VARCHAR(50): un nombre más largo no se podría contratar."""
    r = await _crear(http_client, gerente["headers"], nombre="x" * 51)
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_apagar_un_plan_no_lo_borra(http_client, gerente, nombre_plan):
    await _crear(http_client, gerente["headers"], nombre=nombre_plan)

    r = await http_client.patch(
        f"/api/gerencia/planes/{nombre_plan}",
        json={"activo": False},
        headers=gerente["headers"],
    )
    assert r.status_code == 200
    assert r.json()["activo"] is False

    # Sigue en el listado de gerencia (que trae activos e inactivos).
    listado = await http_client.get("/api/gerencia/planes", headers=gerente["headers"])
    assert any(p["nombre"] == nombre_plan for p in listado.json())


@pytest.mark.asyncio
async def test_solo_un_plan_queda_destacado(http_client, gerente, nombre_plan):
    otro = f"{nombre_plan}-b"
    try:
        r1 = await _crear(http_client, gerente["headers"], nombre=nombre_plan, destacado=True)
        assert r1.status_code == 201 and r1.json()["destacado"] is True

        r2 = await _crear(http_client, gerente["headers"], nombre=otro)
        assert r2.json()["destacado"] is False
        r3 = await http_client.patch(
            f"/api/gerencia/planes/{otro}", json={"destacado": True}, headers=gerente["headers"]
        )
        assert r3.status_code == 200 and r3.json()["destacado"] is True

        listado = await http_client.get("/api/gerencia/planes", headers=gerente["headers"])
        destacados = [p["nombre"] for p in listado.json() if p["destacado"]]
        assert destacados == [otro]
    finally:
        await execute("DELETE FROM planes WHERE nombre = $1", otro)


@pytest.mark.asyncio
async def test_el_catalogo_del_portal_conserva_el_plan_pausado_que_ya_tienes(
    http_client, gerente, nombre_plan, tenant_y_usuario
):
    await _crear(http_client, gerente["headers"], nombre=nombre_plan)
    await execute(
        "INSERT INTO tenant_subscriptions (tenant_id, plan, estado, precio_monthly) VALUES ($1, $2, 'activa', 199)",
        tenant_y_usuario["tenant_id"],
        nombre_plan,
    )
    await http_client.patch(
        f"/api/gerencia/planes/{nombre_plan}", json={"activo": False}, headers=gerente["headers"]
    )

    r = await http_client.get(
        "/api/pagos/catalogo", headers={"Authorization": f"Bearer {tenant_y_usuario['token']}"}
    )

    propio = {p["nombre"]: p for p in r.json()["planes"]}[nombre_plan]
    assert propio["disponible"] is False


@pytest.mark.asyncio
async def test_un_patch_vacio_se_rechaza(http_client, gerente, nombre_plan):
    await _crear(http_client, gerente["headers"], nombre=nombre_plan)

    r = await http_client.patch(
        f"/api/gerencia/planes/{nombre_plan}", json={}, headers=gerente["headers"]
    )
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_actualizar_un_plan_inexistente_es_404(http_client, gerente):
    r = await http_client.patch(
        "/api/gerencia/planes/no-existe-este-plan",
        json={"activo": False},
        headers=gerente["headers"],
    )
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_la_actualizacion_queda_en_la_bitacora(http_client, gerente, nombre_plan):
    await _crear(http_client, gerente["headers"], nombre=nombre_plan)
    await http_client.patch(
        f"/api/gerencia/planes/{nombre_plan}",
        json={"precio_monthly": "10.00"},
        headers=gerente["headers"],
    )

    asiento = await fetch_one(
        "SELECT actor_email, detalle FROM gerencia_auditoria "
        "WHERE accion = 'plan_actualizado' ORDER BY created_at DESC LIMIT 1",
    )
    assert asiento["actor_email"] == gerente["email"]
    assert asiento["detalle"]["nombre"] == nombre_plan
    assert asiento["detalle"]["cambios"]["precio_monthly"] == "10.00"


@pytest.mark.asyncio
async def test_gerencia_asigna_la_coexistencia_al_plan(http_client, gerente, nombre_plan):
    # Por defecto un plan nuevo no la incluye.
    r = await _crear(http_client, gerente["headers"], nombre=nombre_plan)
    assert r.json()["coexistencia_activa"] is False

    url = f"/api/gerencia/planes/{nombre_plan}"
    r = await http_client.patch(url, json={"coexistencia_activa": True}, headers=gerente["headers"])
    assert r.status_code == 200
    assert r.json()["coexistencia_activa"] is True

    # Un PATCH sin el campo no la toca.
    r = await http_client.patch(url, json={"descripcion": "otra"}, headers=gerente["headers"])
    assert r.json()["coexistencia_activa"] is True

    r = await http_client.patch(url, json={"coexistencia_activa": False}, headers=gerente["headers"])
    assert r.json()["coexistencia_activa"] is False

    asientos = await fetch_one(
        "SELECT COUNT(*) AS n FROM gerencia_auditoria "
        "WHERE accion = 'coexistencia_del_plan_cambiada' AND detalle->>'nombre' = $1",
        nombre_plan,
    )
    assert asientos["n"] == 2


@pytest.mark.asyncio
async def test_crear_un_plan_con_coexistencia(http_client, gerente, nombre_plan):
    r = await _crear(http_client, gerente["headers"], nombre=nombre_plan, coexistencia_activa=True)
    assert r.status_code == 201
    assert r.json()["coexistencia_activa"] is True


# ------------------------------------------------------------
# 4. Lo que ve un tenant contratando no se rompe
# ------------------------------------------------------------
@pytest.mark.asyncio
async def test_el_catalogo_publico_refleja_los_cambios_de_gerencia(
    http_client, gerente, nombre_plan, tenant_y_usuario
):
    await _crear(
        http_client,
        gerente["headers"],
        nombre=nombre_plan,
        precio_monthly="77.00",
        orden=1,
    )

    catalogo = await http_client.get(
        "/api/pagos/catalogo",
        headers={"Authorization": f"Bearer {tenant_y_usuario['token']}"},
    )
    assert catalogo.status_code == 200
    encontrado = next(p for p in catalogo.json()["planes"] if p["nombre"] == nombre_plan)
    assert Decimal(encontrado["precio_monthly"]) == Decimal("77.00")

    # Al apagarlo, desaparece del catálogo público (pero sigue en el de gerencia).
    await http_client.patch(
        f"/api/gerencia/planes/{nombre_plan}",
        json={"activo": False},
        headers=gerente["headers"],
    )
    catalogo_2 = await http_client.get(
        "/api/pagos/catalogo",
        headers={"Authorization": f"Bearer {tenant_y_usuario['token']}"},
    )
    assert not any(p["nombre"] == nombre_plan for p in catalogo_2.json()["planes"])


# ------------------------------------------------------------
# 6. Price de Stripe
# ------------------------------------------------------------
@pytest.mark.asyncio
async def test_el_price_de_stripe_se_carga_se_cambia_y_se_borra(http_client, gerente, nombre_plan):
    creado = await _crear(
        http_client, gerente["headers"], nombre=nombre_plan, stripe_price_id="price_1Abc"
    )
    assert creado.status_code == 201
    assert creado.json()["stripe_price_id"] == "price_1Abc"

    url = f"/api/gerencia/planes/{nombre_plan}"

    # null = no tocar
    r = await http_client.patch(url, json={"orden": 3}, headers=gerente["headers"])
    assert r.json()["stripe_price_id"] == "price_1Abc"

    r = await http_client.patch(url, json={"stripe_price_id": "price_2Xyz"}, headers=gerente["headers"])
    assert r.json()["stripe_price_id"] == "price_2Xyz"

    # "" = borrarlo
    r = await http_client.patch(url, json={"stripe_price_id": ""}, headers=gerente["headers"])
    assert r.status_code == 200
    assert r.json()["stripe_price_id"] is None
    assert (
        await fetch_one("SELECT stripe_price_id FROM planes WHERE nombre = $1", nombre_plan)
    )["stripe_price_id"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("invalido", ["prod_1Abc", "price_con espacio", "sk_test_123"])
async def test_un_id_que_no_es_un_price_se_rechaza(http_client, gerente, nombre_plan, invalido):
    """Pegar el Product (prod_...) en vez del Price es el error típico."""
    r = await _crear(http_client, gerente["headers"], nombre=nombre_plan, stripe_price_id=invalido)
    assert r.status_code == 422


# ------------------------------------------------------------
# 7. Cupo de números - spec 005a T4 (RF-1)
# ------------------------------------------------------------
@pytest.mark.asyncio
async def test_cupo_nulo_no_toca_cero_quita_y_entero_fija(http_client, gerente, nombre_plan):
    await _crear(
        http_client, gerente["headers"], nombre=nombre_plan, max_numeros_whatsapp=2
    )
    url = f"/api/gerencia/planes/{nombre_plan}"

    r = await http_client.patch(url, json={"orden": 1}, headers=gerente["headers"])
    assert r.json()["max_numeros_whatsapp"] == 2

    r = await http_client.patch(url, json={"max_numeros_whatsapp": 0}, headers=gerente["headers"])
    assert r.status_code == 200
    assert r.json()["max_numeros_whatsapp"] is None

    r = await http_client.patch(url, json={"max_numeros_whatsapp": 3}, headers=gerente["headers"])
    assert r.json()["max_numeros_whatsapp"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("invalido", [-1, 1.5, True])
async def test_cupo_invalido_da_400_sin_cambiar_el_plan(
    http_client, gerente, nombre_plan, invalido
):
    await _crear(
        http_client, gerente["headers"], nombre=nombre_plan, max_numeros_whatsapp=2
    )
    url = f"/api/gerencia/planes/{nombre_plan}"

    r = await http_client.patch(url, json={"max_numeros_whatsapp": invalido}, headers=gerente["headers"])
    assert r.status_code == 400
    assert r.json()["detail"]["codigo"] == "cupo_no_valido"

    fila = await fetch_one("SELECT max_numeros_whatsapp FROM planes WHERE nombre = $1", nombre_plan)
    assert fila["max_numeros_whatsapp"] == 2


@pytest.mark.asyncio
async def test_cualquier_cargo_de_gerencia_puede_editar_el_cupo(
    http_client, db, nombre_plan, gerente
):
    """D40: el cargo no influye en quién edita los planes."""
    from uuid import uuid4 as _uuid4

    await _crear(http_client, gerente["headers"], nombre=nombre_plan, max_numeros_whatsapp=1)

    tid, uid = _uuid4(), _uuid4()
    email = f"gerente-ventas-{uid}@ejemplo.com"
    await execute("INSERT INTO tenants (id, name) VALUES ($1, 'Interno')", tid)
    await execute(
        """
        INSERT INTO portal_users (id, tenant_id, email, password_hash, role, is_active)
        VALUES ($1, $2, $3, $4, 'owner', true)
        """,
        uid,
        tid,
        email,
        hash_password("x" * 12),
    )
    await execute(
        "INSERT INTO gerencia_users (email, full_name, cargo) VALUES ($1, 'Test', 'ventas')",
        email,
    )
    headers = {"Authorization": f"Bearer {crear_access_token(uid, tid, 'owner')}"}
    try:
        r = await http_client.patch(
            f"/api/gerencia/planes/{nombre_plan}",
            json={"max_numeros_whatsapp": 4},
            headers=headers,
        )
        assert r.status_code == 200
        assert r.json()["max_numeros_whatsapp"] == 4
    finally:
        await execute("DELETE FROM gerencia_users WHERE LOWER(email) = LOWER($1)", email)
        await execute("DELETE FROM tenants WHERE id = $1", tid)


@pytest.mark.asyncio
async def test_la_gerencia_del_negocio_no_edita_el_cupo(
    http_client, nombre_plan, tenant_y_usuario, headers_autenticado
):
    r = await http_client.patch(
        f"/api/gerencia/planes/{nombre_plan}",
        json={"max_numeros_whatsapp": 2},
        headers=headers_autenticado,
    )
    assert r.status_code == 403


# ------------------------------------------------------------
# 8. Lista de herramientas por plan - spec 005a T4 (RF-9)
# ------------------------------------------------------------
@pytest.mark.asyncio
async def test_lista_nula_no_toca_vacia_es_ninguna_y_flags_derivados(
    http_client, gerente, nombre_plan
):
    await _crear(http_client, gerente["headers"], nombre=nombre_plan)
    url = f"/api/gerencia/planes/{nombre_plan}"

    r = await http_client.patch(url, json={"orden": 9}, headers=gerente["headers"])
    completa = set(r.json()["herramientas_plan"])
    assert completa == {"calendario", "sql_lectura", "http", "google_sheets", "google_docs"}

    r = await http_client.patch(
        url, json={"herramientas_plan": ["calendario"]}, headers=gerente["headers"]
    )
    assert r.json()["herramientas_plan"] == ["calendario"]
    assert r.json()["calendario_activo"] is True
    assert r.json()["herramientas_activo"] is False

    r = await http_client.patch(url, json={"herramientas_plan": []}, headers=gerente["headers"])
    assert r.json()["herramientas_plan"] == []
    assert r.json()["calendario_activo"] is False
    assert r.json()["herramientas_activo"] is False


@pytest.mark.asyncio
async def test_catalogo_de_familias_para_el_panel(http_client, gerente, headers_autenticado):
    r = await http_client.get("/api/gerencia/planes/familias-herramientas", headers=gerente["headers"])
    assert r.status_code == 200
    assert r.json() == {
        # db_externa y multimedia son opcionales: se ofrecen en el panel pero no
        # entran en los planes por sí solas.
        "familias": [
            "calendario", "sql_lectura", "http", "google_sheets", "google_docs", "db_externa", "multimedia",
            "archivos", "cotizaciones", "tiktok",
        ]
    }

    r = await http_client.get(
        "/api/gerencia/planes/familias-herramientas", headers=headers_autenticado
    )
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_cambios_de_cupo_precio_y_herramientas_quedan_auditados(
    http_client, gerente, nombre_plan
):
    await _crear(
        http_client,
        gerente["headers"],
        nombre=nombre_plan,
        precio_monthly="100.00",
        max_numeros_whatsapp=2,
    )
    url = f"/api/gerencia/planes/{nombre_plan}"

    await http_client.patch(
        url,
        json={"max_numeros_whatsapp": 5, "precio_monthly": "120.00", "herramientas_plan": ["http"]},
        headers=gerente["headers"],
    )

    cupo = await fetch_one(
        "SELECT detalle FROM gerencia_auditoria WHERE accion = 'cupo_cambiado' "
        "AND actor_email = $1 ORDER BY created_at DESC LIMIT 1",
        gerente["email"],
    )
    assert cupo["detalle"]["nombre"] == nombre_plan
    assert cupo["detalle"]["anterior"] == 2
    assert cupo["detalle"]["nuevo"] == 5

    precio = await fetch_one(
        "SELECT detalle FROM gerencia_auditoria WHERE accion = 'precio_del_plan_cambiado' "
        "AND actor_email = $1 ORDER BY created_at DESC LIMIT 1",
        gerente["email"],
    )
    assert precio["detalle"]["anterior"] == "100.00"
    assert precio["detalle"]["nuevo"] == "120.00"

    herramientas = await fetch_one(
        "SELECT detalle FROM gerencia_auditoria WHERE accion = 'herramientas_del_plan_cambiadas' "
        "AND actor_email = $1 ORDER BY created_at DESC LIMIT 1",
        gerente["email"],
    )
    assert herramientas["detalle"]["nombre"] == nombre_plan
    assert herramientas["detalle"]["nuevas"] == ["http"]


@pytest.mark.asyncio
async def test_db_externa_nace_desactivada_y_gerencia_puede_activarla(http_client, gerente, nombre_plan):
    """Familia opcional: un plan nuevo no la trae; gerencia la marca a propósito (y eso enciende herramientas_activo)."""
    r = await _crear(http_client, gerente["headers"], nombre=nombre_plan)
    assert r.status_code == 201, r.text
    assert "db_externa" not in r.json()["herramientas_plan"]
    url = f"/api/gerencia/planes/{nombre_plan}"
    r = await http_client.patch(url, json={"herramientas_plan": ["db_externa"]}, headers=gerente["headers"])
    assert r.status_code == 200, r.text
    assert r.json()["herramientas_plan"] == ["db_externa"]
    assert r.json()["herramientas_activo"] is True


@pytest.mark.asyncio
async def test_tope_llamadas_ia_cero_se_guarda_null_en_alta(http_client, gerente, nombre_plan):
    r = await _crear(http_client, gerente["headers"], nombre=nombre_plan, max_leads_mensuales=0)
    assert r.status_code == 201, r.text
    assert r.json()["max_leads_mensuales"] is None
    fila = await fetch_one("SELECT max_leads_mensuales FROM planes WHERE nombre = $1", nombre_plan)
    assert fila["max_leads_mensuales"] is None


@pytest.mark.asyncio
async def test_tope_llamadas_ia_alta_con_valor_lo_guarda(http_client, gerente, nombre_plan):
    r = await _crear(http_client, gerente["headers"], nombre=nombre_plan, max_leads_mensuales=500)
    assert r.status_code == 201, r.text
    assert r.json()["max_leads_mensuales"] == 500


@pytest.mark.asyncio
async def test_tope_llamadas_ia_patch_cero_quita_tope_null_no_cambia_y_valor_guarda(
    http_client, gerente, nombre_plan
):
    url = f"/api/gerencia/planes/{nombre_plan}"
    r = await _crear(http_client, gerente["headers"], nombre=nombre_plan, max_leads_mensuales=300)
    assert r.json()["max_leads_mensuales"] == 300

    # null = no tocar
    r = await http_client.patch(
        url, json={"max_leads_mensuales": None, "descripcion": "x"}, headers=gerente["headers"]
    )
    assert r.status_code == 200, r.text
    assert r.json()["max_leads_mensuales"] == 300

    # 0 = quitar tope (NULL)
    r = await http_client.patch(url, json={"max_leads_mensuales": 0}, headers=gerente["headers"])
    assert r.status_code == 200, r.text
    assert r.json()["max_leads_mensuales"] is None
    fila = await fetch_one("SELECT max_leads_mensuales FROM planes WHERE nombre = $1", nombre_plan)
    assert fila["max_leads_mensuales"] is None

    # >= 1 = tope
    r = await http_client.patch(url, json={"max_leads_mensuales": 1}, headers=gerente["headers"])
    assert r.status_code == 200, r.text
    assert r.json()["max_leads_mensuales"] == 1
