"""
Barrido del agente de comentarios de TikTok (spec 002, T7): RF-18 CA9, CA15-CA20,
RF-20 CA11, RF-31 CA4.

BD real, sin red, `ahora` inyectado. C8 = 24 h, C14 = 2, C15 = 3 min, C23 = 120 s.
"""

import asyncio
import logging
from datetime import timedelta

import pytest

from config import settings
from jobs import alertas_background, tiktok_background
from services import tiktok_agente
from services.tiktok_cliente import RespuestaPublicada
from tests.ayuda_tiktok_agente import (
    AHORA, ModeloFalso, cobrar_en_el_libro, cobros, decision, estado_de, instalar_modelo, respuestas, sembrar,
)

pytestmark = pytest.mark.usefixtures("tiktok_habilitado")

C15 = timedelta(minutes=3)
C23 = timedelta(seconds=120)


@pytest.fixture
def modelo(monkeypatch):
    return instalar_modelo(monkeypatch, ModeloFalso())


@pytest.fixture
def cliente(cliente_tiktok):
    return cliente_tiktok


# ============================================================ pendiente y en_curso vencidas (CA9)
async def test_pendiente_vencida_se_retoma_y_suma_un_reintento(negocio_tiktok, modelo, cliente):
    s = await sembrar(negocio_tiktok, actualizada_en=AHORA - C15 - timedelta(seconds=1))
    await tiktok_agente.barrer(AHORA)
    assert await estado_de(s["decision_id"]) == ("publicada", None)
    assert (await decision(s["decision_id"]))["reintentos_barrido"] == 1
    assert await cobros(s["tenant_id"], s["comment_id"]) == 1


async def test_en_curso_vencida_vuelve_a_pendiente_y_se_procesa_de_nuevo(negocio_tiktok, modelo, cliente):
    s = await sembrar(
        negocio_tiktok, estado="en_curso", reclamada_en=AHORA - timedelta(minutes=10),
        actualizada_en=AHORA - timedelta(minutes=10), tope_reservado=True,
    )
    await tiktok_agente.barrer(AHORA)
    fila = await decision(s["decision_id"])
    assert (fila["estado"], fila["reintentos_barrido"]) == ("publicada", 1)
    assert len(modelo.llamadas) == 1  # volvió a pasar por todo el camino


@pytest.mark.parametrize("segundos", [0, 1, 179, 180])
async def test_no_vencidas_no_se_tocan(negocio_tiktok, modelo, cliente, segundos):
    # «Más de» C15: a los 3 min exactos todavía no.
    s = await sembrar(negocio_tiktok, actualizada_en=AHORA - timedelta(seconds=segundos))
    await tiktok_agente.barrer(AHORA)
    fila = await decision(s["decision_id"])
    assert (fila["estado"], fila["reintentos_barrido"]) == ("pendiente", 0)
    assert modelo.llamadas == []


@pytest.mark.parametrize("estado", ["pendiente", "en_curso"])
async def test_a_c14_retomas_pasa_a_fallido(negocio_tiktok, modelo, cliente, estado):
    extras = {"reclamada_en": AHORA - timedelta(minutes=10)} if estado == "en_curso" else {}
    s = await sembrar(
        negocio_tiktok, estado=estado, reintentos_barrido=2, actualizada_en=AHORA - timedelta(minutes=10), **extras
    )
    await tiktok_agente.barrer(AHORA)
    assert await estado_de(s["decision_id"]) == ("fallido", "reintentos_agotados")
    assert modelo.llamadas == [] and await cobros(s["tenant_id"], s["comment_id"]) == 0


async def test_una_pendiente_nunca_reclamada_tambien_se_agota(negocio_tiktok, modelo, cliente):
    s = await sembrar(negocio_tiktok, reintentos_barrido=2, actualizada_en=AHORA - timedelta(minutes=10))
    assert (await decision(s["decision_id"]))["reclamada_en"] is None
    await tiktok_agente.barrer(AHORA)
    assert await estado_de(s["decision_id"]) == ("fallido", "reintentos_agotados")


async def test_con_una_retoma_menos_que_c14_todavia_se_retoma(negocio_tiktok, modelo, cliente):
    s = await sembrar(negocio_tiktok, reintentos_barrido=1, actualizada_en=AHORA - timedelta(minutes=10))
    await tiktok_agente.barrer(AHORA)
    fila = await decision(s["decision_id"])
    assert (fila["estado"], fila["reintentos_barrido"]) == ("publicada", 2)


# ============================================================ retoma tras caída entre cobrar y cobrada (RF-20 CA11)
async def test_retoma_con_texto_publica_sin_modelo_ni_cobro_ni_comprobaciones(negocio_tiktok, modelo, cliente, monkeypatch):
    monkeypatch.setattr(settings, "TIKTOK_AGENTE_MAX_POR_VIDEO_HORA", 1)  # el tope no se reaplica
    cuenta = await negocio_tiktok["crear_cuenta"](agente_activo=True)
    for _ in range(2):  # saturan el tope por video
        await sembrar(
            negocio_tiktok, cuenta=cuenta, estado="cobrada", saldo=None, texto_generado="t",
            cobrada_en=AHORA - timedelta(minutes=5), reclamada_en=AHORA - timedelta(minutes=5), tope_reservado=True,
            envio_iniciado_en=AHORA - timedelta(seconds=10), intentos_publicacion=1,
        )
    texto = "Visita https://no-esta-en-el-prompt.example @alguien " + "x" * 300  # no se revalida
    s = await sembrar(
        negocio_tiktok, cuenta=cuenta, saldo=1, estado="en_curso", reclamada_en=AHORA - timedelta(minutes=5),
        actualizada_en=AHORA - timedelta(minutes=5), texto_generado=texto, reintentos_barrido=2,
    )
    await cobrar_en_el_libro(s["tenant_id"], s["comment_id"])  # gasta el único crédito: saldo 0
    await tiktok_agente.barrer(AHORA)
    assert await estado_de(s["decision_id"]) == ("publicada", None)
    assert modelo.llamadas == []
    assert await cobros(s["tenant_id"], s["comment_id"]) == 1
    assert [c["texto"] for c in cliente.llamadas_de("responder")] == [texto]
    fila = await decision(s["decision_id"])
    assert fila["cobrada_en"] == AHORA and fila["tope_reservado"] is True


async def test_retoma_sin_texto_persistido_es_texto_perdido(negocio_tiktok, modelo, cliente):
    s = await sembrar(negocio_tiktok, estado="en_curso", reclamada_en=AHORA - timedelta(minutes=5))
    await cobrar_en_el_libro(s["tenant_id"], s["comment_id"])
    await tiktok_agente.barrer(AHORA)
    assert await estado_de(s["decision_id"]) == ("fallido", "texto_perdido")
    assert modelo.llamadas == [] and cliente.llamadas_de("responder") == []
    assert await cobros(s["tenant_id"], s["comment_id"]) == 1


async def test_la_antiguedad_solo_puede_terminar_la_retoma_como_publicacion_fallida(negocio_tiktok, modelo, cliente):
    s = await sembrar(
        negocio_tiktok, estado="en_curso", creado=AHORA - timedelta(hours=30),
        reclamada_en=AHORA - timedelta(minutes=5), texto_generado="Hola",
    )
    await cobrar_en_el_libro(s["tenant_id"], s["comment_id"])
    await tiktok_agente.barrer(AHORA)
    assert await estado_de(s["decision_id"]) == ("fallido", "publicacion_fallida")
    assert cliente.llamadas_de("responder") == [] and modelo.llamadas == []


async def test_una_pendiente_con_cobro_en_el_libro_se_resuelve_por_la_retoma(negocio_tiktok, modelo, cliente):
    # Perdió la carrera con el barrido tras cobrar: queda `pendiente` con el cobro hecho.
    s = await sembrar(negocio_tiktok, texto_generado="Hola desde antes")
    await cobrar_en_el_libro(s["tenant_id"], s["comment_id"])
    await tiktok_agente.procesar(s["decision_id"], AHORA)
    assert await estado_de(s["decision_id"]) == ("publicada", None)
    assert modelo.llamadas == []
    assert await cobros(s["tenant_id"], s["comment_id"]) == 1
    assert cliente.llamadas_de("responder")[0]["texto"] == "Hola desde antes"


# ============================================================ cobrada: envío, reintento y caída (CA15-CA18)
def _cobrada(negocio, **extras):
    base = {"texto_generado": "Respuesta guardada", "cobrada_en": AHORA - timedelta(minutes=10)}
    base.update(extras)
    return sembrar(negocio, estado="cobrada", **base)


async def test_cobrada_sin_envio_reciente_no_se_toca_y_pasado_el_plazo_se_publica(negocio_tiktok, cliente):
    exacto = await _cobrada(negocio_tiktok, cobrada_en=AHORA - C23)
    reciente = await _cobrada(negocio_tiktok, cobrada_en=AHORA - C23 + timedelta(seconds=1))
    await tiktok_agente.barrer(AHORA)
    assert (await estado_de(exacto["decision_id"]))[0] == "cobrada"
    assert (await estado_de(reciente["decision_id"]))[0] == "cobrada"
    assert cliente.llamadas_de("responder") == []
    vieja = await _cobrada(negocio_tiktok, cobrada_en=AHORA - C23 - timedelta(seconds=1))
    await tiktok_agente.barrer(AHORA)
    assert await estado_de(vieja["decision_id"]) == ("publicada", None)
    assert len(cliente.llamadas_de("responder")) == 1


@pytest.mark.parametrize("segundos", [119, 120])
async def test_envio_en_vuelo_no_se_toca(negocio_tiktok, cliente, segundos):
    s = await _cobrada(negocio_tiktok, intentos_publicacion=1, envio_iniciado_en=AHORA - timedelta(seconds=segundos))
    await tiktok_agente.barrer(AHORA)
    fila = await decision(s["decision_id"])
    assert (fila["estado"], fila["intentos_publicacion"]) == ("cobrada", 1)
    assert cliente.llamadas_de("responder") == []


async def test_envio_caido_con_un_intento_se_reintenta_una_vez_con_el_mismo_texto(negocio_tiktok, modelo, cliente):
    s = await _cobrada(negocio_tiktok, intentos_publicacion=1, envio_iniciado_en=AHORA - C23 - timedelta(seconds=1))
    await tiktok_agente.barrer(AHORA)
    assert await estado_de(s["decision_id"]) == ("publicada", None)
    llamadas = cliente.llamadas_de("responder")
    assert [c["texto"] for c in llamadas] == ["Respuesta guardada"]
    assert (await decision(s["decision_id"]))["intentos_publicacion"] == 2
    assert modelo.llamadas == [] and await cobros(s["tenant_id"], s["comment_id"]) == 0  # ni modelo ni cobro nuevo


async def test_si_el_reintento_falla_queda_fallido(negocio_tiktok, cliente):
    cliente.fallar_con("responder", "transitorio", 500, "/comments/reply")
    s = await _cobrada(negocio_tiktok, intentos_publicacion=1, envio_iniciado_en=AHORA - C23 - timedelta(seconds=1))
    await tiktok_agente.barrer(AHORA)
    assert await estado_de(s["decision_id"]) == ("fallido", "publicacion_fallida")
    assert (await decision(s["decision_id"]))["intentos_publicacion"] == 2


async def test_con_dos_intentos_y_envio_caido_es_fallido_pero_nunca_antes_del_plazo(negocio_tiktok, cliente):
    antes = await _cobrada(negocio_tiktok, intentos_publicacion=2, envio_iniciado_en=AHORA - timedelta(seconds=100))
    caido = await _cobrada(negocio_tiktok, intentos_publicacion=2, envio_iniciado_en=AHORA - C23 - timedelta(seconds=1))
    await tiktok_agente.barrer(AHORA)
    assert (await estado_de(antes["decision_id"]))[0] == "cobrada"
    assert await estado_de(caido["decision_id"]) == ("fallido", "publicacion_fallida")
    assert cliente.llamadas_de("responder") == []


@pytest.mark.parametrize("intentos", [0, 1])
async def test_comentario_de_mas_de_c8_horas_en_el_barrido_no_se_envia(negocio_tiktok, cliente, intentos):
    extras = {"intentos_publicacion": 1, "envio_iniciado_en": AHORA - timedelta(minutes=10)} if intentos else {}
    s = await _cobrada(negocio_tiktok, creado=AHORA - timedelta(hours=25), **extras)
    await tiktok_agente.barrer(AHORA)
    assert await estado_de(s["decision_id"]) == ("fallido", "publicacion_fallida")
    assert cliente.llamadas_de("responder") == []
    assert await respuestas(s["tenant_id"]) == []


async def test_el_hilo_principal_no_aplica_la_regla_de_antiguedad(negocio_tiktok, cliente):
    s = await _cobrada(negocio_tiktok, creado=AHORA - timedelta(hours=25), cobrada_en=AHORA)
    await tiktok_agente.publicar(s["decision_id"], AHORA)
    assert await estado_de(s["decision_id"]) == ("publicada", None)


# ============================================================ carrera (RF-18 CA19)
async def _responder_lento(cliente):
    async def lento(**kwargs):
        await asyncio.sleep(0.05)
        return RespuestaPublicada("resp-lenta", "PUBLISHED")

    cliente.programar("responder", lento)


async def test_dos_barridos_y_el_hilo_principal_envian_una_sola_vez_el_primer_intento(negocio_tiktok, cliente):
    await _responder_lento(cliente)
    s = await _cobrada(negocio_tiktok, cobrada_en=AHORA - timedelta(seconds=200))
    await asyncio.gather(
        tiktok_agente.barrer(AHORA), tiktok_agente.barrer(AHORA), tiktok_agente.publicar(s["decision_id"], AHORA)
    )
    assert len(cliente.llamadas_de("responder")) == 1
    fila = await decision(s["decision_id"])
    assert fila["intentos_publicacion"] == 1 and fila["estado"] == "publicada"
    assert len(await respuestas(s["tenant_id"])) == 1


async def test_la_carrera_del_reintento_tambien_envia_una_sola_vez(negocio_tiktok, cliente):
    await _responder_lento(cliente)
    s = await _cobrada(negocio_tiktok, intentos_publicacion=1, envio_iniciado_en=AHORA - timedelta(seconds=200))
    await asyncio.gather(
        tiktok_agente.barrer(AHORA), tiktok_agente.barrer(AHORA), tiktok_agente.publicar(s["decision_id"], AHORA)
    )
    assert len(cliente.llamadas_de("responder")) == 1
    fila = await decision(s["decision_id"])
    assert fila["intentos_publicacion"] == 2


async def test_barridos_simultaneos_sobre_pendientes_no_duplican_nada(negocio_tiktok, modelo, cliente):
    s = await sembrar(negocio_tiktok, actualizada_en=AHORA - timedelta(minutes=10))
    await asyncio.gather(*(tiktok_agente.barrer(AHORA) for _ in range(3)))
    assert len(cliente.llamadas_de("responder")) == 1 and await cobros(s["tenant_id"], s["comment_id"]) == 1
    assert (await decision(s["decision_id"]))["reintentos_barrido"] == 1


# ============================================================ reactivar el canal (RF-31 CA4)
async def test_al_reactivar_el_canal_se_resuelven_las_decisiones_viejas(negocio_tiktok, modelo, cliente):
    vieja = AHORA - timedelta(hours=30)
    pendiente = await sembrar(negocio_tiktok, creado=vieja)
    en_curso = await sembrar(negocio_tiktok, creado=vieja, estado="en_curso", reclamada_en=vieja, tope_reservado=True)
    cobrada = await sembrar(
        negocio_tiktok, creado=vieja, estado="cobrada", texto_generado="Hola", cobrada_en=AHORA - timedelta(hours=29)
    )
    await tiktok_agente.barrer(AHORA)
    assert await estado_de(pendiente["decision_id"]) == ("omitido", "demasiado_antiguo")
    assert await estado_de(en_curso["decision_id"]) == ("omitido", "demasiado_antiguo")
    # Una `cobrada` NUNCA se omite: termina fallido y sin enviar (RF-18 CA20).
    assert await estado_de(cobrada["decision_id"]) == ("fallido", "publicacion_fallida")
    assert cliente.llamadas_de("responder") == [] and modelo.llamadas == []


# ============================================================ jobs y planificador
def _scheduler(monkeypatch, habilitado):
    monkeypatch.setattr(settings, "TIKTOK_CANAL_HABILITADO", habilitado)
    monkeypatch.setattr(alertas_background.AsyncIOScheduler, "start", lambda self: None)
    return alertas_background.iniciar_scheduler()


def test_con_c22_falso_no_se_registra_el_barrido_pero_si_la_retencion(monkeypatch):
    scheduler = _scheduler(monkeypatch, False)
    assert scheduler.get_job(tiktok_background.JOB_ID_BARRIDO) is None
    retencion = scheduler.get_job(tiktok_background.JOB_ID_RETENCION)
    assert retencion is not None and retencion.func is tiktok_background.job_retencion


def test_con_c22_verdadero_se_registran_ambos_con_sus_garantias(monkeypatch):
    scheduler = _scheduler(monkeypatch, True)
    barrido = scheduler.get_job(tiktok_background.JOB_ID_BARRIDO)
    assert barrido is not None and barrido.func is tiktok_background.job_barrido
    assert barrido.trigger.interval == timedelta(seconds=settings.TIKTOK_BARRIDO_SEGUNDOS)
    retencion = scheduler.get_job(tiktok_background.JOB_ID_RETENCION)
    campos = {c.name: str(c) for c in retencion.trigger.fields}
    assert campos["hour"] == "4" and campos["minute"] == "30"  # 04:30 UTC fijo
    assert str(retencion.trigger.timezone) == "UTC"
    for trabajo in (barrido, retencion):
        assert trabajo.max_instances == 1 and trabajo.coalesce is True


async def test_los_jobs_no_propagan_un_error(monkeypatch, caplog):
    async def falla(*a, **k):
        raise RuntimeError("COMENTARIO-SECRETO")

    monkeypatch.setattr(tiktok_agente, "barrer", falla)
    from services import tiktok_datos

    monkeypatch.setattr(tiktok_datos, "aplicar_retencion", falla)
    with caplog.at_level(logging.DEBUG):
        await tiktok_background.job_barrido()
        await tiktok_background.job_retencion()
