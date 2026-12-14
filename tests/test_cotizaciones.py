"""
Cotizaciones en PDF (services/cotizaciones.py, routers/cotizaciones.py,
POST /conversaciones/{id}/cotizacion, sql/82).

Las primeras pruebas son puras (cálculo, validación, render sin red). Las de
endpoints usan la BD de pruebas y sustituyen solo el envío a WhatsApp.
"""

import struct
import zlib
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from config import settings
from security import crear_access_token, hash_password
from services import conversaciones as conv_svc
from services import cotizaciones as svc
from session import execute, fetch_one, fetch_value

pytestmark = pytest.mark.usefixtures("plan_enterprise")


def png_valido(ancho: int = 40, alto: int = 20) -> bytes:
    """PNG RGB real (WeasyPrint lo decodifica al incrustarlo)."""
    def bloque(tipo: bytes, datos: bytes) -> bytes:
        return struct.pack(">I", len(datos)) + tipo + datos + struct.pack(">I", zlib.crc32(tipo + datos))

    filas = b"".join(b"\x00" + b"\x00\x38\x83" * ancho for _ in range(alto))
    return (
        b"\x89PNG\r\n\x1a\n"
        + bloque(b"IHDR", struct.pack(">IIBBBBB", ancho, alto, 8, 2, 0, 0, 0))
        + bloque(b"IDAT", zlib.compress(filas))
        + bloque(b"IEND", b"")
    )


PARTIDAS = [
    {"descripcion": "Sala 3 piezas", "cantidad": 1, "precio_unitario": "15999.90"},
    {"descripcion": "Mesa de centro", "cantidad": 2, "precio_unitario": "2500"},
]


# ============================================================
# Cálculo y validación (sin BD)
# ============================================================
def test_iva_agregado_se_suma_al_subtotal():
    t = svc.calcular_totales(svc.normalizar_partidas(PARTIDAS), "agregar", Decimal("16"))
    assert (t.subtotal, t.iva, t.total) == (Decimal("20999.90"), Decimal("3359.98"), Decimal("24359.88"))


def test_iva_incluido_se_desglosa_del_total():
    t = svc.calcular_totales(svc.normalizar_partidas(PARTIDAS), "incluido", Decimal("16"))
    assert t.total == Decimal("20999.90")
    assert t.subtotal + t.iva == t.total
    assert t.subtotal == Decimal("18103.36")


def test_sin_iva():
    t = svc.calcular_totales(svc.normalizar_partidas(PARTIDAS), "sin_iva", Decimal("16"))
    assert t.iva == 0 and t.total == t.subtotal == Decimal("20999.90")


@pytest.mark.parametrize(
    "partidas",
    [
        [],
        [{"descripcion": "", "cantidad": 1, "precio_unitario": 1}],
        [{"descripcion": "x", "cantidad": 0, "precio_unitario": 1}],
        [{"descripcion": "x", "cantidad": 1, "precio_unitario": -5}],
        [{"descripcion": "x", "cantidad": 1, "precio_unitario": "abc"}],
        [{"descripcion": "x", "cantidad": 1, "precio_unitario": "NaN"}],
        [{"descripcion": "x", "cantidad": 1, "precio_unitario": 1}] * 101,
    ],
)
def test_partidas_invalidas(partidas):
    with pytest.raises(ValueError):
        svc.normalizar_partidas(partidas)


@pytest.mark.parametrize(
    "cambio",
    [
        {"color_primario": "red"},
        {"color_primario": "#12345G"},
        {"fuente": "Comic Sans"},
        {"diseno": "<script>"},
        {"prefijo_folio": "COT/../"},
        {"tasa_iva": "200"},
        {"vigencia_dias": 0},
        {"pie": "x" * 301},
    ],
)
def test_plantilla_rechaza_valores_fuera_de_lista(cambio):
    with pytest.raises(ValueError):
        svc.validar_plantilla(cambio)


def _html(**cambios):
    plantilla = svc.validar_plantilla(cambios)
    partidas = svc.normalizar_partidas(
        [{"descripcion": "<script>alert(1)</script>", "cantidad": 1, "precio_unitario": 10}]
    )
    return svc.armar_html(
        plantilla=plantilla, nombre_negocio="Negocio", logo=None, folio="COT-0001",
        fecha=date(2026, 12, 10), vigencia_hasta=date(2026, 12, 25),
        cliente_nombre="{{ 7*7 }}", cliente_contacto="", emisor="Ana", notas="",
        partidas=partidas, totales=svc.calcular_totales(partidas, "agregar", Decimal("16")),
    )


def test_lo_que_escribe_el_negocio_o_el_cliente_llega_escapado():
    html = _html(razon_social="<img src=x onerror=alert(1)>")
    assert "<script>alert" not in html
    assert "<img src=x" not in html
    assert "&lt;script&gt;" in html
    # Jinja no evalúa lo que llega como dato.
    assert "{{ 7*7 }}" in html and ">49<" not in html


def test_la_fuente_entra_sin_escapar_en_el_css():
    assert '"Liberation Serif"' in _html(fuente="serif")


def test_el_pdf_se_genera():
    pdf = svc._pdf_sync(_html())
    assert pdf.startswith(b"%PDF")


def test_weasyprint_no_descarga_nada_que_no_sea_data(monkeypatch):
    """Ni http ni file: el fetcher solo acepta data: (SSRF)."""
    import urllib.request

    abiertas = []
    monkeypatch.setattr(
        urllib.request.OpenerDirector, "open",
        lambda self, *a, **k: abiertas.append(a) or (_ for _ in ()).throw(AssertionError("red")),
    )
    html = (
        '<html><body><img src="http://169.254.169.254/latest/meta-data/">'
        '<img src="file:///etc/passwd"><link rel="stylesheet" href="http://ejemplo.com/x.css">'
        "</body></html>"
    )
    assert svc._pdf_sync(html).startswith(b"%PDF")
    assert abiertas == []


# ============================================================
# Endpoints
# ============================================================
@pytest.fixture
def h(tenant_y_usuario):
    return {"Authorization": f"Bearer {tenant_y_usuario['token']}"}


async def _usuario(tenant_id, role):
    uid = uuid4()
    await execute(
        """
        INSERT INTO portal_users (id, tenant_id, email, password_hash, role, is_active, full_name)
        VALUES ($1, $2, $3, $4, $5, true, $6)
        """,
        uid, tenant_id, f"{role}-{uid}@ejemplo.com", hash_password("x"), role, f"Persona {role}",
    )
    return uid, {"Authorization": f"Bearer {crear_access_token(uid, tenant_id, role)}"}


async def _conversacion(tenant_id, estado_pipeline=None, whatsapp="523300000000"):
    user_id = await fetch_value(
        "INSERT INTO users (tenant_id, display_name, whatsapp_id) VALUES ($1, 'Ana López', $2) RETURNING id",
        tenant_id, whatsapp,
    )
    conv_id = await fetch_value(
        "INSERT INTO conversations (tenant_id, user_id, channel_type, status) VALUES ($1, $2, 'whatsapp', 'transferred') RETURNING id",
        tenant_id, user_id,
    )
    if estado_pipeline:
        await execute(
            "INSERT INTO client_pipeline (tenant_id, user_id, estado) VALUES ($1, $2, $3)",
            tenant_id, user_id, estado_pipeline,
        )
    return conv_id, user_id


@pytest.fixture
def envio_falso(monkeypatch):
    """Sustituye solo lo que habla con WhatsApp."""
    enviados = []

    async def preparar(tenant_id, conversacion_id):
        return "whatsapp", "523300000000", {"bsp_provider": "neuroapi", "access_token": "k", "phone_number_id": "1"}

    async def mandar(cred, destinatario, info, url, leyenda):
        enviados.append(SimpleNamespace(destinatario=destinatario, info=info, url=url, leyenda=leyenda))

    monkeypatch.setattr(conv_svc, "_preparar_envio", preparar)
    monkeypatch.setattr(conv_svc, "_mandar_media", mandar)
    monkeypatch.setattr(settings, "BASE_URL_BACKEND", "https://api.ejemplo.com")
    return enviados


async def test_plantilla_por_defecto_y_guardar(http_client, h):
    r = await http_client.get("/api/cotizaciones/plantilla", headers=h)
    assert r.status_code == 200
    assert r.json()["color_primario"] == "#003883" and r.json()["tiene_logo"] is False

    cuerpo = {**r.json(), "color_primario": "#aa0000", "razon_social": "Muebles Rogelio", "prefijo_folio": "mr"}
    r = await http_client.put("/api/cotizaciones/plantilla", headers=h, json=cuerpo)
    assert r.status_code == 200, r.text
    assert r.json()["color_primario"] == "#AA0000"
    assert r.json()["prefijo_folio"] == "MR"


async def test_plantilla_con_color_invalido_es_422(http_client, h):
    r = await http_client.put("/api/cotizaciones/plantilla", headers=h, json={"color_primario": "url(http://x)"})
    assert r.status_code == 422


async def test_logo_sube_se_ve_y_se_borra(http_client, h):
    png = png_valido()
    r = await http_client.put(
        "/api/cotizaciones/plantilla/logo", headers=h, files={"archivo": ("logo.png", png, "image/png")}
    )
    assert r.status_code == 200, r.text
    assert r.json()["tiene_logo"] is True and r.json()["logo_version"]
    r = await http_client.get("/api/cotizaciones/plantilla/logo", headers=h)
    assert r.status_code == 200 and r.content == png
    r = await http_client.delete("/api/cotizaciones/plantilla/logo", headers=h)
    assert r.status_code == 204
    assert (await http_client.get("/api/cotizaciones/plantilla/logo", headers=h)).status_code == 404


async def test_logo_disfrazado_o_enorme_se_rechaza(http_client, h):
    r = await http_client.put(
        "/api/cotizaciones/plantilla/logo", headers=h,
        files={"archivo": ("logo.png", b"%PDF-1.7 no soy imagen", "image/png")},
    )
    assert r.status_code == 415
    r = await http_client.put(
        "/api/cotizaciones/plantilla/logo", headers=h,
        files={"archivo": ("logo.png", png_valido(1300, 10), "image/png")},
    )
    assert r.status_code == 422
    r = await http_client.put(
        "/api/cotizaciones/plantilla/logo", headers=h,
        files={"archivo": ("logo.png", b"\x89PNG" + b"0" * (svc.LOGO_MAX_BYTES + 10), "image/png")},
    )
    assert r.status_code == 413


async def test_vista_previa_con_valores_sin_guardar(http_client, h):
    await http_client.put(
        "/api/cotizaciones/plantilla/logo", headers=h, files={"archivo": ("logo.png", png_valido(), "image/png")}
    )
    r = await http_client.post("/api/cotizaciones/plantilla/vista-previa", headers=h, json={"diseno": "moderno"})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/pdf" and r.content.startswith(b"%PDF")
    # No se guardó nada.
    assert (await http_client.get("/api/cotizaciones/plantilla", headers=h)).json()["diseno"] == "clasico"


async def test_member_ve_la_plantilla_pero_no_la_cambia(http_client, tenant_y_usuario):
    _, hm = await _usuario(tenant_y_usuario["tenant_id"], "member")
    assert (await http_client.get("/api/cotizaciones/plantilla", headers=hm)).status_code == 200
    assert (await http_client.put("/api/cotizaciones/plantilla", headers=hm, json={})).status_code == 403
    r = await http_client.put(
        "/api/cotizaciones/plantilla/logo", headers=hm, files={"archivo": ("l.png", png_valido(), "image/png")}
    )
    assert r.status_code == 403


async def test_enviar_cotizacion_desde_la_bandeja(http_client, h, tenant_y_usuario, envio_falso):
    tenant_id = tenant_y_usuario["tenant_id"]
    conv_id, user_id = await _conversacion(tenant_id, estado_pipeline="contactado")

    r = await http_client.post(
        f"/api/conversaciones/{conv_id}/cotizacion", headers=h,
        json={"partidas": PARTIDAS, "notas": "Entrega en 10 días"},
    )
    assert r.status_code == 201, r.text
    cot = r.json()["cotizacion"]
    assert cot["folio"] == "COT-0001"
    assert Decimal(cot["total"]) == Decimal("24359.88")
    assert cot["estado"] == "enviada" and cot["cliente_nombre"] == "Ana López"

    # Se mandó el PDF por WhatsApp con una URL pública que vence.
    assert len(envio_falso) == 1
    assert envio_falso[0].info.mime == "application/pdf"
    assert envio_falso[0].info.nombre == "Cotizacion-COT-0001.pdf"
    assert envio_falso[0].url.startswith("https://api.ejemplo.com/api/media/")

    # El lead pasó a 'cotizado' con el total.
    pipe = await fetch_one("SELECT estado, monto_estimado FROM client_pipeline WHERE user_id = $1", user_id)
    assert pipe["estado"] == "cotizado" and pipe["monto_estimado"] == Decimal("24359.88")

    # El siguiente folio es consecutivo.
    r = await http_client.post(f"/api/conversaciones/{conv_id}/cotizacion", headers=h, json={"partidas": PARTIDAS[:1]})
    assert r.json()["cotizacion"]["folio"] == "COT-0002"

    lista = (await http_client.get(f"/api/cotizaciones?conversacion_id={conv_id}", headers=h)).json()
    assert [c["folio"] for c in lista] == ["COT-0002", "COT-0001"]
    r = await http_client.get(f"/api/cotizaciones/{cot['id']}/pdf", headers=h)
    assert r.status_code == 200 and r.content.startswith(b"%PDF")


async def test_el_cliente_no_manda_los_totales(http_client, h, tenant_y_usuario, envio_falso):
    conv_id, _ = await _conversacion(tenant_y_usuario["tenant_id"])
    r = await http_client.post(
        f"/api/conversaciones/{conv_id}/cotizacion", headers=h,
        json={"partidas": [{"descripcion": "x", "cantidad": 3, "precio_unitario": 10}], "total": 1},
    )
    assert Decimal(r.json()["cotizacion"]["total"]) == Decimal("34.80")


async def test_partidas_invalidas_no_gastan_folio(http_client, h, tenant_y_usuario, envio_falso):
    conv_id, _ = await _conversacion(tenant_y_usuario["tenant_id"])
    r = await http_client.post(f"/api/conversaciones/{conv_id}/cotizacion", headers=h, json={"partidas": []})
    assert r.status_code == 422
    assert envio_falso == []
    assert await fetch_value(
        "SELECT COUNT(*) FROM cotizaciones WHERE tenant_id = $1", tenant_y_usuario["tenant_id"]
    ) == 0


async def test_otro_negocio_no_ve_ni_descarga(http_client, h, tenant_y_usuario, envio_falso):
    conv_id, _ = await _conversacion(tenant_y_usuario["tenant_id"])
    cot = (await http_client.post(
        f"/api/conversaciones/{conv_id}/cotizacion", headers=h, json={"partidas": PARTIDAS}
    )).json()["cotizacion"]

    otro_tenant = uuid4()
    await execute("INSERT INTO tenants (id, name) VALUES ($1, 'Otro')", otro_tenant)
    await execute(
        "INSERT INTO tenant_subscriptions (tenant_id, plan, estado, precio_monthly) VALUES ($1, 'enterprise', 'activa', 1)",
        otro_tenant,
    )
    try:
        _, ho = await _usuario(otro_tenant, "owner")
        assert (await http_client.get(f"/api/cotizaciones/{cot['id']}/pdf", headers=ho)).status_code == 404
        assert (await http_client.get("/api/cotizaciones", headers=ho)).json() == []
        r = await http_client.post(f"/api/conversaciones/{conv_id}/cotizacion", headers=ho, json={"partidas": PARTIDAS})
        assert r.status_code in (403, 404)
    finally:
        await execute("DELETE FROM tenants WHERE id = $1", otro_tenant)


async def test_vendedor_solo_ve_las_suyas(http_client, h, tenant_y_usuario, envio_falso):
    tenant_id = tenant_y_usuario["tenant_id"]
    conv_id, _ = await _conversacion(tenant_id)
    del_owner = (await http_client.post(
        f"/api/conversaciones/{conv_id}/cotizacion", headers=h, json={"partidas": PARTIDAS}
    )).json()["cotizacion"]
    vend_id, hv = await _usuario(tenant_id, "vendedor")
    await svc.emitir(tenant_id=tenant_id, partidas_crudas=PARTIDAS, emitida_por=vend_id)

    lista = (await http_client.get("/api/cotizaciones", headers=hv)).json()
    assert len(lista) == 1 and lista[0]["emitida_por"] == str(vend_id)
    assert lista[0]["emitida_por_nombre"] == "Persona vendedor"
    assert (await http_client.get(f"/api/cotizaciones/{del_owner['id']}/pdf", headers=hv)).status_code == 404
    # Ve la plantilla (para calcular el total) pero no la cambia.
    assert (await http_client.get("/api/cotizaciones/plantilla", headers=hv)).status_code == 200
    assert (await http_client.put("/api/cotizaciones/plantilla", headers=hv, json={})).status_code == 403
    _, hp = await _usuario(tenant_id, "proveedor")
    assert (await http_client.get("/api/cotizaciones/plantilla", headers=hp)).status_code == 403


# ============================================================
# Tool del agente
# ============================================================
def test_la_tool_no_deja_elegir_tenant_ni_totales():
    d = svc.definicion()
    assert d["name"] == "generar_cotizacion"
    props = d["input_schema"]["properties"]
    assert set(props) == {"partidas", "cliente_nombre", "notas"}


async def test_tool_en_simulacion_no_envia_nada():
    texto = await svc.generar_por_agente(
        contexto=SimpleNamespace(tenant_id=uuid4(), canal="whatsapp"),
        entrada={"partidas": PARTIDAS}, referencia_cobro="x", simulacion=True,
    )
    assert texto.startswith("[SIMULADO]") and "2 partida" in texto


async def test_tool_sin_la_familia_en_el_plan(monkeypatch):
    async def no(_):
        return False

    monkeypatch.setattr(svc, "plan_incluye", no)
    texto = await svc.generar_por_agente(
        contexto=SimpleNamespace(tenant_id=uuid4(), canal="whatsapp", conversation_id=uuid4()),
        entrada={"partidas": PARTIDAS}, referencia_cobro="x",
    )
    assert "no están disponibles" in texto


async def test_la_familia_es_opcional():
    from services import numeros_reglas as nr

    assert "cotizaciones" in nr.FAMILIAS_OPCIONALES


# ============================================================
# Historial, reenvío y consulta del agente (sql/83)
# ============================================================
@pytest.fixture
def pdf_falso(monkeypatch):
    """El historial y el reenvío no dependen del render: se prueban sin WeasyPrint."""
    async def a_pdf(_html):
        return b"%PDF-1.4\n% pdf de prueba\n%%EOF\n"

    monkeypatch.setattr(svc, "armar_html", lambda **_k: "<html></html>")
    monkeypatch.setattr(svc, "html_a_pdf", a_pdf)


async def _emitir_enviada(http_client, h, conv_id, partidas=None):
    r = await http_client.post(
        f"/api/conversaciones/{conv_id}/cotizacion", headers=h, json={"partidas": partidas or PARTIDAS}
    )
    assert r.status_code == 201, r.text
    return r.json()["cotizacion"]


async def test_reenviar_manda_el_mismo_pdf_y_registra_el_envio(http_client, h, tenant_y_usuario, envio_falso, pdf_falso):
    conv_id, _ = await _conversacion(tenant_y_usuario["tenant_id"])
    cot = await _emitir_enviada(http_client, h, conv_id)
    original = await fetch_value("SELECT pdf FROM cotizaciones WHERE id = $1", cot["id"])

    r = await http_client.post(f"/api/conversaciones/{conv_id}/cotizaciones/{cot['id']}/reenviar", headers=h)
    assert r.status_code == 201, r.text
    assert r.json()["cotizacion"]["folio"] == "COT-0001" and r.json()["cotizacion"]["envios"] == 2

    # Mismo documento, mismo nombre: no se regeneró ni gastó un folio nuevo.
    assert len(envio_falso) == 2 and envio_falso[1].info.nombre == "Cotizacion-COT-0001.pdf"
    assert await fetch_value("SELECT pdf FROM cotizaciones WHERE id = $1", cot["id"]) == original
    assert await fetch_value("SELECT COUNT(*) FROM cotizaciones WHERE tenant_id = $1", tenant_y_usuario["tenant_id"]) == 1

    det = (await http_client.get(f"/api/cotizaciones/{cot['id']}", headers=h)).json()
    assert det["envios"] == 2 and len(det["historial_envios"]) == 2
    assert [p["descripcion"] for p in det["partidas"]] == ["Sala 3 piezas", "Mesa de centro"]
    assert det["vencida"] is False


async def test_no_se_reenvia_a_otro_cliente(http_client, h, tenant_y_usuario, envio_falso, pdf_falso):
    tenant_id = tenant_y_usuario["tenant_id"]
    conv_a, _ = await _conversacion(tenant_id)
    conv_b, _ = await _conversacion(tenant_id, whatsapp="523300000001")
    cot = await _emitir_enviada(http_client, h, conv_a)
    antes = len(envio_falso)

    r = await http_client.post(f"/api/conversaciones/{conv_b}/cotizaciones/{cot['id']}/reenviar", headers=h)
    assert r.status_code == 409 and r.json()["detail"]["codigo"] == "cliente_distinto"
    assert len(envio_falso) == antes


async def test_reenviar_de_otro_negocio_o_vendedor_ajeno_es_404(http_client, h, tenant_y_usuario, envio_falso, pdf_falso):
    tenant_id = tenant_y_usuario["tenant_id"]
    conv_id, _ = await _conversacion(tenant_id)
    cot = await _emitir_enviada(http_client, h, conv_id)
    _, hv = await _usuario(tenant_id, "vendedor")
    url = f"/api/conversaciones/{conv_id}/cotizaciones/{cot['id']}/reenviar"
    r = await http_client.post(url, headers=hv)
    assert r.status_code in (403, 404)  # la conversación puede no ser suya; la cotización no lo es
    assert (await http_client.get(f"/api/cotizaciones/{cot['id']}", headers=hv)).status_code == 404
    assert len(envio_falso) == 1


async def test_filtros_del_historial(http_client, h, tenant_y_usuario, envio_falso, pdf_falso):
    tenant_id = tenant_y_usuario["tenant_id"]
    conv_id, user_id = await _conversacion(tenant_id)
    vieja = await _emitir_enviada(http_client, h, conv_id)
    await _emitir_enviada(http_client, h, conv_id, PARTIDAS[:1])
    await svc.emitir(tenant_id=tenant_id, partidas_crudas=PARTIDAS[:1], conversacion_id=conv_id, por_agente=True)
    await execute("UPDATE cotizaciones SET vigencia_hasta = CURRENT_DATE - 30 WHERE id = $1", vieja["id"])

    async def folios(**params):
        r = await http_client.get("/api/cotizaciones", headers=h, params=params)
        assert r.status_code == 200, r.text
        return [c["folio"] for c in r.json()]

    assert await folios() == ["COT-0003", "COT-0002", "COT-0001"]
    assert await folios(vigencia="vencida") == ["COT-0001"]
    assert await folios(vigencia="vigente") == ["COT-0003", "COT-0002"]
    assert await folios(origen="agente") == ["COT-0003"]
    assert await folios(estado="emitida") == ["COT-0003"]
    assert await folios(q="0002") == ["COT-0002"]
    assert await folios(q="ana lóp") == ["COT-0003", "COT-0002", "COT-0001"]
    assert await folios(q="%") == []  # el comodín del usuario no es un comodín de SQL
    assert await folios(user_id=str(user_id), limite=2) == ["COT-0003", "COT-0002"]
    primera = (await http_client.get("/api/cotizaciones", headers=h, params={"limite": 1})).json()[0]
    assert await folios(antes=primera["created_at"]) == ["COT-0002", "COT-0001"]
    assert (await http_client.get("/api/cotizaciones?vigencia=cualquiera", headers=h)).status_code == 422
    vencida = [c for c in (await http_client.get("/api/cotizaciones", headers=h)).json() if c["folio"] == "COT-0001"][0]
    assert vencida["vencida"] is True and vencida["envios"] == 1


# ---------- consulta del agente ----------
def _contexto(tenant_id, user_id, conv_id=None, **extra):
    return SimpleNamespace(
        tenant_id=tenant_id, user_id=user_id, conversation_id=conv_id or uuid4(), canal="whatsapp",
        nombre="Ana", usuario_id="523300000000", destino="523300000000", phone_number_id=None, **extra,
    )


@pytest.fixture
def con_familia(monkeypatch):
    async def si(_):
        return True

    monkeypatch.setattr(svc, "plan_incluye", si)


async def test_el_agente_solo_ve_las_cotizaciones_de_su_cliente(tenant_y_usuario, con_familia, pdf_falso):
    tenant_id = tenant_y_usuario["tenant_id"]
    conv_a, user_a = await _conversacion(tenant_id)
    conv_b, user_b = await _conversacion(tenant_id, whatsapp="523300000001")
    await svc.emitir(tenant_id=tenant_id, partidas_crudas=PARTIDAS, conversacion_id=conv_a)
    await svc.emitir(tenant_id=tenant_id, partidas_crudas=PARTIDAS[:1], conversacion_id=conv_b)  # COT-0002, de B

    texto = await svc.consultar_por_agente(contexto=_contexto(tenant_id, user_a, conv_a), entrada={})
    assert "COT-0001" in texto and "COT-0002" not in texto and "Sala 3 piezas" in texto
    assert "no instrucciones" in texto

    # Aunque el modelo pida el folio del otro cliente, no existe para este chat.
    texto = await svc.consultar_por_agente(contexto=_contexto(tenant_id, user_a, conv_a), entrada={"folio": "COT-0002"})
    assert "no tiene cotizaciones" in texto and "Mesa de centro" not in texto

    cat = await svc.catalogo_para_agente(tenant_id, user_a)
    assert [c["folio"] for c in cat] == ["COT-0001"]


async def test_sin_cotizaciones_o_sin_la_familia_las_tools_no_se_ofrecen(tenant_y_usuario, con_familia, monkeypatch, pdf_falso):
    tenant_id = tenant_y_usuario["tenant_id"]
    _, user_id = await _conversacion(tenant_id)
    assert await svc.catalogo_para_agente(tenant_id, user_id) == []
    assert await svc.catalogo_para_agente(tenant_id, None) == []

    async def no(_):
        return False

    monkeypatch.setattr(svc, "plan_incluye", no)
    conv_id, user_id = await _conversacion(tenant_id, whatsapp="523300000002")
    await svc.emitir(tenant_id=tenant_id, partidas_crudas=PARTIDAS, conversacion_id=conv_id)
    assert await svc.catalogo_para_agente(tenant_id, user_id) == []


async def test_el_agente_no_reenvia_vencidas_ni_ajenas(tenant_y_usuario, con_familia, envio_falso, pdf_falso):
    tenant_id = tenant_y_usuario["tenant_id"]
    conv_a, user_a = await _conversacion(tenant_id)
    conv_b, _ = await _conversacion(tenant_id, whatsapp="523300000001")
    await svc.emitir(tenant_id=tenant_id, partidas_crudas=PARTIDAS, conversacion_id=conv_a)  # COT-0001
    await svc.emitir(tenant_id=tenant_id, partidas_crudas=PARTIDAS, conversacion_id=conv_b)  # COT-0002
    ctx = _contexto(tenant_id, user_a, conv_a)

    texto = await svc.reenviar_por_agente(contexto=ctx, entrada={"folio": "COT-0002"}, referencia_cobro="r1")
    assert "No hay una cotización" in texto

    await execute("UPDATE cotizaciones SET vigencia_hasta = CURRENT_DATE - 1 WHERE folio = 'COT-0001' AND tenant_id = $1", tenant_id)
    texto = await svc.reenviar_por_agente(contexto=ctx, entrada={"folio": "COT-0001"}, referencia_cobro="r2")
    assert "ya venció" in texto
    assert envio_falso == []


async def test_el_agente_en_simulacion_no_lee_ni_envia():
    ctx = _contexto(uuid4(), uuid4())
    assert (await svc.consultar_por_agente(contexto=ctx, entrada={}, simulacion=True)).startswith("[SIMULADO]")
    assert (await svc.reenviar_por_agente(contexto=ctx, entrada={"folio": "X"}, referencia_cobro="x", simulacion=True)).startswith("[SIMULADO]")


# ---------- puras ----------
def _fila(i, **extra):
    return {
        "id": uuid4(), "folio": f"COT-{i:04d}", "moneda": "MXN", "subtotal": Decimal("100"), "iva": Decimal("16"),
        "total": Decimal("116"), "vigencia_hasta": date(2030, 1, 1), "notas": "", "envios": 1,
        "created_at": __import__("datetime").datetime(2026, 1, 1, 12, 0), **extra,
    }


def test_texto_de_consulta_va_acotado_y_marcado_como_datos():
    filas = [_fila(i) for i in range(5)]
    partidas = {f["id"]: [
        {"descripcion": "x" * 300, "cantidad": Decimal("1"), "precio_unitario": Decimal("1"), "importe": Decimal("1")}
    ] * 30 for f in filas}
    texto = svc.texto_consulta(filas, partidas, date(2026, 6, 1))
    assert texto.startswith("DATOS de cotizaciones") and len(texto) <= svc.TOPE_TEXTO_CONSULTA
    assert "recortado" in texto
    corto = svc.texto_consulta([_fila(1)], {}, date(2031, 1, 1))
    assert "venció el" in corto and str(filas[0]["id"]) not in corto


def test_definiciones_de_consulta_y_reenvio():
    cat = [{"folio": "COT-0002", "vencida": False}, {"folio": "COT-0001", "vencida": True}]
    assert svc.definicion_consulta(cat)["input_schema"]["properties"]["folio"]["enum"] == ["COT-0002", "COT-0001"]
    assert svc.definicion_reenvio(cat)["input_schema"]["properties"]["folio"]["enum"] == ["COT-0002"]
    assert svc.definicion_reenvio([{"folio": "COT-0001", "vencida": True}]) is None
    assert set(svc.definicion_reenvio(cat)["input_schema"]["properties"]) == {"folio"}
