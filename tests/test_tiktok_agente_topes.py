"""
Topes del agente de comentarios de TikTok (spec 002, T7): tope mensual de la spec 001
sin aviso público (RF-21 CA1-CA4) y topes por video y por negocio y hora con reserva
atómica (RF-21 CA5-CA11).

BD real, sin red; `ahora` inyectado.
"""

import asyncio
import inspect
import logging
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

import realtime
from config import settings
from services import correo_espejo, limite_ia, tiktok_agente, tiktok_comentarios, uso_ia
from services.gerencia import registrar_uso_tokens
from session import execute, fetch_all, fetch_value
from tests.ayuda_tiktok_agente import (
    AHORA, ModeloFalso, cobros, consumos, estado_de, instalar_modelo, sembrar,
)

pytestmark = pytest.mark.usefixtures("tiktok_habilitado")


@pytest.fixture(autouse=True)
def _sin_red(monkeypatch):
    emitidos: list = []

    async def emit(evento, datos, room=None, **kw):
        emitidos.append((evento, datos))

    async def espejar_nulo(*args, **kwargs):
        return 0

    monkeypatch.setattr(realtime.sio, "emit", emit)
    monkeypatch.setattr(correo_espejo, "espejar", espejar_nulo)
    return emitidos


@pytest.fixture
async def negocio_tiktok(negocio_tiktok):
    """`plan_limit_events.tenant_id` no tiene ON DELETE CASCADE: se limpia antes de borrar el negocio."""
    yield negocio_tiktok
    await execute("DELETE FROM plan_limit_events WHERE tenant_id = $1", negocio_tiktok["tenant_id"])


@pytest.fixture
def modelo(monkeypatch):
    return instalar_modelo(monkeypatch, ModeloFalso())


@pytest.fixture
def cliente(cliente_tiktok):
    return cliente_tiktok


# ============================================================ tope mensual (spec 001)
async def _poner_tope(negocio, limite, usadas):
    await execute("UPDATE planes SET max_leads_mensuales = $2 WHERE nombre = $1", negocio["plan"], limite)
    await execute(
        "UPDATE tenant_subscriptions SET fecha_renovacion = NOW() + interval '10 days' WHERE plan = $1",
        negocio["plan"],
    )
    if usadas:
        await registrar_uso_tokens(
            negocio["tenant_id"], conversation_id=None, origen="agente", modelo="m",
            tokens_entrada=1, tokens_salida=1, costo_usd=Decimal("0"),
            idempotency_key=f"previo:{uuid4()}", llamadas=usadas,
        )


async def _alertas_limite(tenant_id):
    return await fetch_all(
        "SELECT titulo, mensaje, datos, portal_user_id FROM alertas WHERE tenant_id = $1 AND tipo = 'limite_llamadas_ia'",
        tenant_id,
    )


async def test_tope_mensual_agotado_omite_sin_publicar_ni_avisar_al_autor(negocio_tiktok, modelo, cliente):
    await _poner_tope(negocio_tiktok, 5, 5)
    s = await sembrar(negocio_tiktok)
    await tiktok_agente.procesar(s["decision_id"], AHORA)
    assert await estado_de(s["decision_id"]) == ("omitido", "tope_mensual")
    assert modelo.llamadas == [] and cliente.llamadas_de("responder") == []
    assert await cobros(s["tenant_id"], s["comment_id"]) == 0
    # sin conversación ni mensajes: no hay aviso al autor
    for tabla in ("conversations", "messages"):
        assert await fetch_value(f"SELECT count(*) FROM {tabla} WHERE tenant_id = $1", s["tenant_id"]) == 0


async def test_tope_mensual_registra_el_bloqueo_y_alerta_una_vez_con_texto_de_tiktok(negocio_tiktok, modelo, cliente):
    await _poner_tope(negocio_tiktok, 5, 5)
    primera = await sembrar(negocio_tiktok)
    segunda = await sembrar(negocio_tiktok, cuenta=primera["cuenta"])
    await tiktok_agente.procesar(primera["decision_id"], AHORA)
    await tiktok_agente.procesar(segunda["decision_id"], AHORA)
    eventos = await fetch_all(
        "SELECT canal, usuario_id, mensaje_id, motivo FROM plan_limit_events WHERE tenant_id = $1 ORDER BY id",
        primera["tenant_id"],
    )
    assert [(e["canal"], e["usuario_id"], e["motivo"]) for e in eventos] == [("tiktok", None, "limite_llamadas_ia")] * 2
    assert [e["mensaje_id"] for e in eventos] == [primera["comment_id"], segunda["comment_id"]]
    alertas = await _alertas_limite(primera["tenant_id"])
    assert len(alertas) == 1  # una sola por ciclo
    assert alertas[0]["datos"]["canal"] == "tiktok"
    assert set(alertas[0]["datos"]) == {"ciclo_fin", "usadas", "limite", "canal"}
    assert "comentarios de TikTok" in alertas[0]["mensaje"]
    assert alertas[0]["mensaje"] == limite_ia.MENSAJE_TIKTOK
    assert "Tu plan alcanzó el tope de llamadas de IA de este ciclo" in alertas[0]["mensaje"]


async def test_la_alerta_es_compartida_con_los_otros_canales(negocio_tiktok, modelo, cliente):
    await _poner_tope(negocio_tiktok, 5, 5)
    uso = await uso_ia.uso_ciclo(negocio_tiktok["tenant_id"])
    assert await limite_ia.avisar_owner_una_vez(negocio_tiktok["tenant_id"], uso) is True  # de otro canal
    s = await sembrar(negocio_tiktok)
    await tiktok_agente.procesar(s["decision_id"], AHORA)
    assert await estado_de(s["decision_id"]) == ("omitido", "tope_mensual")
    assert len(await _alertas_limite(s["tenant_id"])) == 1  # no se repite


async def test_avisar_sin_canal_conserva_el_texto_de_siempre(negocio_tiktok):
    await _poner_tope(negocio_tiktok, 5, 5)
    uso = await uso_ia.uso_ciclo(negocio_tiktok["tenant_id"])
    await limite_ia.avisar_owner_una_vez(negocio_tiktok["tenant_id"], uso)
    alerta = (await _alertas_limite(negocio_tiktok["tenant_id"]))[0]
    assert alerta["mensaje"] == limite_ia._MENSAJE and "canal" not in alerta["datos"]


@pytest.mark.parametrize("limite", [None, 0])
async def test_sin_tope_el_agente_corre(negocio_tiktok, modelo, cliente, limite):
    await _poner_tope(negocio_tiktok, limite, 50)
    s = await sembrar(negocio_tiktok)
    await tiktok_agente.procesar(s["decision_id"], AHORA)
    assert await estado_de(s["decision_id"]) == ("publicada", None)


async def test_plan_de_prueba_no_tiene_tope(negocio_tiktok, modelo, cliente):
    await _poner_tope(negocio_tiktok, 5, 5)
    await execute(
        "INSERT INTO tenant_estado_plataforma (tenant_id, estado) VALUES ($1, 'prueba') "
        "ON CONFLICT (tenant_id) DO UPDATE SET estado = 'prueba'",
        negocio_tiktok["tenant_id"],
    )
    s = await sembrar(negocio_tiktok)
    await tiktok_agente.procesar(s["decision_id"], AHORA)
    assert await estado_de(s["decision_id"]) == ("publicada", None)


async def test_el_consumo_de_tiktok_cuenta_para_el_tope_mensual(negocio_tiktok, modelo, cliente):
    await _poner_tope(negocio_tiktok, 1, 0)
    primero = await sembrar(negocio_tiktok)
    await tiktok_agente.procesar(primero["decision_id"], AHORA)
    assert await estado_de(primero["decision_id"]) == ("publicada", None)
    segundo = await sembrar(negocio_tiktok, cuenta=primero["cuenta"])
    await tiktok_agente.procesar(segundo["decision_id"], AHORA)
    assert await estado_de(segundo["decision_id"]) == ("omitido", "tope_mensual")


async def test_si_la_consulta_de_uso_falla_el_agente_corre_y_solo_se_loguea_el_id(
    negocio_tiktok, modelo, cliente, monkeypatch, caplog
):
    async def falla(tenant_id):
        raise RuntimeError("COMENTARIO-SECRETO-en-el-error")

    monkeypatch.setattr(uso_ia, "uso_ciclo", falla)
    s = await sembrar(negocio_tiktok, texto="COMENTARIO-SECRETO")
    with caplog.at_level(logging.DEBUG):
        await tiktok_agente.procesar(s["decision_id"], AHORA)
    assert await estado_de(s["decision_id"]) == ("publicada", None)
    assert str(s["tenant_id"]) in caplog.text


# ============================================================ topes por hora
@pytest.fixture
def topes(monkeypatch):
    def fijar(video, negocio):
        monkeypatch.setattr(settings, "TIKTOK_AGENTE_MAX_POR_VIDEO_HORA", video)
        monkeypatch.setattr(settings, "TIKTOK_AGENTE_MAX_POR_NEGOCIO_HORA", negocio)

    return fijar


async def _previas(negocio, cuenta, n, *, video="video-1", reclamada=None, estado="cobrada", **extra):
    """n decisiones ya cobradas (cuentan para los topes) con `reclamada_en` dado."""
    reclamada = reclamada or AHORA - timedelta(minutes=10)
    ids = []
    for _ in range(n):
        if estado == "cobrada":
            campos = {"texto_generado": "t", "cobrada_en": reclamada, "tope_reservado": True}
        else:
            campos = {"tope_reservado": True}
        campos.update(extra)
        s = await sembrar(negocio, cuenta=cuenta, video_id=video, estado=estado, reclamada_en=reclamada, saldo=None, **campos)
        ids.append(s)
    return ids


async def _nueva(negocio, cuenta, video="video-1"):
    s = await sembrar(negocio, cuenta=cuenta, video_id=video)
    await tiktok_agente.procesar(s["decision_id"], AHORA)
    return s, await estado_de(s["decision_id"])


async def test_tope_por_video_se_alcanza_con_c6_cobradas(negocio_tiktok, modelo, cliente, topes):
    topes(3, 100)
    cuenta = await negocio_tiktok["crear_cuenta"](agente_activo=True)
    await _previas(negocio_tiktok, cuenta, 3)
    s, resultado = await _nueva(negocio_tiktok, cuenta)
    assert resultado == ("omitido", "tope_video_hora")
    assert modelo.llamadas == [] and cliente.llamadas_de("responder") == []
    assert await consumos(s["tenant_id"]) == 0  # el tope va antes del modelo
    # sin aviso público ni conversación
    assert await fetch_value("SELECT count(*) FROM messages WHERE tenant_id=$1", s["tenant_id"]) == 0


async def test_una_menos_que_el_tope_todavia_pasa(negocio_tiktok, modelo, cliente, topes):
    topes(3, 100)
    cuenta = await negocio_tiktok["crear_cuenta"](agente_activo=True)
    await _previas(negocio_tiktok, cuenta, 2)
    _, resultado = await _nueva(negocio_tiktok, cuenta)
    assert resultado == ("publicada", None)


async def test_tope_por_negocio_con_otros_videos_y_video_gana_si_ambos(negocio_tiktok, modelo, cliente, topes):
    topes(100, 3)
    cuenta = await negocio_tiktok["crear_cuenta"](agente_activo=True)
    await _previas(negocio_tiktok, cuenta, 1, video="a")
    await _previas(negocio_tiktok, cuenta, 1, video="b")
    await _previas(negocio_tiktok, cuenta, 1, video="c")
    _, resultado = await _nueva(negocio_tiktok, cuenta, video="d")
    assert resultado == ("omitido", "tope_negocio_hora")
    topes(1, 3)
    _, resultado = await _nueva(negocio_tiktok, cuenta, video="a")
    assert resultado == ("omitido", "tope_video_hora")  # el del video se evalúa antes


async def test_ventana_deslizante_de_60_minutos_en_los_bordes(negocio_tiktok, modelo, cliente, topes):
    topes(1, 100)
    cuenta = await negocio_tiktok["crear_cuenta"](agente_activo=True)
    # Exactamente 60 min: fuera de la ventana. 59 min 59 s: dentro.
    await _previas(negocio_tiktok, cuenta, 1, video="a", reclamada=AHORA - timedelta(minutes=60))
    _, resultado = await _nueva(negocio_tiktok, cuenta, video="a")
    assert resultado == ("publicada", None)
    await _previas(negocio_tiktok, cuenta, 1, video="b", reclamada=AHORA - timedelta(minutes=59, seconds=59))
    _, resultado = await _nueva(negocio_tiktok, cuenta, video="b")
    assert resultado == ("omitido", "tope_video_hora")


async def test_la_decision_evaluada_no_se_cuenta_a_si_misma(negocio_tiktok, modelo, cliente, topes):
    topes(1, 1)
    cuenta = await negocio_tiktok["crear_cuenta"](agente_activo=True)
    _, resultado = await _nueva(negocio_tiktok, cuenta)
    assert resultado == ("publicada", None)


async def test_omitidas_y_fallidas_previas_al_cobro_no_consumen_tope(negocio_tiktok, modelo, cliente, topes):
    topes(1, 1)
    cuenta = await negocio_tiktok["crear_cuenta"](agente_activo=True)
    for estado, motivo in (("omitido", "sin_creditos"), ("omitido", "texto_no_valido"), ("fallido", "error_modelo"),
                           ("fallido", "texto_perdido"), ("fallido", "reintentos_agotados")):
        await sembrar(
            negocio_tiktok, cuenta=cuenta, estado=estado, motivo=motivo, saldo=None,
            reclamada_en=AHORA - timedelta(minutes=5), tope_reservado=True,
        )
    _, resultado = await _nueva(negocio_tiktok, cuenta)
    assert resultado == ("publicada", None)


@pytest.mark.parametrize(
    ("estado", "motivo"),
    [("publicada", None), ("fallido", "publicacion_fallida"), ("fallido", "cuenta_no_disponible"), ("cobrada", None)],
)
async def test_cuentan_las_que_llegaron_a_cobrada_aunque_terminaran_distinto(negocio_tiktok, modelo, cliente, topes, estado, motivo):
    topes(1, 100)
    cuenta = await negocio_tiktok["crear_cuenta"](agente_activo=True)
    await sembrar(
        negocio_tiktok, cuenta=cuenta, estado=estado, motivo=motivo, saldo=None,
        reclamada_en=AHORA - timedelta(minutes=5), tope_reservado=True,
        texto_generado="t", cobrada_en=AHORA - timedelta(minutes=4),
    )
    _, resultado = await _nueva(negocio_tiktok, cuenta)
    assert resultado == ("omitido", "tope_video_hora")


async def test_las_que_llegaron_por_la_retoma_de_rf20_ca11_cuentan(negocio_tiktok, modelo, cliente, topes):
    topes(1, 100)
    from tests.ayuda_tiktok_agente import cobrar_en_el_libro

    cuenta = await negocio_tiktok["crear_cuenta"](agente_activo=True)
    retomada = await sembrar(
        negocio_tiktok, cuenta=cuenta, estado="en_curso", reclamada_en=AHORA - timedelta(minutes=5), texto_generado="Hola"
    )
    await cobrar_en_el_libro(retomada["tenant_id"], retomada["comment_id"])
    await tiktok_agente.barrer(AHORA)
    assert (await estado_de(retomada["decision_id"]))[0] == "publicada"
    assert await fetch_value("SELECT tope_reservado FROM tiktok_decisiones WHERE id=$1", retomada["decision_id"]) is True
    _, resultado = await _nueva(negocio_tiktok, cuenta)
    assert resultado == ("omitido", "tope_video_hora")


async def test_un_reintento_de_publicacion_no_cuenta_de_nuevo(negocio_tiktok, modelo, cliente, topes):
    topes(2, 100)
    cuenta = await negocio_tiktok["crear_cuenta"](agente_activo=True)
    await _previas(negocio_tiktok, cuenta, 1, intentos_publicacion=2, envio_iniciado_en=AHORA - timedelta(minutes=5))
    _, resultado = await _nueva(negocio_tiktok, cuenta)
    assert resultado == ("publicada", None)  # una fila con 2 intentos cuenta 1, no 2


async def test_los_topes_son_por_negocio(negocio_tiktok, segundo_negocio_tiktok, modelo, cliente, topes):
    topes(1, 1)
    cuenta_a = await negocio_tiktok["crear_cuenta"](agente_activo=True)
    cuenta_b = await segundo_negocio_tiktok["crear_cuenta"](agente_activo=True)
    await _previas(segundo_negocio_tiktok, cuenta_b, 5)
    _, resultado = await _nueva(negocio_tiktok, cuenta_a)
    assert resultado == ("publicada", None)


async def test_concurrencia_nunca_mas_de_c6_por_video(negocio_tiktok, modelo, cliente, topes):
    topes(3, 100)
    cuenta = await negocio_tiktok["crear_cuenta"](agente_activo=True)
    decisiones = [await sembrar(negocio_tiktok, cuenta=cuenta, video_id="v") for _ in range(7)]
    await asyncio.gather(*(tiktok_agente.procesar(d["decision_id"], AHORA) for d in decisiones))
    estados = [await estado_de(d["decision_id"]) for d in decisiones]
    publicadas = [e for e in estados if e[0] == "publicada"]
    assert len(publicadas) <= 3
    assert len(publicadas) == 3  # sin otros fallos, las que caben se publican
    assert estados.count(("omitido", "tope_video_hora")) == 4
    assert len(cliente.llamadas_de("responder")) == 3


async def test_concurrencia_nunca_mas_de_c7_por_negocio(negocio_tiktok, modelo, cliente, topes):
    topes(100, 4)
    cuenta = await negocio_tiktok["crear_cuenta"](agente_activo=True)
    decisiones = [await sembrar(negocio_tiktok, cuenta=cuenta, video_id=f"v{i}") for i in range(7)]
    await asyncio.gather(*(tiktok_agente.procesar(d["decision_id"], AHORA) for d in decisiones))
    estados = [await estado_de(d["decision_id"]) for d in decisiones]
    assert [e for e in estados if e[0] == "publicada"].__len__() == 4
    assert estados.count(("omitido", "tope_negocio_hora")) == 3


async def test_el_manual_no_pasa_por_los_topes():
    fuente = inspect.getsource(tiktok_comentarios)
    for prohibido in ("reservar_topes", "tiktok_agente", "tope_video_hora", "tope_negocio_hora"):
        assert prohibido not in fuente
