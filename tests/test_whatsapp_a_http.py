"""Traducción de errores de Meta/NeuroAPI a mensajes del portal (whatsapp.a_http)."""

from services import whatsapp

CUERPO_NEUROAPI_131000 = (
    '{"success":false,"error":"Error al enviar mensaje a través de Meta",'
    '"code":"NEUROAPI_SEND_ERROR","meta_code":131000,'
    '"details":{"error":{"message":"(#131000) Something went wrong","code":131000}}}'
)


def _err(cuerpo, status_code=500):
    return whatsapp.ProveedorWhatsAppError("NeuroAPI respondió 500", status_code=status_code, cuerpo=cuerpo)


def test_131000_da_mensaje_amigable():
    h = whatsapp.a_http(_err(CUERPO_NEUROAPI_131000))
    assert h.status_code == 502
    assert "temporal" in h.detail
    assert "NeuroAPI" not in h.detail


def test_codigo_en_graph_api_directa():
    h = whatsapp.a_http(_err('{"error":{"code":131047,"message":"x"}}', 400))
    assert "24 h" in h.detail


def test_codigo_desconocido_incluye_el_codigo():
    h = whatsapp.a_http(_err('{"meta_code":139999}'))
    assert "139999" in h.detail


def test_sin_codigo_conserva_el_mensaje():
    assert whatsapp.a_http(_err("no es json")).detail == "NeuroAPI respondió 500"
    assert whatsapp.a_http(_err(None)).detail == "NeuroAPI respondió 500"


def test_429_se_mantiene():
    assert whatsapp.a_http(_err('{"meta_code":130429}', 429)).status_code == 429
