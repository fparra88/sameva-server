"""
Formularios del negocio (routers/formularios*.py, services/formularios*.py, sql/87).

Necesitan BD con `sql/87_formularios.sql` aplicada: si falta, se omiten. El proveedor de
WhatsApp es un doble, sin red.
"""

from uuid import uuid4

import pytest

from config import settings
from services import cuenta_global_wa, formularios, formularios_envio
from services.limite_publico import reiniciar
from services.whatsapp import ProveedorWhatsAppError, ResultadoEnvio
from session import execute, fetch_one, fetch_value

CAMPOS = [
    {"id": "nombre", "tipo": "texto", "etiqueta": "Nombre", "obligatorio": True},
    {"id": "color", "tipo": "opcion", "etiqueta": "Color", "opciones": ["Rojo", "Azul"]},
]


@pytest.fixture(autouse=True)
async def _con_esquema(db):
    if not await fetch_value("SELECT to_regclass('public.formularios') IS NOT NULL"):
        pytest.skip("Falta aplicar sql/87_formularios.sql")
    reiniciar()
    yield
    reiniciar()


@pytest.fixture
def habilitar(monkeypatch, tenant_y_usuario):
    def _poner(cupo=10):
        monkeypatch.setattr(settings, "FORMS_TENANTS", f"{tenant_y_usuario['tenant_id']}:{cupo}")

    return _poner


class ProveedorFalso:
    def __init__(self, falla=False):
        self.llamadas = []
        self.falla = falla

    async def enviar_plantilla_con_componentes(self, destinatario, plantilla, idioma, componentes):
        self.llamadas.append((destinatario, plantilla, componentes))
        if self.falla:
            raise ProveedorWhatsAppError("boom", status_code=500)
        return ResultadoEnvio(id_mensaje=f"wamid.{len(self.llamadas)}")


@pytest.fixture
def envio_activo(monkeypatch):
    prov = ProveedorFalso()

    async def _prov():
        return prov

    monkeypatch.setattr(settings, "FORMS_ENVIO_ACTIVO", True)
    monkeypatch.setattr(settings, "FORMS_PLANTILLA_GLOBAL", "formulario_aviso")
    monkeypatch.setattr(cuenta_global_wa, "obtener_proveedor_global", _prov)
    return prov


async def _crear(http_client, headers, publicar=True):
    r = await http_client.post(
        "/api/formularios", headers=headers, json={"titulo": "Encuesta", "campos": CAMPOS, "mensaje_final": "Gracias"}
    )
    assert r.status_code == 201, r.text
    f = r.json()
    if publicar:
        r = await http_client.put(f"/api/formularios/{f['id']}/estado", headers=headers, json={"estado": "publicado"})
        assert r.status_code == 200, r.text
        f = r.json()
    return f


# ---------------- habilitación ----------------
async def test_negocio_fuera_de_la_lista_es_403(http_client, headers_autenticado):
    r = await http_client.get("/api/formularios", headers=headers_autenticado)
    assert r.status_code == 403
    assert r.json()["detail"]["codigo"] == "servicio_no_habilitado"


async def test_crud_y_aislamiento_entre_negocios(http_client, headers_autenticado, habilitar):
    habilitar()
    f = await _crear(http_client, headers_autenticado, publicar=False)
    assert f["estado"] == "borrador" and len(f["slug"]) >= 16
    r = await http_client.patch(f"/api/formularios/{f['id']}", headers=headers_autenticado, json={"titulo": "Otro"})
    assert r.json()["titulo"] == "Otro"
    # un campo inválido es 422, no 500
    r = await http_client.patch(
        f"/api/formularios/{f['id']}", headers=headers_autenticado, json={"campos": [{"id": "X", "tipo": "texto", "etiqueta": "a"}]}
    )
    assert r.status_code == 422
    # no se puede publicar vacío
    vacio = (await http_client.post("/api/formularios", headers=headers_autenticado, json={"titulo": "Vacío"})).json()
    r = await http_client.put(f"/api/formularios/{vacio['id']}/estado", headers=headers_autenticado, json={"estado": "publicado"})
    assert r.status_code == 409
    # de otro negocio: 404
    r = await http_client.get(f"/api/formularios/{uuid4()}", headers=headers_autenticado)
    assert r.status_code == 404


# ---------------- público ----------------
async def test_responder_publico_y_csv(http_client, headers_autenticado, habilitar):
    habilitar()
    f = await _crear(http_client, headers_autenticado)
    vista = (await http_client.get(f"/api/f/{f['slug']}")).json()
    assert set(vista) == {"titulo", "descripcion", "campos", "mensaje_final", "ya_respondido"}
    r = await http_client.post(f"/api/f/{f['slug']}/responder", json={"datos": {"nombre": "=HYPERLINK(1)", "color": "Rojo"}})
    assert r.status_code == 201 and r.json()["mensaje_final"] == "Gracias"
    r = await http_client.post(f"/api/f/{f['slug']}/responder", json={"datos": {"color": "Rojo"}})
    assert r.status_code == 422 and "nombre" in r.json()["detail"]["errores"]
    r = await http_client.post(f"/api/f/{f['slug']}/responder", json={"datos": {"nombre": "x"}, "extra": 1})
    assert r.status_code == 422
    csv = (await http_client.get(f"/api/formularios/{f['id']}/respuestas.csv", headers=headers_autenticado)).text
    assert "'=HYPERLINK(1)" in csv  # fórmulas neutralizadas
    # con respuestas ya no se cambian los campos
    r = await http_client.patch(f"/api/formularios/{f['id']}", headers=headers_autenticado, json={"campos": CAMPOS[:1]})
    assert r.status_code == 409


async def test_honeypot_no_guarda(http_client, headers_autenticado, habilitar):
    habilitar()
    f = await _crear(http_client, headers_autenticado)
    r = await http_client.post(f"/api/f/{f['slug']}/responder", json={"datos": {"nombre": "bot"}, "sitio_web": "http://x"})
    assert r.status_code == 201
    assert await fetch_value("SELECT COUNT(*) FROM formulario_respuestas WHERE formulario_id = $1", f["id"]) == 0


async def test_no_publicado_o_negocio_sin_servicio_es_404(http_client, headers_autenticado, habilitar, monkeypatch):
    habilitar()
    borrador = await _crear(http_client, headers_autenticado, publicar=False)
    assert (await http_client.get(f"/api/f/{borrador['slug']}")).status_code == 404
    pub = await _crear(http_client, headers_autenticado)
    assert (await http_client.get(f"/api/f/{pub['slug']}")).status_code == 200
    monkeypatch.setattr(settings, "FORMS_TENANTS", "")
    assert (await http_client.get(f"/api/f/{pub['slug']}")).status_code == 404
    assert (await http_client.get("/api/f/no-existe-este-slug")).status_code == 404


async def test_limite_por_ip(http_client, headers_autenticado, habilitar):
    habilitar()
    f = await _crear(http_client, headers_autenticado)
    codigos = [(await http_client.get(f"/api/f/{f['slug']}")).status_code for _ in range(62)]
    assert codigos[0] == 200 and codigos[-1] == 429


# ---------------- envío ----------------
async def test_envio_descuenta_cupo_token_un_solo_uso_y_omite_repetidos(
    http_client, headers_autenticado, habilitar, envio_activo, tenant_y_usuario
):
    habilitar(cupo=3)
    f = await _crear(http_client, headers_autenticado)
    cuerpo = {"telefonos": ["5512345678", "+52 55 1234 5678", "55-9999-0000", "no-es-tel"], "declara_permiso": True}
    r = await http_client.post(f"/api/formularios/{f['id']}/envios", headers=headers_autenticado, json=cuerpo)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["enviados"] == 2  # los dos primeros son el mismo número
    estados = {x["estado"] for x in out["resultados"]}
    assert "omitido_telefono" in estados
    assert out["cupo"]["usado"] == out["enviados"]
    # mismo destinatario otra vez: omitido, sin gastar
    r2 = await http_client.post(f"/api/formularios/{f['id']}/envios", headers=headers_autenticado, json={"telefonos": ["5512345678"], "declara_permiso": True})
    assert r2.json()["resultados"][0]["estado"] == "omitido_repetido"
    assert r2.json()["cupo"]["usado"] == out["cupo"]["usado"]
    # el enlace del WhatsApp contiene el token, que sirve una sola vez
    enlace = envio_activo.llamadas[0][2][0]["parameters"][2]["text"]
    token = enlace.split("?t=")[1]
    assert await fetch_value("SELECT estado FROM formulario_envios WHERE token = $1", token) == "enviado"
    ok = await http_client.post(f"/api/f/{f['slug']}/responder", json={"datos": {"nombre": "Ana"}, "token": token})
    assert ok.status_code == 201
    otra = await http_client.post(f"/api/f/{f['slug']}/responder", json={"datos": {"nombre": "Ana"}, "token": token})
    assert otra.status_code == 409
    falso = await http_client.post(f"/api/f/{f['slug']}/responder", json={"datos": {"nombre": "Ana"}, "token": "x" * 30})
    assert falso.status_code == 404


async def test_envio_exige_declaracion_publicado_y_apagado(http_client, headers_autenticado, habilitar, envio_activo, monkeypatch):
    habilitar()
    f = await _crear(http_client, headers_autenticado)
    r = await http_client.post(f"/api/formularios/{f['id']}/envios", headers=headers_autenticado, json={"telefonos": ["5512345678"]})
    assert r.status_code == 422 and r.json()["detail"]["codigo"] == "falta_declaracion"
    borrador = await _crear(http_client, headers_autenticado, publicar=False)
    r = await http_client.post(f"/api/formularios/{borrador['id']}/envios", headers=headers_autenticado, json={"telefonos": ["5512345678"], "declara_permiso": True})
    assert r.status_code == 409
    monkeypatch.setattr(settings, "FORMS_ENVIO_ACTIVO", False)
    r = await http_client.post(f"/api/formularios/{f['id']}/envios", headers=headers_autenticado, json={"telefonos": ["5512345678"], "declara_permiso": True})
    assert r.status_code == 503 and envio_activo.llamadas == []


async def test_cupo_agotado_no_envia_nada(http_client, headers_autenticado, habilitar, envio_activo):
    habilitar(cupo=1)
    f = await _crear(http_client, headers_autenticado)
    r = await http_client.post(
        f"/api/formularios/{f['id']}/envios", headers=headers_autenticado, json={"telefonos": ["5512345678", "5587654321"], "declara_permiso": True}
    )
    assert r.status_code == 409 and r.json()["detail"]["codigo"] == "cupo_agotado"
    assert envio_activo.llamadas == []


async def test_fallo_del_proveedor_libera_el_cupo(http_client, headers_autenticado, habilitar, envio_activo):
    habilitar(cupo=2)
    envio_activo.falla = True
    f = await _crear(http_client, headers_autenticado)
    r = await http_client.post(f"/api/formularios/{f['id']}/envios", headers=headers_autenticado, json={"telefonos": ["5512345678"], "declara_permiso": True})
    assert r.status_code == 200
    assert r.json()["fallidos"] == 1 and r.json()["cupo"]["usado"] == 0


async def test_no_se_envia_a_quien_pidio_baja(http_client, headers_autenticado, habilitar, envio_activo):
    habilitar()
    await execute("INSERT INTO formulario_bajas (telefono) VALUES ('+525512345678') ON CONFLICT DO NOTHING")
    try:
        f = await _crear(http_client, headers_autenticado)
        r = await http_client.post(f"/api/formularios/{f['id']}/envios", headers=headers_autenticado, json={"telefonos": ["5512345678"], "declara_permiso": True})
        assert r.json()["resultados"][0]["estado"] == "omitido_baja"
        assert envio_activo.llamadas == []
    finally:
        await execute("DELETE FROM formulario_bajas WHERE telefono = '+525512345678'")


async def test_reserva_de_cupo_es_atomica(habilitar, tenant_y_usuario):
    import asyncio

    tenant = tenant_y_usuario["tenant_id"]
    res = await asyncio.gather(*(formularios.reservar_cupo(tenant, 1, 3) for _ in range(8)))
    assert sum(1 for ok, _, _ in res if ok) == 3
    await formularios.liberar_cupo(tenant, 2)
    assert await fetch_value("SELECT usado FROM formulario_cupo_uso WHERE tenant_id = $1", tenant) == 1


def test_parametros_de_plantilla_sin_saltos_de_linea():
    comp = formularios_envio.componentes_plantilla("Mi\nNegocio  S.A.", "Título\tlargo " * 20, "https://x/f/a?t=b")
    textos = [p["text"] for p in comp[0]["parameters"]]
    assert "\n" not in textos[0] and "\t" not in textos[1] and len(textos[1]) <= 60 and textos[2].startswith("https://")


async def test_baja_entrante_registra_y_consume(monkeypatch, db):
    from services import respuesta_cuenta_global as rcg

    enviados = []

    async def _texto(tel, txt):
        enviados.append(tel)

    monkeypatch.setattr(cuenta_global_wa, "enviar_texto_global", _texto)
    monkeypatch.setattr(rcg, "_tenant_global", lambda: uuid4())

    async def _linea(*_):
        return True

    monkeypatch.setattr(rcg, "_es_linea_global", _linea)
    tenant = uuid4()
    await execute("INSERT INTO tenants (id, name) VALUES ($1, 'T baja')", tenant)
    try:
        form = await fetch_value(
            "INSERT INTO formularios (tenant_id, titulo, slug) VALUES ($1, 'x', $2) RETURNING id", tenant, "s" * 24
        )
        await execute(
            "INSERT INTO formulario_envios (formulario_id, tenant_id, telefono, token, estado, enviado_en) VALUES ($1,$2,'+525511112222','t1','enviado',NOW())",
            form,
            tenant,
        )
        evento = {"entry": [{"changes": [{"value": {"messages": [{"from": "5215511112222", "text": {"body": "STOP"}}]}}]}]}
        assert await formularios_envio.procesar_baja_entrante(evento, "pn") is True
        assert await fetch_one("SELECT 1 AS x FROM formulario_bajas WHERE telefono = '+525511112222'")
        assert enviados == ["+525511112222"]
        # otro mensaje cualquiera no se consume
        evento["entry"][0]["changes"][0]["value"]["messages"][0]["text"]["body"] = "hola"
        assert await formularios_envio.procesar_baja_entrante(evento, "pn") is False
    finally:
        await execute("DELETE FROM formulario_bajas WHERE telefono = '+525511112222'")
        await execute("DELETE FROM tenants WHERE id = $1", tenant)
