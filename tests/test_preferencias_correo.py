"""
Preferencias de correo por usuario (services/preferencias_correo.py,
routers/preferencias_correo.py, sql/84).

Las pruebas con BD usan un tenant propio y lo borran al terminar. Las del
espejo, el resumen y el recordatorio de perfil comprueban que se filtra por
categoría y que otra cuenta del mismo negocio sigue recibiendo el correo.
"""

from uuid import uuid4

import pytest

import jobs.perfil_background as perfil_background
import realtime
from deps import ROLES_GERENCIA, ROLES_NEGOCIO
from jobs.alertas_background import _SELECT_EMAILS_GERENCIA
from jobs.perfil_background import job_recordatorio_perfil
from security import crear_access_token, hash_password
from services import correo_espejo, preferencias_correo as prefs
from session import execute, fetch_all, fetch_value

CATEGORIAS_ESPERADAS = {
    "ventas", "conversaciones", "agenda", "canales", "resumen_diario", "recordatorio_perfil",
}


# ============================================================
# Reglas puras
# ============================================================
def test_el_catalogo_tiene_las_categorias_acordadas():
    assert {c.id for c in prefs.CATEGORIAS} == CATEGORIAS_ESPERADAS


def test_cada_tipo_de_alerta_cae_en_una_sola_categoria_del_catalogo():
    assert set(prefs.CATEGORIA_POR_TIPO.values()) <= {c.id for c in prefs.CATEGORIAS}
    # Un dict no puede repetir clave, así que se compara contra la lista de origen.
    todos = [t for tipos in prefs._TIPOS_POR_CATEGORIA.values() for t in tipos]
    assert len(todos) == len(set(todos))


def test_los_tipos_con_correo_propio_no_estan_en_el_mapa():
    for tipo in correo_espejo.TIPOS_SIN_ESPEJO:
        assert tipo not in prefs.CATEGORIA_POR_TIPO


def test_un_tipo_desconocido_cae_en_la_categoria_por_defecto():
    assert prefs.categoria_de_tipo("tipo_que_no_existe") == prefs.CATEGORIA_POR_DEFECTO
    assert prefs.categoria_de_tipo("nuevo_lead") == "ventas"
    assert prefs.categoria_de_tipo("reserva_cancelada") == "agenda"


@pytest.mark.parametrize(
    "rol, esperadas",
    [
        ("owner", CATEGORIAS_ESPERADAS),
        ("superadmin", CATEGORIAS_ESPERADAS),
        ("member", CATEGORIAS_ESPERADAS - {"resumen_diario"}),
        ("vendedor", {"ventas", "conversaciones", "agenda"}),
        ("proveedor", {"ventas", "conversaciones", "agenda"}),
    ],
)
def test_cada_rol_ve_solo_sus_categorias(rol, esperadas):
    assert {c.id for c in prefs.categorias_para_rol(rol)} == esperadas


def test_el_resumen_solo_es_de_gerencia():
    assert prefs.CATEGORIAS_POR_ID["resumen_diario"].roles == ROLES_GERENCIA
    assert prefs.CATEGORIAS_POR_ID["canales"].roles == ROLES_NEGOCIO


# ============================================================
# Fixtures
# ============================================================
@pytest.fixture
async def tenant(db):
    tid = uuid4()
    await execute("INSERT INTO tenants (id, name) VALUES ($1, 'Negocio prefs')", tid)
    yield tid
    await execute("DELETE FROM tenants WHERE id = $1", tid)


async def _cuenta(tenant_id, role="owner"):
    uid = uuid4()
    await execute(
        """
        INSERT INTO portal_users (id, tenant_id, email, password_hash, role, is_active)
        VALUES ($1, $2, $3, $4, $5, true)
        """,
        uid, tenant_id, f"prefs-{uid}@ejemplo.com", hash_password("x" * 12), role,
    )
    return {"id": uid, "headers": {"Authorization": f"Bearer {crear_access_token(uid, tenant_id, role)}"}}


# ============================================================
# API
# ============================================================
@pytest.mark.asyncio
async def test_por_defecto_todo_esta_activo(http_client, tenant):
    c = await _cuenta(tenant)

    r = await http_client.get("/api/preferencias/correo", headers=c["headers"])

    assert r.status_code == 200
    cats = r.json()["categorias"]
    assert {x["id"] for x in cats} == CATEGORIAS_ESPERADAS
    assert all(x["activo"] for x in cats)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rol, esperadas",
    [("member", CATEGORIAS_ESPERADAS - {"resumen_diario"}), ("vendedor", {"ventas", "conversaciones", "agenda"})],
)
async def test_la_api_solo_lista_las_categorias_del_rol(http_client, tenant, rol, esperadas):
    c = await _cuenta(tenant, rol)

    r = await http_client.get("/api/preferencias/correo", headers=c["headers"])

    assert {x["id"] for x in r.json()["categorias"]} == esperadas


@pytest.mark.asyncio
async def test_apagar_y_volver_a_encender_una_categoria(http_client, tenant):
    c = await _cuenta(tenant)

    r = await http_client.put("/api/preferencias/correo", json={"categorias": {"ventas": False}}, headers=c["headers"])
    assert r.status_code == 200
    estado = {x["id"]: x["activo"] for x in r.json()["categorias"]}
    assert estado["ventas"] is False
    assert all(v for k, v in estado.items() if k != "ventas")

    # Otra lectura (otra petición) ve lo mismo.
    r = await http_client.get("/api/preferencias/correo", headers=c["headers"])
    assert {x["id"]: x["activo"] for x in r.json()["categorias"]}["ventas"] is False

    r = await http_client.put("/api/preferencias/correo", json={"categorias": {"ventas": True}}, headers=c["headers"])
    assert all(x["activo"] for x in r.json()["categorias"])
    # Activa = sin fila: solo se guarda lo apagado.
    assert await fetch_value(
        "SELECT COUNT(*) FROM portal_user_preferencias_correo WHERE portal_user_id = $1", c["id"]
    ) == 0


@pytest.mark.asyncio
async def test_apagar_dos_veces_no_duplica_ni_falla(http_client, tenant):
    c = await _cuenta(tenant)
    for _ in range(2):
        r = await http_client.put("/api/preferencias/correo", json={"categorias": {"agenda": False}}, headers=c["headers"])
        assert r.status_code == 200
    assert await fetch_value(
        "SELECT COUNT(*) FROM portal_user_preferencias_correo WHERE portal_user_id = $1", c["id"]
    ) == 1


@pytest.mark.asyncio
async def test_solo_cambian_las_categorias_enviadas(http_client, tenant):
    c = await _cuenta(tenant)
    await http_client.put("/api/preferencias/correo", json={"categorias": {"ventas": False}}, headers=c["headers"])

    r = await http_client.put("/api/preferencias/correo", json={"categorias": {"agenda": False}}, headers=c["headers"])

    estado = {x["id"]: x["activo"] for x in r.json()["categorias"]}
    assert estado["ventas"] is False and estado["agenda"] is False


@pytest.mark.asyncio
async def test_una_categoria_inventada_es_422_y_no_guarda_nada(http_client, tenant):
    c = await _cuenta(tenant)

    r = await http_client.put(
        "/api/preferencias/correo", json={"categorias": {"ventas": False, "inventada": False}}, headers=c["headers"]
    )

    assert r.status_code == 422
    assert await fetch_value(
        "SELECT COUNT(*) FROM portal_user_preferencias_correo WHERE portal_user_id = $1", c["id"]
    ) == 0


@pytest.mark.asyncio
async def test_una_categoria_de_otro_rol_es_422(http_client, tenant):
    vendedor = await _cuenta(tenant, "vendedor")
    member = await _cuenta(tenant, "member")

    r = await http_client.put("/api/preferencias/correo", json={"categorias": {"canales": False}}, headers=vendedor["headers"])
    assert r.status_code == 422
    # El resumen diario es solo de owner/superadmin.
    r = await http_client.put("/api/preferencias/correo", json={"categorias": {"resumen_diario": False}}, headers=member["headers"])
    assert r.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("cuerpo", [{}, {"categorias": {}}, {"categorias": {"ventas": "quizá"}}])
async def test_cuerpos_invalidos_son_422(http_client, tenant, cuerpo):
    c = await _cuenta(tenant)
    r = await http_client.put("/api/preferencias/correo", json=cuerpo, headers=c["headers"])
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_sin_sesion_es_401(http_client):
    assert (await http_client.get("/api/preferencias/correo")).status_code == 401
    r = await http_client.put("/api/preferencias/correo", json={"categorias": {"ventas": False}})
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_cada_cuenta_tiene_sus_propias_preferencias(http_client, tenant):
    a = await _cuenta(tenant)
    b = await _cuenta(tenant, "member")
    await http_client.put("/api/preferencias/correo", json={"categorias": {"ventas": False}}, headers=a["headers"])

    r = await http_client.get("/api/preferencias/correo", headers=b["headers"])

    assert all(x["activo"] for x in r.json()["categorias"])


@pytest.mark.asyncio
async def test_borrar_la_cuenta_se_lleva_sus_preferencias(http_client, tenant):
    c = await _cuenta(tenant)
    await http_client.put("/api/preferencias/correo", json={"categorias": {"ventas": False}}, headers=c["headers"])

    await execute("DELETE FROM portal_users WHERE id = $1", c["id"])

    assert await fetch_value(
        "SELECT COUNT(*) FROM portal_user_preferencias_correo WHERE portal_user_id = $1", c["id"]
    ) == 0


# ============================================================
# Filtrado de destinatarios
# ============================================================
async def _apagar(uid, categoria):
    await prefs.guardar(uid, {categoria: False})


@pytest.mark.asyncio
async def test_el_espejo_salta_a_quien_apago_la_categoria_y_sigue_con_el_resto(tenant):
    a = await _cuenta(tenant)
    b = await _cuenta(tenant, "member")
    await _apagar(a["id"], "ventas")

    ventas = await correo_espejo.cuentas_de_la_alerta(tenant, None, "ventas")
    agenda = await correo_espejo.cuentas_de_la_alerta(tenant, None, "agenda")

    assert {c["id"] for c in ventas} == {b["id"]}
    # Apagar ventas no toca agenda.
    assert {c["id"] for c in agenda} == {a["id"], b["id"]}


@pytest.mark.asyncio
async def test_sin_categoria_no_se_filtra_nada(tenant):
    a = await _cuenta(tenant)
    await _apagar(a["id"], "ventas")

    todas = await correo_espejo.cuentas_de_la_alerta(tenant, None)

    assert {c["id"] for c in todas} == {a["id"]}


@pytest.mark.asyncio
async def test_una_alerta_personal_respeta_la_preferencia_de_su_destinatario(tenant):
    v = await _cuenta(tenant, "vendedor")

    assert [c["id"] for c in await correo_espejo.cuentas_de_la_alerta(tenant, v["id"], "ventas")] == [v["id"]]

    await _apagar(v["id"], "ventas")

    assert await correo_espejo.cuentas_de_la_alerta(tenant, v["id"], "ventas") == []


@pytest.mark.asyncio
async def test_espejar_manda_el_correo_solo_a_quien_no_lo_apago(tenant, monkeypatch):
    a = await _cuenta(tenant)
    b = await _cuenta(tenant, "member")
    await _apagar(a["id"], "ventas")
    enviados: list[str] = []

    async def enviar(destino, titulo, mensaje):
        enviados.append(destino)

    monkeypatch.setattr(correo_espejo, "enviar_notificacion_negocio", enviar)
    emails = {
        c["id"]: await fetch_value("SELECT email FROM portal_users WHERE id = $1", c["id"]) for c in (a, b)
    }

    n = await correo_espejo.espejar(tenant, "nuevo_lead", "Lead", "Mensaje")

    assert n == 1
    assert enviados == [emails[b["id"]]]
    # Un tipo de otra categoría sí le llega a quien apagó "ventas".
    enviados.clear()
    assert await correo_espejo.espejar(tenant, "reserva_creada", "Cita", "Mensaje") == 2


@pytest.mark.asyncio
async def test_el_resumen_diario_excluye_a_quien_lo_apago(tenant):
    a = await _cuenta(tenant)
    b = await _cuenta(tenant, "superadmin")
    await _apagar(a["id"], "resumen_diario")

    filas = await fetch_all(_SELECT_EMAILS_GERENCIA, tenant, list(ROLES_GERENCIA), "resumen_diario")

    assert len(filas) == 1
    assert filas[0]["email"] == await fetch_value("SELECT email FROM portal_users WHERE id = $1", b["id"])


@pytest.mark.asyncio
async def test_apagar_el_recordatorio_de_perfil_quita_el_correo_pero_no_la_campana(tenant, monkeypatch):
    correos: list[str] = []
    emitidos: list[str] = []

    async def enviar(destino, nombre, faltantes, dias):
        correos.append(destino)

    async def emit(evento, datos, room=None):
        emitidos.append(evento)

    monkeypatch.setattr(perfil_background, "enviar_recordatorio_perfil", enviar)
    monkeypatch.setattr(realtime.sio, "emit", emit)
    a = await _cuenta(tenant)
    b = await _cuenta(tenant, "member")
    await _apagar(a["id"], "recordatorio_perfil")

    assert await job_recordatorio_perfil([a["id"], b["id"]]) == 2

    # Los dos tuvieron su recordatorio (contador y campana); solo b recibió el correo.
    assert correos == [await fetch_value("SELECT email FROM portal_users WHERE id = $1", b["id"])]
    assert await fetch_value(
        "SELECT COUNT(*) FROM alertas WHERE portal_user_id = $1 AND tipo = 'perfil_incompleto'", a["id"]
    ) == 1
