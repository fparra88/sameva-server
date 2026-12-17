"""
Spec 002 (canal TikTok), T2: núcleo puro (`services/tiktok_reglas.py`).
Sin base de datos ni red; `ahora` siempre fijo.
"""

import base64
import hashlib
import hmac
import ipaddress
import itertools
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from services import tiktok_reglas as r

AHORA = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
SECRETO = "secreto-de-prueba-no-real"


# ------------------------------------------------------------------ firma
def _hex(cuerpo: bytes, secreto: str = SECRETO) -> str:
    return hmac.new(secreto.encode(), cuerpo, hashlib.sha256).hexdigest()


CUERPO = b'{ "event" :"tiktok.comment.created",  "b":1 }'


@pytest.mark.parametrize(
    "cabecera",
    [_hex(CUERPO), _hex(CUERPO).upper(), "sha256=" + _hex(CUERPO), "sha256=" + _hex(CUERPO).upper()],
)
def test_firma_valida_acepta_hex_con_y_sin_prefijo(cabecera):
    assert r.firma_valida(CUERPO, cabecera, SECRETO) is True


def test_firma_rechaza_base64():
    b64 = base64.b64encode(hmac.new(SECRETO.encode(), CUERPO, hashlib.sha256).digest()).decode()
    assert r.firma_valida(CUERPO, b64, SECRETO) is False
    assert r.firma_valida(CUERPO, "sha256=" + b64, SECRETO) is False


@pytest.mark.parametrize("cabecera", [None, "", "   ", "sha256=", "zz" * 32])
def test_firma_rechaza_vacia_o_basura(cabecera):
    assert r.firma_valida(CUERPO, cabecera, SECRETO) is False


def test_firma_rechaza_cuerpo_alterado_y_secreto_distinto_o_vacio():
    cab = _hex(CUERPO)
    assert r.firma_valida(CUERPO + b" ", cab, SECRETO) is False
    assert r.firma_valida(CUERPO, cab, "otro") is False
    assert r.firma_valida(CUERPO, cab, "") is False


def test_firma_se_valida_sobre_el_cuerpo_crudo_no_el_reserializado():
    reserializado = json.dumps(json.loads(CUERPO)).encode()
    assert reserializado != CUERPO
    assert r.firma_valida(reserializado, _hex(CUERPO), SECRETO) is False


def test_firma_usa_comparacion_en_tiempo_constante():
    fuente = Path(r.__file__).read_text(encoding="utf-8")
    assert "compare_digest" in fuente


# --------------------------------------------------------------- ip_cliente
PROXIES = (ipaddress.ip_network("10.0.0.0/8"), ipaddress.ip_network("192.168.1.5/32"))


def test_ip_cliente_confia_en_xff_solo_desde_proxy():
    assert r.ip_cliente("10.1.2.3", "203.0.113.7, 10.1.2.3", PROXIES) == "203.0.113.7"
    assert r.ip_cliente("192.168.1.5", " 198.51.100.9 ", PROXIES) == "198.51.100.9"


def test_ip_cliente_fuera_de_la_lista_usa_la_ip_del_socket():
    assert r.ip_cliente("203.0.113.50", "1.2.3.4", PROXIES) == "203.0.113.50"


def test_ip_cliente_lista_vacia_ignora_xff():
    assert r.ip_cliente("10.1.2.3", "1.2.3.4", ()) == "10.1.2.3"


def test_ip_cliente_sin_xff_o_con_xff_basura():
    assert r.ip_cliente("10.1.2.3", None, PROXIES) == "10.1.2.3"
    assert r.ip_cliente("10.1.2.3", "", PROXIES) == "10.1.2.3"
    assert r.ip_cliente("10.1.2.3", "no-es-ip", PROXIES) == "10.1.2.3"


def test_ip_cliente_sin_socket():
    assert r.ip_cliente(None, "1.2.3.4", PROXIES) == ""


# ----------------------------------------------------------- parsear_evento
def _evento(**cambios) -> dict:
    base = {
        "event": "tiktok.comment.created",
        "account_id": "cuenta-1",
        "timestamp": "2026-12-15T11:59:00Z",
        "data": {
            "video_id": "v1",
            "comment_id": "c1",
            "parent_comment_id": None,
            "text": "hola",
            "create_time": 1797336000,
            "user": {"open_id": "op1", "display_name": "Ana"},
        },
    }
    for clave, valor in cambios.items():
        if clave.startswith("data_"):
            base["data"][clave[5:]] = valor
        else:
            base[clave] = valor
    return base


def test_parsear_evento_valido():
    e = r.parsear_evento(_evento())
    assert isinstance(e, r.EventoComentario)
    assert (e.account_id, e.video_id, e.comment_id) == ("cuenta-1", "v1", "c1")
    assert e.parent_comment_id is None and e.texto == "hola"
    assert e.create_time == 1797336000
    assert (e.open_id, e.display_name) == ("op1", "Ana")


def test_parsear_evento_con_padre():
    e = r.parsear_evento(_evento(data_parent_comment_id="p1"))
    assert isinstance(e, r.EventoComentario) and e.parent_comment_id == "p1"


@pytest.mark.parametrize("obj", [None, [], "texto", 5, [_evento()]])
def test_parsear_evento_que_no_es_objeto(obj):
    res = r.parsear_evento(obj)
    assert isinstance(res, r.Ignorado)


def test_parsear_evento_distinto():
    assert isinstance(r.parsear_evento(_evento(event="tiktok.comment.deleted")), r.Ignorado)
    assert isinstance(r.parsear_evento(_evento(event=None)), r.Ignorado)


@pytest.mark.parametrize(
    "cambio",
    [
        {"account_id": None}, {"account_id": ""}, {"account_id": 12},
        {"data_video_id": None}, {"data_video_id": ""}, {"data_video_id": 7},
        {"data_comment_id": None}, {"data_comment_id": ""}, {"data_comment_id": 7},
        {"data_parent_comment_id": 123}, {"data_parent_comment_id": ""},
        {"data": None}, {"data": "x"},
    ],
)
def test_parsear_evento_ignora_ids_invalidos(cambio):
    assert isinstance(r.parsear_evento(_evento(**cambio)), r.Ignorado)


@pytest.mark.parametrize("campo", ["account_id", "data_video_id", "data_comment_id", "data_parent_comment_id"])
def test_parsear_evento_id_de_65_caracteres_se_ignora_y_64_pasa(campo):
    assert isinstance(r.parsear_evento(_evento(**{campo: "x" * 65})), r.Ignorado)
    assert isinstance(r.parsear_evento(_evento(**{campo: "x" * 64})), r.EventoComentario)


@pytest.mark.parametrize("texto", [None, "", 12])
def test_parsear_evento_texto_ausente_o_vacio_se_conserva_vacio(texto):
    e = r.parsear_evento(_evento(data_text=texto))
    assert isinstance(e, r.EventoComentario) and e.texto == ""


def test_parsear_evento_sin_usuario():
    e = r.parsear_evento(_evento(data_user=None))
    assert isinstance(e, r.EventoComentario)
    assert e.open_id is None and e.display_name is None


# --------------------------------------------------------- texto y fechas
def test_recortar_texto():
    assert r.recortar_texto("abcdef", 3) == "abc"
    assert r.recortar_texto("abc", 3) == "abc"
    assert r.recortar_texto(None, 3) == ""
    assert r.recortar_texto(5, 3) == ""


@pytest.mark.parametrize(
    "valor, esperado",
    [
        ("2026-12-15T10:00:00Z", datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)),
        ("2026-12-15T10:00:00+00:00", datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)),
        ("2026-12-15T05:00:00-05:00", datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)),
        ("2026-12-15T10:00:00", datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)),
        (1797328800, datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)),
        (1797328800.0, datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)),
        ("1797328800", datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)),
        (1797328800000, datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)),
        ("1797328800000", datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)),
    ],
)
def test_parsear_fecha_formatos(valor, esperado):
    assert r.parsear_fecha(valor, AHORA) == esperado


@pytest.mark.parametrize("valor", [None, "", "ayer", "2026-99-99", True, [], {}, -5, 0, 10**30, float("nan")])
def test_parsear_fecha_ilegible_usa_ahora(valor):
    assert r.parsear_fecha(valor, AHORA) == AHORA


def test_es_uuid():
    assert r.es_uuid("123e4567-e89b-12d3-a456-426614174000") is True
    assert r.es_uuid("123E4567-E89B-12D3-A456-426614174000") is True
    for malo in (None, "", "abc", "123e4567e89b12d3a456426614174000", "{123e4567-e89b-12d3-a456-426614174000}", 5):
        assert r.es_uuid(malo) is False


# ------------------------------------------------------------ transiciones
ESTADOS = ("pendiente", "en_curso", "cobrada", "publicada", "omitido", "fallido")
MOTIVOS_OMISION = (
    "modulo_desactivado", "cuenta_inactiva", "cuenta_requiere_atencion", "agente_apagado",
    "rafaga_webhook", "agente_no_disponible", "sin_acceso", "no_es_nivel_superior",
    "comentario_propio", "comentario_oculto", "sin_texto", "demasiado_antiguo", "tope_mensual",
    "tope_video_hora", "tope_negocio_hora", "sin_creditos", "texto_no_valido",
)
PERMITIDAS = [
    ("pendiente", "en_curso", None),
    ("pendiente", "omitido", "agente_apagado"),
    ("pendiente", "fallido", "reintentos_agotados"),
    ("en_curso", "omitido", "sin_creditos"),
    ("en_curso", "fallido", "error_modelo"),
    ("en_curso", "cobrada", None),
    ("en_curso", "pendiente", None),
    ("cobrada", "publicada", None),
    ("cobrada", "fallido", "publicacion_fallida"),
]


def test_hay_17_motivos_de_omision_como_en_el_check_de_la_tabla():
    assert set(r.MOTIVOS_OMISION) == set(MOTIVOS_OMISION) and len(r.MOTIVOS_OMISION) == 17


@pytest.mark.parametrize("origen, destino, motivo", PERMITIDAS)
def test_transicion_permitida(origen, destino, motivo):
    assert r.transicion_permitida(origen, destino, motivo) is True
    assert (origen, destino) in r.TRANSICIONES


def test_hay_exactamente_nueve_transiciones():
    assert len(r.TRANSICIONES) == 9
    assert {(o, d) for o, d, _ in PERMITIDAS} == set(r.TRANSICIONES)


PROHIBIDAS = [
    (o, d) for o, d in itertools.product(ESTADOS, ESTADOS) if (o, d) not in {(a, b) for a, b, _ in PERMITIDAS}
]


def test_son_27_las_combinaciones_prohibidas_e_incluyen_cobrada_a_omitido():
    assert len(PROHIBIDAS) == 27
    assert ("cobrada", "omitido") in PROHIBIDAS


@pytest.mark.parametrize("origen, destino", PROHIBIDAS)
def test_transicion_prohibida(origen, destino):
    for motivo in (None, "agente_apagado", "error_modelo", "publicacion_fallida"):
        assert r.transicion_permitida(origen, destino, motivo) is False


@pytest.mark.parametrize(
    "origen, destino, motivo",
    [
        ("pendiente", "en_curso", "agente_apagado"),
        ("pendiente", "omitido", None),
        ("pendiente", "omitido", "inventado"),
        ("pendiente", "fallido", "error_modelo"),
        ("en_curso", "fallido", "publicacion_fallida"),
        ("en_curso", "fallido", None),
        ("cobrada", "fallido", "error_modelo"),
        ("cobrada", "publicada", "x"),
        ("en_curso", "cobrada", "x"),
        ("en_curso", "pendiente", "x"),
    ],
)
def test_transicion_con_motivo_equivocado_se_rechaza(origen, destino, motivo):
    assert r.transicion_permitida(origen, destino, motivo) is False


@pytest.mark.parametrize("motivo", MOTIVOS_OMISION)
def test_toda_omision_es_valida_desde_pendiente_y_en_curso(motivo):
    assert r.transicion_permitida("pendiente", "omitido", motivo)
    assert r.transicion_permitida("en_curso", "omitido", motivo)


@pytest.mark.parametrize("motivo", ["error_modelo", "reintentos_agotados", "texto_perdido"])
def test_fallos_validos_desde_en_curso(motivo):
    assert r.transicion_permitida("en_curso", "fallido", motivo)


@pytest.mark.parametrize("motivo", ["publicacion_fallida", "cuenta_no_disponible"])
def test_fallos_validos_desde_cobrada(motivo):
    assert r.transicion_permitida("cobrada", "fallido", motivo)


# ------------------------------------------------------- motivo_de_omision
def _ctx(**cambios) -> r.ContextoDecision:
    base = dict(
        familia_activa=True, cuenta_activa=True, atencion_motivo=None, agente_activo=True,
        en_rafaga=False, agente_disponible=True, con_acceso=True, parent_comment_id=None,
        autor_open_id="op-ajeno", cuenta_account_id="cuenta-1", open_id_igual_account_id=False,
        oculto=False, texto="hola", creado_tiktok=AHORA - timedelta(hours=1),
    )
    base.update(cambios)
    return r.ContextoDecision(**base)


def test_sin_causa_no_se_omite():
    assert r.motivo_de_omision(_ctx(), AHORA, 24) is None


@pytest.mark.parametrize(
    "cambio, motivo",
    [
        ({"familia_activa": False}, "modulo_desactivado"),
        ({"cuenta_activa": False}, "cuenta_inactiva"),
        ({"atencion_motivo": "autorizacion_revocada"}, "cuenta_requiere_atencion"),
        ({"agente_activo": False}, "agente_apagado"),
        ({"en_rafaga": True}, "rafaga_webhook"),
        ({"agente_disponible": False}, "agente_no_disponible"),
        ({"con_acceso": False}, "sin_acceso"),
        ({"parent_comment_id": "p1"}, "no_es_nivel_superior"),
        (
            {"open_id_igual_account_id": True, "autor_open_id": "cuenta-1"},
            "comentario_propio",
        ),
        ({"oculto": True}, "comentario_oculto"),
        ({"texto": ""}, "sin_texto"),
        ({"texto": "   \n"}, "sin_texto"),
        ({"creado_tiktok": AHORA - timedelta(hours=24, seconds=1)}, "demasiado_antiguo"),
    ],
)
def test_motivo_de_omision_uno_por_uno(cambio, motivo):
    assert r.motivo_de_omision(_ctx(**cambio), AHORA, 24) == motivo


def test_los_12_motivos_puros_estan_cubiertos():
    assert len(r.MOTIVOS_PUROS) == 12
    assert r.MOTIVOS_PUROS == MOTIVOS_OMISION[:12]


def test_la_antiguedad_exacta_no_omite():
    assert r.motivo_de_omision(_ctx(creado_tiktok=AHORA - timedelta(hours=24)), AHORA, 24) is None


def test_comentario_propio_no_se_evalua_si_n7_no_esta_confirmada():
    ctx = _ctx(open_id_igual_account_id=False, autor_open_id="cuenta-1")
    assert r.motivo_de_omision(ctx, AHORA, 24) is None


def test_comentario_propio_sin_open_id_no_omite():
    ctx = _ctx(open_id_igual_account_id=True, autor_open_id=None)
    assert r.motivo_de_omision(ctx, AHORA, 24) is None


def test_requiere_atencion_con_otros_motivos_no_omite():
    for motivo in ("fallas_sostenidas", "webhook_no_registrado"):
        assert r.motivo_de_omision(_ctx(atencion_motivo=motivo), AHORA, 24) is None


def test_con_agente_apagado_la_rafaga_no_aplica():
    assert r.motivo_de_omision(_ctx(agente_activo=False, en_rafaga=True), AHORA, 24) == "agente_apagado"


def test_precedencia_con_varias_causas():
    todo = dict(
        familia_activa=False, cuenta_activa=False, atencion_motivo="autorizacion_revocada",
        agente_activo=False, en_rafaga=True, agente_disponible=False, con_acceso=False,
        parent_comment_id="p", open_id_igual_account_id=True, autor_open_id="cuenta-1",
        oculto=True, texto="", creado_tiktok=AHORA - timedelta(days=3),
    )
    # Se van quitando causas de arriba abajo: siempre sale la primera que queda.
    esperado = list(MOTIVOS_OMISION[:12])
    quitar = [
        {"familia_activa": True}, {"cuenta_activa": True}, {"atencion_motivo": None},
        {"agente_activo": True}, {"en_rafaga": False}, {"agente_disponible": True},
        {"con_acceso": True}, {"parent_comment_id": None}, {"open_id_igual_account_id": False},
        {"oculto": False}, {"texto": "hola"}, {"creado_tiktok": AHORA},
    ]
    for i, motivo in enumerate(esperado):
        assert r.motivo_de_omision(_ctx(**todo), AHORA, 24) == motivo
        todo.update(quitar[i])
    assert r.motivo_de_omision(_ctx(**todo), AHORA, 24) is None


# ----------------------------------------------------------- topes_por_hora
@pytest.mark.parametrize(
    "video, negocio, esperado",
    [
        (0, 0, None), (19, 59, None), (20, 0, "tope_video_hora"), (25, 10, "tope_video_hora"),
        (0, 60, "tope_negocio_hora"), (5, 61, "tope_negocio_hora"),
        (20, 60, "tope_video_hora"),
    ],
)
def test_topes_por_hora(video, negocio, esperado):
    assert r.topes_por_hora(video, negocio, 20, 60) == esperado


# ----------------------------------------------------------- validar_salida
PROMPT = "Somos Tienda. Mira https://tienda.com/oferta y www.tienda.com. Síguenos @tienda #oferta"


def test_salida_valida():
    assert r.validar_salida("¡Gracias por escribir!", PROMPT, 150) is None


def test_salida_vacia():
    assert r.validar_salida("", PROMPT, 150) is not None
    assert r.validar_salida("   \n ", PROMPT, 150) is not None


def test_salida_demasiado_larga_no_se_recorta():
    assert r.validar_salida("a" * 150, PROMPT, 150) is None
    assert r.validar_salida("a" * 151, PROMPT, 150) is not None
    # Cuenta caracteres Unicode, no bytes, y tras recortar espacios.
    assert r.validar_salida("ñ" * 150, PROMPT, 150) is None
    assert r.validar_salida("  " + "a" * 150 + "  ", PROMPT, 150) is None


@pytest.mark.parametrize(
    "texto",
    [
        "Mira https://otra.com", "Mira http://otra.com/x", "Mira www.otra.com",
        "Mira https://tienda.com/otra", "Mira http://tienda.com/oferta",
    ],
)
def test_enlace_ajeno_se_rechaza(texto):
    assert r.validar_salida(texto, PROMPT, 150) is not None


@pytest.mark.parametrize(
    "texto",
    ["Mira https://tienda.com/oferta.", "Mira (https://tienda.com/oferta), gracias", "Visita www.tienda.com!"],
)
def test_enlace_presente_en_el_prompt_se_acepta_ignorando_puntuacion_final(texto):
    assert r.validar_salida(texto, PROMPT, 150) is None


@pytest.mark.parametrize("texto", ["Hola @otro", "Hola #promo", "Hola @tienda2", "#"])
def test_mencion_o_hashtag_ajeno_se_rechaza(texto):
    if texto == "#":
        assert r.validar_salida(texto, PROMPT, 150) is None  # sin carácter de palabra
    else:
        assert r.validar_salida(texto, PROMPT, 150) is not None


def test_mencion_y_hashtag_presentes_en_el_prompt_se_aceptan():
    assert r.validar_salida("Síguenos @tienda y usa #oferta", PROMPT, 150) is None


# ------------------------------------------------------------ clasificar_http
@pytest.mark.parametrize(
    "status, endpoint, codigo, esperado",
    [
        (400, "/videos", None, "solicitud"),
        (400, "/comments/reply", None, "solicitud"),
        (401, "/videos", None, "autorizacion"),
        (401, "/comments", None, "autorizacion"),
        (401, "/comments/replies", None, "autorizacion"),
        (401, "/comments/reply", None, "autorizacion"),
        (401, "/comments/hide", None, "autorizacion"),
        (401, "/auth-url", None, "autorizacion"),
        (403, "/videos", None, "consulta_prohibida"),
        (403, "/comments", None, "recurso"),
        (403, "/comments/replies", None, "recurso"),
        (403, "/comments/reply", None, "recurso"),
        (403, "/comments/hide", None, "recurso"),
        (403, "/auth-url", None, "solicitud"),
        (404, "/comments/reply", None, "solicitud"),
        (429, "/videos", None, "limite"),
        (429, "/comments/reply", None, "limite"),
        (500, "/videos", None, "transitorio"),
        (502, "/comments", None, "transitorio"),
        (503, "/comments/reply", None, "transitorio"),
        (504, "/videos", None, "transitorio"),
        (None, "/videos", None, "transitorio"),  # tiempo agotado / conexión
        (503, "/conversations", "TIKTOK_MESSAGING_PENDING_APPROVAL", "dm_pendiente"),
        (503, "/send", "TIKTOK_MESSAGING_PENDING_APPROVAL", "dm_pendiente"),
        (503, "/conversations", None, "transitorio"),
        (503, "/send", "OTRO_CODIGO", "transitorio"),
        (503, "/videos", "TIKTOK_MESSAGING_PENDING_APPROVAL", "transitorio"),
        (500, "/conversations", "TIKTOK_MESSAGING_PENDING_APPROVAL", "transitorio"),
    ],
)
def test_clasificar_http(status, endpoint, codigo, esperado):
    assert r.clasificar_http(status, endpoint, codigo) == esperado


def test_endpoints_con_selector_son_cinco():
    assert set(r.ENDPOINTS_CON_SELECTOR) == {
        "/videos", "/comments", "/comments/replies", "/comments/reply", "/comments/hide",
    }


# -------------------------------------------------------------- contadores
def test_contador_de_fallas_marca_al_llegar_a_c9_dentro_de_c10():
    n, primero, marcar = 0, None, False
    for i in range(5):
        n, primero, marcar = r.siguiente_contador_fallas(n, primero, AHORA + timedelta(minutes=i), 5, 30)
        assert marcar is (i == 4)
    assert n == 5 and primero == AHORA


def test_contador_de_fallas_con_ventana_vencida_reinicia():
    n, primero, marcar = r.siguiente_contador_fallas(4, AHORA, AHORA + timedelta(minutes=31), 5, 30)
    assert (n, primero, marcar) == (1, AHORA + timedelta(minutes=31), False)


def test_contador_de_fallas_en_el_limite_exacto_de_la_ventana_sigue_contando():
    n, primero, marcar = r.siguiente_contador_fallas(4, AHORA, AHORA + timedelta(minutes=30), 5, 30)
    assert (n, primero, marcar) == (5, AHORA, True)


def test_contador_de_fallas_primer_fallo():
    assert r.siguiente_contador_fallas(0, None, AHORA, 5, 30) == (1, AHORA, False)


def test_contador_de_fallas_reinicio_por_exito():
    assert r.siguiente_contador_fallas(4, AHORA, AHORA, 5, 30, exito=True) == (0, None, False)


def test_contador_con_c9_igual_a_uno_marca_de_inmediato():
    assert r.siguiente_contador_fallas(0, None, AHORA, 1, 30)[2] is True


def test_403_en_videos_marca_en_el_segundo():
    assert r.siguiente_403_videos(0, False, 2) == (1, False)
    assert r.siguiente_403_videos(1, False, 2) == (2, True)


def test_403_en_videos_se_reinicia_solo_por_exito():
    assert r.siguiente_403_videos(1, True, 2) == (0, False)
    # Sin ventana de días: no hay forma de que el contador caduque solo.
    assert r.siguiente_403_videos(1, False, 2)[1] is True


@pytest.mark.parametrize(
    "negocios, c26, modo_una, esperado",
    [(1, 2, False, False), (2, 2, False, True), (5, 2, False, True), (0, 2, False, False), (9, 2, True, False)],
)
def test_es_clave_plataforma(negocios, c26, modo_una, esperado):
    assert r.es_clave_plataforma(negocios, c26, modo_una) is esperado


# ------------------------------------------------------ respondido_por, etc.
def test_respondido_por_toma_la_mas_reciente():
    t = AHORA
    rs = [
        {"origen": "equipo", "creada_en": t},
        {"origen": "agente", "creada_en": t + timedelta(minutes=1)},
    ]
    assert r.respondido_por(rs) == "agente"
    assert r.respondido_por(list(reversed(rs))) == "agente"
    assert r.respondido_por([rs[0]]) == "equipo"
    assert r.respondido_por([]) == "ninguno"


@pytest.mark.parametrize(
    "local, status, esperado",
    [
        (True, "PUBLIC", True), (True, None, True), (False, "PUBLIC", False), (None, "PUBLIC", False),
        (None, None, False), (None, "HIDDEN", True), (False, "HIDDEN", True), (None, "public", False),
    ],
)
def test_oculto(local, status, esperado):
    assert r.oculto(local, status) is esperado


@pytest.mark.parametrize(
    "valor, esperado",
    [
        ("https://a.com/x", "https://a.com/x"),
        ("http://a.com", None), ("javascript:alert(1)", None), ("//a.com", None),
        ("https://", None), ("", None), (None, None), (5, None), ("HTTPS://A.com", "HTTPS://A.com"),
    ],
)
def test_url_https(valor, esperado):
    assert r.url_https(valor) == esperado


# --------------------------------------------------------- accion_de_barrido
CFG = r.ConfigBarrido(c8_horas=24, c14=2, c15_minutos=3, c23_segundos=120)
C15 = timedelta(minutes=3)
C23 = timedelta(seconds=120)


def _fila(**cambios) -> r.FilaDecision:
    base = dict(
        estado="pendiente", actualizada_en=AHORA, reintentos_barrido=0, cobro_existente=False,
        texto_generado=None, intentos_publicacion=0, envio_iniciado_en=None, cobrada_en=None,
        creado_tiktok=AHORA - timedelta(hours=1),
    )
    base.update(cambios)
    return r.FilaDecision(**base)


FILAS_BARRIDO = [
    # (descripción, cambios, acción)
    # Fila 1: en_curso con cobro en el libro (antes que cualquier otra cosa).
    ("en_curso con cobro", dict(estado="en_curso", cobro_existente=True, texto_generado="t",
                                actualizada_en=AHORA), "resolver_cobro_existente"),
    ("en_curso con cobro y vencida", dict(estado="en_curso", cobro_existente=True, reintentos_barrido=2,
                                          texto_generado="t", actualizada_en=AHORA - 5 * C15),
     "resolver_cobro_existente"),
    ("en_curso con cobro y comentario viejo", dict(estado="en_curso", cobro_existente=True, texto_generado="t",
                                                   creado_tiktok=AHORA - timedelta(days=9)),
     "resolver_cobro_existente"),
    # Fila 2: agotar.
    ("pendiente vencida agotada", dict(estado="pendiente", actualizada_en=AHORA - C15 - timedelta(seconds=1),
                                       reintentos_barrido=2), "agotar"),
    ("en_curso vencida agotada", dict(estado="en_curso", actualizada_en=AHORA - 2 * C15, reintentos_barrido=2),
     "agotar"),
    ("pendiente vencida con mas retomas", dict(estado="pendiente", actualizada_en=AHORA - 2 * C15,
                                               reintentos_barrido=3), "agotar"),
    # Fila 3: retomar.
    ("pendiente vencida", dict(estado="pendiente", actualizada_en=AHORA - C15 - timedelta(seconds=1)), "retomar"),
    ("pendiente vencida con 1 retoma", dict(estado="pendiente", actualizada_en=AHORA - 2 * C15,
                                            reintentos_barrido=1), "retomar"),
    ("en_curso vencida", dict(estado="en_curso", actualizada_en=AHORA - 2 * C15), "retomar"),
    # Limite exacto de C15: todavía no.
    ("pendiente en el limite exacto", dict(estado="pendiente", actualizada_en=AHORA - C15), "nada"),
    ("en_curso en el limite exacto", dict(estado="en_curso", actualizada_en=AHORA - C15), "nada"),
    ("pendiente reciente", dict(estado="pendiente", actualizada_en=AHORA - timedelta(seconds=10)), "nada"),
    # Fila 4: primer envío.
    ("cobrada sin envio vencida", dict(estado="cobrada", cobrada_en=AHORA - C23 - timedelta(seconds=1),
                                       texto_generado="t"), "publicar_primero"),
    ("cobrada sin envio en el limite exacto", dict(estado="cobrada", cobrada_en=AHORA - C23,
                                                   texto_generado="t"), "nada"),
    ("cobrada sin envio reciente", dict(estado="cobrada", cobrada_en=AHORA - timedelta(seconds=5),
                                        texto_generado="t"), "nada"),
    # Fila 5: reintento.
    ("cobrada 1 intento caido", dict(estado="cobrada", intentos_publicacion=1,
                                     envio_iniciado_en=AHORA - C23 - timedelta(seconds=1),
                                     cobrada_en=AHORA - timedelta(minutes=10), texto_generado="t"),
     "reintentar_publicacion"),
    ("cobrada 1 intento en el limite exacto", dict(estado="cobrada", intentos_publicacion=1,
                                                   envio_iniciado_en=AHORA - C23,
                                                   cobrada_en=AHORA - timedelta(minutes=10), texto_generado="t"),
     "nada"),
    # Fila 6: agotados.
    ("cobrada 2 intentos caido", dict(estado="cobrada", intentos_publicacion=2,
                                      envio_iniciado_en=AHORA - C23 - timedelta(seconds=1),
                                      cobrada_en=AHORA - timedelta(minutes=10), texto_generado="t"),
     "fallar_publicacion"),
    ("cobrada 2 intentos antes del plazo", dict(estado="cobrada", intentos_publicacion=2,
                                                envio_iniciado_en=AHORA - C23,
                                                cobrada_en=AHORA - timedelta(minutes=10), texto_generado="t"),
     "nada"),
    # Fila 7: envío en vuelo.
    ("cobrada con envio en vuelo", dict(estado="cobrada", intentos_publicacion=1,
                                        envio_iniciado_en=AHORA - timedelta(seconds=30),
                                        cobrada_en=AHORA - timedelta(minutes=10), texto_generado="t"), "nada"),
    ("cobrada con primer envio en vuelo", dict(estado="cobrada", intentos_publicacion=1,
                                               envio_iniciado_en=AHORA - timedelta(seconds=1),
                                               cobrada_en=AHORA - timedelta(minutes=10), texto_generado="t"),
     "nada"),
    # CA20: antigüedad solo antes de enviar.
    ("cobrada comentario viejo, primer envio", dict(estado="cobrada", cobrada_en=AHORA - timedelta(minutes=5),
                                                    texto_generado="t",
                                                    creado_tiktok=AHORA - timedelta(hours=24, seconds=1)),
     "fallar_por_antiguedad"),
    ("cobrada comentario viejo, reintento", dict(estado="cobrada", intentos_publicacion=1,
                                                 envio_iniciado_en=AHORA - 2 * C23,
                                                 cobrada_en=AHORA - timedelta(minutes=30), texto_generado="t",
                                                 creado_tiktok=AHORA - timedelta(hours=30)),
     "fallar fuera"),
    ("cobrada comentario en el limite de C8", dict(estado="cobrada", cobrada_en=AHORA - timedelta(minutes=5),
                                                   texto_generado="t", creado_tiktok=AHORA - timedelta(hours=24)),
     "publicar_primero"),
    ("cobrada viejo con envio en vuelo no se toca", dict(estado="cobrada", intentos_publicacion=1,
                                                         envio_iniciado_en=AHORA - timedelta(seconds=5),
                                                         cobrada_en=AHORA - timedelta(minutes=30),
                                                         texto_generado="t",
                                                         creado_tiktok=AHORA - timedelta(hours=30)), "nada"),
    ("cobrada viejo con 2 intentos falla por publicacion", dict(estado="cobrada", intentos_publicacion=2,
                                                                envio_iniciado_en=AHORA - 2 * C23,
                                                                cobrada_en=AHORA - timedelta(minutes=30),
                                                                texto_generado="t",
                                                                creado_tiktok=AHORA - timedelta(hours=30)),
     "fallar_publicacion"),
    # Estados finales.
    ("publicada", dict(estado="publicada"), "nada"),
    ("omitido", dict(estado="omitido", actualizada_en=AHORA - timedelta(days=1)), "nada"),
    ("fallido", dict(estado="fallido", actualizada_en=AHORA - timedelta(days=1)), "nada"),
]
# El caso «reintento con comentario viejo» también cae en fallar_por_antiguedad:
FILAS_BARRIDO = [
    (d, c, "fallar_por_antiguedad" if a == "fallar fuera" else a) for d, c, a in FILAS_BARRIDO
]


@pytest.mark.parametrize("descripcion, cambios, accion", FILAS_BARRIDO, ids=[f[0] for f in FILAS_BARRIDO])
def test_accion_de_barrido(descripcion, cambios, accion):
    assert r.accion_de_barrido(_fila(**cambios), AHORA, CFG) == accion


# ------------------------------------------------------------- test de fuente
def test_el_nucleo_puro_no_importa_session_config_ni_lee_el_reloj():
    fuente = Path(r.__file__).read_text(encoding="utf-8")
    prohibidos = [
        r"^\s*(from|import)\s+session\b",
        r"^\s*(from|import)\s+config\b",
        r"\bsettings\b",
        r"datetime\.now",
        r"\.utcnow\(",
        r"time\.time\(",
        r"\bfrom\s+services\b",
        r"\bimport\s+httpx\b",
        r"\bNOW\(\)",
    ]
    for patron in prohibidos:
        assert not re.search(patron, fuente, flags=re.M), patron
