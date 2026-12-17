"""
Máquina de estados, orden normativo, cobro y publicación del agente de comentarios
de TikTok (spec 002, T7): RF-6 CA3, RF-7 CA4, RF-18 (CA1-CA14, CA21), RF-19 CA10,
RF-20 (CA1-CA5), RF-22 CA3/CA4, RF-29 CA3/CA5/CA6, NF8, NF9.

BD real; sin red: el modelo y el cliente de TikTok son dobles; `ahora` se inyecta.
"""

import asyncio
import logging
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

import realtime
from config import settings
from services import creditos, tiktok_agente, tiktok_cuentas, tiktok_reglas as reglas, uso_ia
from services.agente import comentarios as comentarios_agente
from services.tiktok_agente import TransicionProhibida
from session import execute, fetch_value, transaccion
from tests.ayuda_tiktok_agente import (
    AHORA, SALIDA_VALIDA, ModeloFalso, cobrar_en_el_libro, cobros, consumos, dar_saldo, decision,
    estado_de, instalar_modelo, respuestas, sembrar,
)

pytestmark = pytest.mark.usefixtures("tiktok_habilitado")


# ------------------------------------------------------------ fixtures
@pytest.fixture
def modelo(monkeypatch):
    return instalar_modelo(monkeypatch, ModeloFalso())


@pytest.fixture
def cliente(cliente_tiktok):
    return cliente_tiktok


@pytest.fixture
def emisiones(monkeypatch):
    registro: list = []

    async def emitir(tenant_id, evento, video_id, comment_id):
        registro.append((tenant_id, evento, video_id, comment_id))

    monkeypatch.setattr(realtime, "emitir_tiktok", emitir)
    return registro


# ============================================================ las 36 combinaciones
def _campos_destino(destino):
    return {"texto_generado": "texto", "cobrada_en": AHORA} if destino == "cobrada" else {}


def _motivo_para(destino):
    return {"omitido": "sin_texto", "fallido": "error_modelo"}.get(destino)


def _sembrar_en(estado):
    extras: dict = {}
    motivo = None
    if estado == "en_curso":
        extras = {"reclamada_en": AHORA}
    elif estado == "cobrada":
        extras = {"texto_generado": "texto", "cobrada_en": AHORA}
    elif estado in ("omitido", "fallido"):
        motivo = _motivo_para(estado)
    return extras, motivo


PERMITIDAS = [
    ("pendiente", "en_curso", None),
    ("pendiente", "omitido", "agente_apagado"),
    ("pendiente", "fallido", "reintentos_agotados"),
    ("en_curso", "omitido", "sin_creditos"),
    ("en_curso", "fallido", "error_modelo"),
    ("en_curso", "cobrada", None),
    ("en_curso", "pendiente", None),
    ("cobrada", "publicada", None),
    ("cobrada", "fallido", "cuenta_no_disponible"),
]
PROHIBIDAS = [
    (o, d)
    for o in reglas.ESTADOS_DECISION
    for d in reglas.ESTADOS_DECISION
    if (o, d) not in {(a, b) for a, b, _ in PERMITIDAS}
]


def test_son_9_permitidas_y_27_prohibidas():
    assert len(PERMITIDAS) == 9 and len(PROHIBIDAS) == 27
    assert {(o, d) for o, d, _ in PERMITIDAS} == set(reglas.TRANSICIONES)


@pytest.mark.parametrize(("origen", "destino", "motivo"), PERMITIDAS)
async def test_transicion_permitida(negocio_tiktok, origen, destino, motivo):
    extras, motivo_origen = _sembrar_en(origen)
    s = await sembrar(negocio_tiktok, estado=origen, motivo=motivo_origen, **extras)
    async with transaccion() as conn:
        ok = await tiktok_agente.transicionar(
            conn, s["decision_id"], origen, destino, motivo, ahora=AHORA, **_campos_destino(destino)
        )
    assert ok is True
    assert await estado_de(s["decision_id"]) == (destino, motivo)


@pytest.mark.parametrize(("origen", "destino"), PROHIBIDAS)
async def test_transicion_prohibida(negocio_tiktok, origen, destino):
    extras, motivo_origen = _sembrar_en(origen)
    s = await sembrar(negocio_tiktok, estado=origen, motivo=motivo_origen, **extras)
    antes = await decision(s["decision_id"])
    with pytest.raises(TransicionProhibida):
        async with transaccion() as conn:
            await tiktok_agente.transicionar(
                conn, s["decision_id"], origen, destino, _motivo_para(destino), ahora=AHORA,
                **_campos_destino(destino),
            )
    despues = await decision(s["decision_id"])
    assert (despues["estado"], despues["motivo"]) == (antes["estado"], antes["motivo"])


async def test_cobrada_nunca_pasa_a_omitido_ni_con_cualquier_motivo(negocio_tiktok):
    s = await sembrar(negocio_tiktok, estado="cobrada", texto_generado="t", cobrada_en=AHORA)
    for motivo in reglas.MOTIVOS_OMISION:
        with pytest.raises(TransicionProhibida):
            async with transaccion() as conn:
                await tiktok_agente.transicionar(conn, s["decision_id"], "cobrada", "omitido", motivo, ahora=AHORA)
    assert (await estado_de(s["decision_id"]))[0] == "cobrada"


async def test_motivo_incorrecto_para_una_transicion_permitida_se_rechaza(negocio_tiktok):
    s = await sembrar(negocio_tiktok, estado="en_curso", reclamada_en=AHORA)
    with pytest.raises(TransicionProhibida):
        async with transaccion() as conn:
            await tiktok_agente.transicionar(conn, s["decision_id"], "en_curso", "fallido", "publicacion_fallida", ahora=AHORA)
    with pytest.raises(TransicionProhibida):
        async with transaccion() as conn:
            await tiktok_agente.transicionar(conn, s["decision_id"], "en_curso", "omitido", None, ahora=AHORA)


async def test_perder_la_carrera_devuelve_false(negocio_tiktok):
    s = await sembrar(negocio_tiktok, estado="en_curso", reclamada_en=AHORA)
    async with transaccion() as conn:
        ok = await tiktok_agente.transicionar(conn, s["decision_id"], "pendiente", "en_curso", None, ahora=AHORA)
    assert ok is False
    assert (await estado_de(s["decision_id"]))[0] == "en_curso"


# ============================================================ motivos de omisión (RF-18 CA1)
async def _procesar(s, ahora=AHORA):
    await tiktok_agente.procesar(s["decision_id"], ahora)
    return await estado_de(s["decision_id"])


def _sin_efectos(modelo, cliente):
    assert modelo.llamadas == []
    assert cliente.llamadas_de("responder") == []


async def test_camino_feliz_publica_y_cobra_una_vez(negocio_tiktok, modelo, cliente, emisiones):
    s = await sembrar(negocio_tiktok)
    assert await _procesar(s) == ("publicada", None)
    assert await cobros(s["tenant_id"], s["comment_id"]) == 1
    assert await consumos(s["tenant_id"]) == 1
    llamadas = cliente.llamadas_de("responder")
    assert len(llamadas) == 1
    assert llamadas[0]["cuenta"] == s["cuenta"]["account_id"] and llamadas[0]["comment_id"] == s["comment_id"]
    assert llamadas[0]["texto"] == SALIDA_VALIDA
    fila = await decision(s["decision_id"])
    assert fila["cobrada_en"] is not None and fila["texto_generado"] == SALIDA_VALIDA
    resp = await respuestas(s["tenant_id"])
    assert len(resp) == 1 and resp[0]["origen"] == "agente" and resp[0]["portal_user_id"] is None
    assert resp[0]["texto"] == SALIDA_VALIDA and resp[0]["comentario_id"] == s["comentario_id"]
    assert emisiones[-1] == (s["tenant_id"], "tiktok_comentario_actualizado", s["video_id"], s["comment_id"])
    # el cobro queda identificado como respuesta de comentario de TikTok (RF-20 CA9)
    assert await fetch_value(
        "SELECT herramienta FROM credit_transactions WHERE tenant_id=$1 AND referencia=$2",
        s["tenant_id"], f"comentario:{s['comment_id']}",
    ) == "tiktok_comentario"


async def test_modulo_desactivado(negocio_tiktok, modelo, cliente):
    s = await sembrar(negocio_tiktok)
    await negocio_tiktok["quitar_familia"]()
    assert await _procesar(s) == ("omitido", "modulo_desactivado")
    _sin_efectos(modelo, cliente)


async def test_cuenta_inactiva(negocio_tiktok, modelo, cliente):
    cuenta = await negocio_tiktok["crear_cuenta"](estado="desconectada", agente_activo=True)
    s = await sembrar(negocio_tiktok, cuenta=cuenta)
    assert await _procesar(s) == ("omitido", "cuenta_inactiva")
    _sin_efectos(modelo, cliente)


async def test_cuenta_requiere_atencion_solo_con_autorizacion_revocada(negocio_tiktok, modelo, cliente):
    s = await sembrar(negocio_tiktok)
    await execute("UPDATE tiktok_cuentas SET atencion_motivo='autorizacion_revocada' WHERE id=$1", s["cuenta"]["id"])
    assert await _procesar(s) == ("omitido", "cuenta_requiere_atencion")
    _sin_efectos(modelo, cliente)


@pytest.mark.parametrize("motivo", ["fallas_sostenidas", "webhook_no_registrado"])
async def test_con_los_otros_motivos_de_atencion_el_agente_corre(negocio_tiktok, modelo, cliente, motivo):
    s = await sembrar(negocio_tiktok)
    await execute("UPDATE tiktok_cuentas SET atencion_motivo=$2 WHERE id=$1", s["cuenta"]["id"], motivo)
    assert await _procesar(s) == ("publicada", None)


async def test_agente_apagado(negocio_tiktok, modelo, cliente):
    s = await sembrar(negocio_tiktok, agente_activo=False)
    assert await _procesar(s) == ("omitido", "agente_apagado")
    _sin_efectos(modelo, cliente)


async def test_rafaga_solo_se_evalua_con_el_agente_encendido(negocio_tiktok, modelo, cliente):
    encendido = await sembrar(negocio_tiktok, en_rafaga=True)
    assert await _procesar(encendido) == ("omitido", "rafaga_webhook")
    await execute("UPDATE tiktok_cuentas SET agente_activo = false WHERE id = $1", encendido["cuenta"]["id"])
    apagado = await sembrar(negocio_tiktok, cuenta=encendido["cuenta"], en_rafaga=True)
    assert await _procesar(apagado) == ("omitido", "agente_apagado")
    _sin_efectos(modelo, cliente)


@pytest.mark.parametrize("que", ["sin_codigo", "sin_clave"])
async def test_agente_no_disponible(negocio_tiktok, modelo, cliente, monkeypatch, que):
    s = await sembrar(negocio_tiktok)
    if que == "sin_codigo":
        monkeypatch.setattr(settings, "AGENTE_EN_CODIGO", False)
    else:
        monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "")
    assert await _procesar(s) == ("omitido", "agente_no_disponible")
    _sin_efectos(modelo, cliente)


async def test_sin_acceso_por_agente_de_ia_apagado_no_toca_el_embudo(negocio_tiktok, modelo, cliente, monkeypatch):
    import routers.eventos as eventos

    async def no_debe_llamarse(*a, **k):
        raise AssertionError("on_mensaje_entrante no debe invocarse para comentarios")

    monkeypatch.setattr(eventos, "on_mensaje_entrante", no_debe_llamarse)
    s = await sembrar(negocio_tiktok)
    await execute(
        "INSERT INTO tenant_servicios (tenant_id, agente_ia_activo) VALUES ($1, false) "
        "ON CONFLICT (tenant_id) DO UPDATE SET agente_ia_activo = false",
        s["tenant_id"],
    )
    assert await _procesar(s) == ("omitido", "sin_acceso")
    _sin_efectos(modelo, cliente)


async def test_sin_acceso_por_suscripcion_sin_acceso_de_pagos(negocio_tiktok, modelo, cliente, monkeypatch):
    async def denegado(tenant_id):
        return SimpleNamespace(permitido=False)

    monkeypatch.setattr(tiktok_agente, "acceso_pagos", denegado)
    s = await sembrar(negocio_tiktok)
    assert await _procesar(s) == ("omitido", "sin_acceso")
    _sin_efectos(modelo, cliente)


async def test_no_es_nivel_superior(negocio_tiktok, modelo, cliente):
    s = await sembrar(negocio_tiktok, parent="padre-1")
    assert await _procesar(s) == ("omitido", "no_es_nivel_superior")
    _sin_efectos(modelo, cliente)


async def test_comentario_propio_solo_con_n7_confirmado(negocio_tiktok, modelo, cliente, monkeypatch):
    cuenta = await negocio_tiktok["crear_cuenta"](agente_activo=True)
    s = await sembrar(negocio_tiktok, cuenta=cuenta, autor_open_id=cuenta["account_id"])
    # Sin N7: el motivo no se evalúa (RF-18 CA5): el agente responde.
    assert await _procesar(s) == ("publicada", None)
    monkeypatch.setattr(settings, "TIKTOK_OPEN_ID_IGUAL_ACCOUNT_ID", True)
    s2 = await sembrar(negocio_tiktok, cuenta=cuenta, autor_open_id=cuenta["account_id"])
    assert await _procesar(s2) == ("omitido", "comentario_propio")
    ajeno = await sembrar(negocio_tiktok, cuenta=cuenta, autor_open_id="otra-persona")
    assert await _procesar(ajeno) == ("publicada", None)


async def test_comentario_oculto(negocio_tiktok, modelo, cliente):
    s = await sembrar(negocio_tiktok)
    await execute("UPDATE tiktok_comentarios SET oculto_local = true WHERE id = $1", s["comentario_id"])
    assert await _procesar(s) == ("omitido", "comentario_oculto")
    _sin_efectos(modelo, cliente)


async def test_comentario_oculto_por_estado_del_proveedor(negocio_tiktok, modelo, cliente):
    s = await sembrar(negocio_tiktok)
    await execute("UPDATE tiktok_comentarios SET status_proveedor = 'HIDDEN' WHERE id = $1", s["comentario_id"])
    assert await _procesar(s) == ("omitido", "comentario_oculto")


@pytest.mark.parametrize("texto", ["", "   \n  "])
async def test_sin_texto(negocio_tiktok, modelo, cliente, texto):
    s = await sembrar(negocio_tiktok, texto=texto)
    assert await _procesar(s) == ("omitido", "sin_texto")
    _sin_efectos(modelo, cliente)


async def test_demasiado_antiguo(negocio_tiktok, modelo, cliente):
    s = await sembrar(negocio_tiktok, creado=AHORA - timedelta(hours=25))
    assert await _procesar(s) == ("omitido", "demasiado_antiguo")
    _sin_efectos(modelo, cliente)


async def test_en_el_limite_de_antiguedad_todavia_responde(negocio_tiktok, modelo, cliente):
    s = await sembrar(negocio_tiktok, creado=AHORA - timedelta(hours=24))
    assert await _procesar(s) == ("publicada", None)


async def test_precedencia_de_los_motivos(negocio_tiktok, modelo, cliente):
    # Agente apagado + sin texto + oculto: gana el primero del orden de RF-18 CA1.
    s = await sembrar(negocio_tiktok, agente_activo=False, texto="", parent="p")
    assert await _procesar(s) == ("omitido", "agente_apagado")
    cuenta = await negocio_tiktok["crear_cuenta"](estado="desconectada", agente_activo=False)
    s2 = await sembrar(negocio_tiktok, cuenta=cuenta, texto="")
    await negocio_tiktok["quitar_familia"]()
    assert await _procesar(s2) == ("omitido", "modulo_desactivado")


async def test_procesar_ignora_una_decision_que_ya_no_esta_pendiente(negocio_tiktok, modelo, cliente):
    s = await sembrar(negocio_tiktok, estado="omitido", motivo="sin_texto")
    assert await _procesar(s) == ("omitido", "sin_texto")
    assert modelo.llamadas == []


# ============================================================ orden normativo, saldo y cobro
async def test_orden_normativo_con_espias(negocio_tiktok, modelo, cliente, monkeypatch):
    s = await sembrar(negocio_tiktok)
    orden: list[str] = []

    def envolver(nombre, modulo, atributo, antes=None):
        original = getattr(modulo, atributo)
        if asyncio.iscoroutinefunction(original):
            async def espia(*args, **kwargs):
                orden.append(nombre)
                if antes:
                    await antes()
                return await original(*args, **kwargs)
        else:
            def espia(*args, **kwargs):
                orden.append(nombre)
                return original(*args, **kwargs)
        monkeypatch.setattr(modulo, atributo, espia)

    async def texto_ya_persistido():
        fila = await decision(s["decision_id"])
        assert fila["texto_generado"] == SALIDA_VALIDA and fila["estado"] == "en_curso"
        assert await cobros(s["tenant_id"], s["comment_id"]) == 0

    envolver("tope_mensual", uso_ia, "uso_ciclo")
    envolver("topes_hora", tiktok_agente, "reservar_topes")
    envolver("saldo", creditos, "saldo_total")
    envolver("modelo", comentarios_agente, "generar")
    envolver("consumo", comentarios_agente, "registrar_consumo")
    envolver("validacion", reglas, "validar_salida")
    envolver("cobro", creditos, "consumir_credito", antes=texto_ya_persistido)

    async def responder(**kwargs):
        orden.append("publicar")
        assert await cobros(s["tenant_id"], s["comment_id"]) == 1
        return SimpleNamespace(comment_id="resp-1", status="PUBLISHED")

    cliente.programar("responder", responder)

    assert await _procesar(s) == ("publicada", None)
    assert orden == ["tope_mensual", "topes_hora", "saldo", "modelo", "consumo", "validacion", "cobro", "publicar"]


async def test_sin_saldo_no_se_llama_al_modelo_ni_se_registra_consumo(negocio_tiktok, modelo, cliente):
    s = await sembrar(negocio_tiktok, saldo=0)
    assert await _procesar(s) == ("omitido", "sin_creditos")
    _sin_efectos(modelo, cliente)
    assert await consumos(s["tenant_id"]) == 0 and await cobros(s["tenant_id"], s["comment_id"]) == 0


async def test_saldo_agotado_entre_la_comprobacion_y_el_cobro(negocio_tiktok, monkeypatch, cliente):
    s = await sembrar(negocio_tiktok, saldo=1)

    async def gastar_el_saldo():
        await dar_saldo(s["tenant_id"], 0)

    modelo = instalar_modelo(monkeypatch, ModeloFalso(alta=gastar_el_saldo))
    assert await _procesar(s) == ("omitido", "sin_creditos")
    assert len(modelo.llamadas) == 1
    assert await consumos(s["tenant_id"]) == 1  # el modelo ya gastado se registra (RF-20 CA3)
    assert await cobros(s["tenant_id"], s["comment_id"]) == 0
    assert cliente.llamadas_de("responder") == []


async def test_cobro_idempotente_repetido_es_exito_aunque_no_quede_saldo(negocio_tiktok, modelo, cliente, monkeypatch):
    s = await sembrar(negocio_tiktok, saldo=1)
    await cobrar_en_el_libro(s["tenant_id"], s["comment_id"])  # gasta el único crédito
    assert float(await creditos.saldo_total(s["tenant_id"])) == 0

    async def sin_cobro_previo(tenant_id, referencia):
        return False  # forzamos el camino normal para ejercitar el paso 13

    async def saldo_visible(tenant_id):
        return 1

    monkeypatch.setattr(creditos, "existe_cobro", sin_cobro_previo)
    monkeypatch.setattr(creditos, "saldo_total", saldo_visible)
    assert await _procesar(s) == ("publicada", None)
    assert await cobros(s["tenant_id"], s["comment_id"]) == 1


async def test_no_hay_doble_cobro_con_procesar_y_barrer_repetidos(negocio_tiktok, modelo, cliente):
    s = await sembrar(negocio_tiktok)
    await tiktok_agente.procesar(s["decision_id"], AHORA)
    await tiktok_agente.procesar(s["decision_id"], AHORA)
    await tiktok_agente.barrer(AHORA + timedelta(minutes=10))
    await tiktok_agente.barrer(AHORA + timedelta(minutes=10))
    assert await cobros(s["tenant_id"], s["comment_id"]) == 1
    assert len(cliente.llamadas_de("responder")) == 1 and len(modelo.llamadas) == 1
    assert await fetch_value(
        "SELECT count(*) FROM credit_transactions WHERE tenant_id=$1 AND tipo='gasto' AND referencia=$2 AND herramienta='tiktok_comentario'",
        s["tenant_id"], f"comentario:{s['comment_id']}",
    ) == 1


async def test_error_del_modelo_deja_fallido_sin_cobro_ni_publicacion(negocio_tiktok, monkeypatch, cliente):
    modelo = instalar_modelo(monkeypatch, ModeloFalso(error=RuntimeError("sin clave")))
    s = await sembrar(negocio_tiktok)
    assert await _procesar(s) == ("fallido", "error_modelo")
    assert await cobros(s["tenant_id"], s["comment_id"]) == 0
    assert cliente.llamadas_de("responder") == []


@pytest.mark.parametrize(
    "salida",
    ["", "   ", "x" * 151, "Visita https://malo.example/oferta", "Escríbenos a www.malo.example", "Pregunta a @alguien", "Usa #oferta"],
)
async def test_salida_invalida_omite_sin_cobrar(negocio_tiktok, monkeypatch, cliente, salida):
    instalar_modelo(monkeypatch, ModeloFalso(texto=salida))
    s = await sembrar(negocio_tiktok)
    assert await _procesar(s) == ("omitido", "texto_no_valido")
    assert await cobros(s["tenant_id"], s["comment_id"]) == 0
    assert cliente.llamadas_de("responder") == []
    assert await consumos(s["tenant_id"]) == 1  # se llamó al modelo: el consumo se registra (RF-20 CA7)
    assert (await decision(s["decision_id"]))["texto_generado"] is None


async def test_un_fallo_al_registrar_el_consumo_no_impide_publicar(negocio_tiktok, modelo, cliente, monkeypatch):
    async def falla(*a, **k):
        return False

    monkeypatch.setattr(comentarios_agente, "registrar_consumo", falla)
    s = await sembrar(negocio_tiktok)
    assert await _procesar(s) == ("publicada", None)


# ============================================================ reclamo atómico
async def test_ejecuciones_concurrentes_publican_una_sola_vez(negocio_tiktok, modelo, cliente):
    s = await sembrar(negocio_tiktok)
    await asyncio.gather(*(tiktok_agente.procesar(s["decision_id"], AHORA) for _ in range(6)))
    assert await estado_de(s["decision_id"]) == ("publicada", None)
    assert len(cliente.llamadas_de("responder")) == 1
    assert len(modelo.llamadas) == 1
    assert await cobros(s["tenant_id"], s["comment_id"]) == 1
    assert len(await respuestas(s["tenant_id"])) == 1


# ============================================================ publicación
@pytest.mark.parametrize(("clase", "status"), [("solicitud", 400), ("autorizacion", 401), ("recurso", 403)])
async def test_400_401_403_fallan_sin_reintento(negocio_tiktok, modelo, cliente, clase, status):
    cliente.fallar_con("responder", clase, status, reglas.ENDPOINT_RESPONDER)
    s = await sembrar(negocio_tiktok)
    assert await _procesar(s) == ("fallido", "publicacion_fallida")
    assert len(cliente.llamadas_de("responder")) == 1
    fila = await decision(s["decision_id"])
    assert fila["intentos_publicacion"] == 1
    assert await cobros(s["tenant_id"], s["comment_id"]) == 1  # sin reembolso
    assert await respuestas(s["tenant_id"]) == []
    # El barrido no vuelve a intentarlo.
    await tiktok_agente.barrer(AHORA + timedelta(hours=1))
    assert len(cliente.llamadas_de("responder")) == 1
    if status == 401:  # el 401 alimenta la clasificación de §10.3
        assert await fetch_value("SELECT atencion_motivo FROM tiktok_cuentas WHERE id=$1", s["cuenta"]["id"]) == "autorizacion_revocada"
    if status == 403:  # error por recurso: la cuenta no se marca
        assert await fetch_value("SELECT atencion_motivo FROM tiktok_cuentas WHERE id=$1", s["cuenta"]["id"]) is None


@pytest.mark.parametrize(("clase", "status"), [("transitorio", 500), ("transitorio", None), ("limite", 429)])
async def test_fallo_transitorio_deja_cobrada_sin_reembolso(negocio_tiktok, modelo, cliente, clase, status):
    cliente.fallar_con("responder", clase, status, reglas.ENDPOINT_RESPONDER)
    s = await sembrar(negocio_tiktok)
    assert await _procesar(s) == ("cobrada", None)
    fila = await decision(s["decision_id"])
    assert fila["intentos_publicacion"] == 1 and fila["envio_iniciado_en"] is not None
    assert await cobros(s["tenant_id"], s["comment_id"]) == 1
    assert await fetch_value(
        "SELECT count(*) FROM credit_transactions WHERE tenant_id=$1 AND tipo IN ('devolucion','ajuste')", s["tenant_id"]
    ) == 0
    assert await respuestas(s["tenant_id"]) == []


# ============================================================ cierre por cuenta, familia e interruptor (RF-18 CA21)
async def _usuario(negocio):
    return SimpleNamespace(id=negocio["usuario_id"])


async def test_pendiente_se_cierra_de_inmediato_por_interruptor(negocio_tiktok, modelo, cliente):
    s = await sembrar(negocio_tiktok)
    await tiktok_cuentas.cambiar_interruptor(s["tenant_id"], await _usuario(negocio_tiktok), False, AHORA)
    assert await estado_de(s["decision_id"]) == ("omitido", "agente_apagado")


async def test_pendiente_se_cierra_de_inmediato_al_desconectar(negocio_tiktok, modelo, cliente):
    s = await sembrar(negocio_tiktok)
    await tiktok_cuentas.desconectar(s["tenant_id"], AHORA)
    assert await estado_de(s["decision_id"]) == ("omitido", "cuenta_inactiva")


async def test_pendiente_se_cierra_al_procesar_si_perdio_la_familia(negocio_tiktok, modelo, cliente):
    s = await sembrar(negocio_tiktok)
    await negocio_tiktok["quitar_familia"]()
    assert await _procesar(s) == ("omitido", "modulo_desactivado")
    _sin_efectos(modelo, cliente)


async def test_pendiente_se_cierra_al_reemplazar_la_cuenta(negocio_tiktok, modelo, cliente, cliente_tiktok, monkeypatch):
    s = await sembrar(negocio_tiktok)
    async with transaccion() as conn:
        await tiktok_agente.cerrar_pendientes(conn, s["tenant_id"], s["cuenta"]["id"], "cuenta_inactiva", AHORA)
    assert await estado_de(s["decision_id"]) == ("omitido", "cuenta_inactiva")


async def test_cerrar_pendientes_no_toca_otros_estados_ni_otra_cuenta(negocio_tiktok):
    pendiente = await sembrar(negocio_tiktok)
    en_curso = await sembrar(negocio_tiktok, cuenta=pendiente["cuenta"], estado="en_curso", reclamada_en=AHORA)
    cobrada = await sembrar(negocio_tiktok, cuenta=pendiente["cuenta"], estado="cobrada", texto_generado="t", cobrada_en=AHORA)
    otra = await negocio_tiktok["crear_cuenta"](estado="desconectada")
    otra_pendiente = await sembrar(negocio_tiktok, cuenta=otra)
    async with transaccion() as conn:
        n = await tiktok_agente.cerrar_pendientes(conn, pendiente["tenant_id"], pendiente["cuenta"]["id"], "agente_apagado", AHORA)
    assert n == 1
    assert (await estado_de(pendiente["decision_id"]))[0] == "omitido"
    assert (await estado_de(en_curso["decision_id"]))[0] == "en_curso"
    assert (await estado_de(cobrada["decision_id"]))[0] == "cobrada"
    assert (await estado_de(otra_pendiente["decision_id"]))[0] == "pendiente"


CAUSAS = ["agente_apagado", "cuenta_inactiva", "modulo_desactivado"]


async def _provocar(causa, negocio, cuenta):
    if causa == "agente_apagado":
        await execute("UPDATE tiktok_cuentas SET agente_activo = false WHERE id = $1", cuenta["id"])
    elif causa == "cuenta_inactiva":
        await execute("UPDATE tiktok_cuentas SET estado = 'desconectada' WHERE id = $1", cuenta["id"])
    else:
        await negocio["quitar_familia"]()


@pytest.mark.parametrize("causa", CAUSAS)
async def test_en_curso_antes_del_cobro_se_omite_sin_cobrar(negocio_tiktok, monkeypatch, cliente, causa):
    s = await sembrar(negocio_tiktok)

    async def ocurre_durante_el_modelo():
        await _provocar(causa, negocio_tiktok, s["cuenta"])

    modelo = instalar_modelo(monkeypatch, ModeloFalso(alta=ocurre_durante_el_modelo))
    assert await _procesar(s) == ("omitido", causa)
    assert await cobros(s["tenant_id"], s["comment_id"]) == 0
    assert cliente.llamadas_de("responder") == []
    assert await consumos(s["tenant_id"]) == 1  # el modelo se llamó: su consumo se registra


@pytest.mark.parametrize("causa", ["cuenta_inactiva", "modulo_desactivado"])
async def test_cobrada_con_cuenta_o_familia_perdidas_termina_fallido_nunca_omitido(negocio_tiktok, cliente, causa):
    s = await sembrar(negocio_tiktok, estado="cobrada", texto_generado="Hola", cobrada_en=AHORA)
    await cobrar_en_el_libro(s["tenant_id"], s["comment_id"])
    await _provocar(causa, negocio_tiktok, s["cuenta"])
    await tiktok_agente.publicar(s["decision_id"], AHORA)
    assert await estado_de(s["decision_id"]) == ("fallido", "cuenta_no_disponible")
    assert cliente.llamadas_de("responder") == []
    assert await cobros(s["tenant_id"], s["comment_id"]) == 1


async def test_cobrada_se_publica_aunque_el_interruptor_se_haya_apagado(negocio_tiktok, cliente):
    s = await sembrar(negocio_tiktok, estado="cobrada", texto_generado="Hola", cobrada_en=AHORA)
    await _provocar("agente_apagado", negocio_tiktok, s["cuenta"])
    await tiktok_agente.publicar(s["decision_id"], AHORA)
    assert await estado_de(s["decision_id"]) == ("publicada", None)
    assert cliente.llamadas_de("responder")[0]["texto"] == "Hola"


async def test_cobrada_sigue_publicandose_si_la_cuenta_pide_atencion(negocio_tiktok, cliente):
    s = await sembrar(negocio_tiktok, estado="cobrada", texto_generado="Hola", cobrada_en=AHORA)
    await execute("UPDATE tiktok_cuentas SET atencion_motivo='fallas_sostenidas' WHERE id=$1", s["cuenta"]["id"])
    await tiktok_agente.publicar(s["decision_id"], AHORA)
    assert (await estado_de(s["decision_id"]))[0] == "publicada"


# ============================================================ ciclo de vida del plan e interruptor
async def test_baja_de_plan_conserva_datos_y_no_responde_retroactivamente(negocio_tiktok, modelo, cliente):
    cuenta = await negocio_tiktok["crear_cuenta"](agente_activo=True)
    antes = await sembrar(negocio_tiktok, cuenta=cuenta)
    await negocio_tiktok["quitar_familia"]()
    assert await _procesar(antes) == ("omitido", "modulo_desactivado")
    assert modelo.llamadas == []
    fila = await fetch_value("SELECT estado FROM tiktok_cuentas WHERE id=$1", cuenta["id"])
    assert fila == "activa"
    assert await fetch_value("SELECT agente_activo FROM tiktok_cuentas WHERE id=$1", cuenta["id"]) is True
    assert await fetch_value("SELECT count(*) FROM tiktok_comentarios WHERE tenant_id=$1", antes["tenant_id"]) == 1
    # Recupera la familia: el historial reaparece y lo omitido NO se responde retroactivamente.
    await negocio_tiktok["dar_familia"]()
    await tiktok_agente.barrer(AHORA + timedelta(hours=1))
    assert await estado_de(antes["decision_id"]) == ("omitido", "modulo_desactivado")
    assert cliente.llamadas_de("responder") == [] and modelo.llamadas == []
    assert await fetch_value("SELECT count(*) FROM tiktok_comentarios WHERE tenant_id=$1", antes["tenant_id"]) == 1
    nuevo = await sembrar(negocio_tiktok, cuenta=cuenta)
    assert await _procesar(nuevo) == ("publicada", None)  # lo que llega después sí


async def test_encender_el_interruptor_no_responde_a_comentarios_anteriores(negocio_tiktok, modelo, cliente):
    cuenta = await negocio_tiktok["crear_cuenta"](agente_activo=False)
    anterior = await sembrar(negocio_tiktok, cuenta=cuenta)
    assert await _procesar(anterior) == ("omitido", "agente_apagado")
    await tiktok_cuentas.cambiar_interruptor(anterior["tenant_id"], await _usuario(negocio_tiktok), True, AHORA)
    await tiktok_agente.barrer(AHORA + timedelta(hours=1))
    assert await estado_de(anterior["decision_id"]) == ("omitido", "agente_apagado")
    assert cliente.llamadas_de("responder") == [] and modelo.llamadas == []
    posterior = await sembrar(negocio_tiktok, cuenta=cuenta)
    assert await _procesar(posterior) == ("publicada", None)


async def test_apagado_no_corre_ni_cobra(negocio_tiktok, modelo, cliente):
    s = await sembrar(negocio_tiktok, agente_activo=False)
    await _procesar(s)
    assert await cobros(s["tenant_id"], s["comment_id"]) == 0 and await consumos(s["tenant_id"]) == 0


# ============================================================ sin efectos de chat (RF-19 CA10)
async def test_no_crea_filas_de_chat_ni_alertas_de_delegacion(negocio_tiktok, modelo, cliente):
    s = await sembrar(negocio_tiktok)
    tablas = ("users", "conversations", "messages", "alertas")

    async def conteos():
        return [await fetch_value(f"SELECT count(*) FROM {t} WHERE tenant_id = $1", s["tenant_id"]) for t in tablas]

    antes = await conteos()
    assert await _procesar(s) == ("publicada", None)
    assert await conteos() == antes


# ============================================================ NF10: logs sin contenido
async def test_los_logs_no_llevan_texto_del_comentario_ni_salida_del_modelo(negocio_tiktok, monkeypatch, cliente, caplog):
    instalar_modelo(monkeypatch, ModeloFalso(texto="SALIDA-SECRETA hola"))
    s = await sembrar(negocio_tiktok, texto="COMENTARIO-SECRETO ¿precio?")
    cliente.fallar_con("responder", "transitorio", 500, reglas.ENDPOINT_RESPONDER)
    with caplog.at_level(logging.DEBUG):
        await _procesar(s)
    assert "COMENTARIO-SECRETO" not in caplog.text and "SALIDA-SECRETA" not in caplog.text
