"""
Agente de comentarios de TikTok (spec 002, T4 y T7; plan §11).

Una decisión (`tiktok_decisiones`) por comentario recorre la máquina de estados
de RF-18 CA14. `reglas.TRANSICIONES` es la ÚNICA fuente de qué cambios son
válidos y `transicionar` el único sitio que cambia de estado:

    pendiente -> en_curso -> cobrada -> publicada
         |           |          '-> fallido
         |           '-> omitido | fallido | pendiente (solo el barrido)
         '-> omitido | fallido

Orden normativo de `procesar` (RF-20 CA5): comprobaciones puras, reclamo
atómico, tope mensual, topes por hora (con reserva), saldo, modelo, consumo,
validación, persistir el texto, repetir la vigencia, cobro y publicación. Una
decisión `cobrada` jamás pasa a `omitido`: el crédito ya se cobró.

Nunca se registra texto de comentarios ni salida del modelo (NF10): solo ids.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional
from uuid import UUID

import asyncpg

import realtime
from config import settings
from services import creditos, limite_ia, tiktok_cliente, uso_ia
from services import tiktok_reglas as reglas
from services import tiktok_salud as salud
from services.acceso_pagos import acceso_pagos
from services.agente import comentarios as comentarios_agente
from services.pipeline import get_tenant_servicios
from services.tiktok_cliente import ErrorProveedor, SelectorNoConfigurado
from session import conexion, execute, fetch_all, fetch_one, fetch_value, transaccion

log = logging.getLogger("operativai.tiktok.agente")

# asyncio solo guarda una referencia débil a las tareas: una sin referencia
# fuerte puede recolectarse a media ejecución (mismo patrón que
# `agente_webhook._EN_CURSO`).
_EN_CURSO: set[asyncio.Task] = set()

HERRAMIENTA_COBRO = "tiktok_comentario"
EVENTO_ACTUALIZADO = "tiktok_comentario_actualizado"
VENTANA_TOPES = timedelta(minutes=60)
LOTE_BARRIDO = 50
CONCURRENCIA_BARRIDO = 5
# Columnas que `transicionar` admite como efecto colateral del cambio de estado.
_CAMPOS_TRANSICION = frozenset(
    {"reclamada_en", "cobrada_en", "texto_generado", "tope_reservado"}
)


class TransicionProhibida(Exception):
    """Error de programación: se intentó un cambio de estado que RF-18 CA14 no permite."""


def _ahora() -> datetime:
    return datetime.now(timezone.utc)


def _referencia_cobro(comment_id: str) -> str:
    return f"comentario:{comment_id}"


# ============================================================ transiciones


async def transicionar(
    conn: asyncpg.Connection,
    decision_id: UUID,
    desde: str,
    hacia: str,
    motivo: Optional[str] = None,
    *,
    ahora: datetime,
    sumar_reintento: bool = False,
    **campos: Any,
) -> bool:
    """
    `UPDATE ... WHERE estado = desde`: True si cambió, False si perdió la carrera
    (otro proceso ya movió la fila). Antes valida contra `TRANSICIONES` y lanza
    `TransicionProhibida` sin tocar la base.
    """
    if not reglas.transicion_permitida(desde, hacia, motivo):
        raise TransicionProhibida(f"{desde} -> {hacia} (motivo={motivo!r}) no está permitida")
    desconocidas = set(campos) - _CAMPOS_TRANSICION
    if desconocidas:
        raise ValueError(f"Campos no admitidos en una transición: {sorted(desconocidas)}")
    argumentos: list[Any] = [decision_id, hacia, motivo, ahora, desde]
    sets = ["estado = $2", "motivo = $3", "actualizada_en = $4"]
    if sumar_reintento:
        sets.append("reintentos_barrido = reintentos_barrido + 1")
    for columna, valor in campos.items():
        argumentos.append(valor)
        sets.append(f"{columna} = ${len(argumentos)}")
    fila = await conn.fetchrow(
        f"UPDATE tiktok_decisiones SET {', '.join(sets)} WHERE id = $1 AND estado = $5 RETURNING id",
        *argumentos,
    )
    return fila is not None


async def cerrar_pendientes(
    conn: asyncpg.Connection, tenant_id: UUID, cuenta_id: Any, motivo: str, ahora: datetime
) -> int:
    """
    Cierre ansioso SOLO de las decisiones `pendiente` (plan §11.9, D-F): pasan a
    `omitido` con `motivo`. `en_curso` se cierra en la comprobación previa al cobro
    y `cobrada` justo antes del envío: cerrarlas desde fuera abriría una ventana
    entre cobrar y marcar `cobrada` (un crédito cobrado con una decisión `omitido`).
    """
    if not reglas.transicion_permitida("pendiente", "omitido", motivo):
        raise ValueError(f"Motivo de omisión desconocido: {motivo!r}")
    filas = await conn.fetch(
        """
        UPDATE tiktok_decisiones SET estado = 'omitido', motivo = $3, actualizada_en = $4
         WHERE tenant_id = $1 AND cuenta_id = $2 AND estado = 'pendiente'
     RETURNING id
        """,
        tenant_id, cuenta_id, motivo, ahora,
    )
    return len(filas)


async def _cerrar(
    d: Mapping[str, Any], desde: str, hacia: str, motivo: Optional[str], ahora: datetime
) -> bool:
    """Cambia de estado una decisión (transición terminal o de omisión) y avisa en vivo."""
    async with conexion() as conn:
        ok = await transicionar(conn, d["id"], desde, hacia, motivo, ahora=ahora)
    if ok:
        await _emitir(d)
    return ok


async def _emitir(d: Mapping[str, Any]) -> None:
    """Aviso en tiempo real de una transición del agente; su fallo no afecta a nada."""
    try:
        await realtime.emitir_tiktok(d["tenant_id"], EVENTO_ACTUALIZADO, d["video_id"], d["comment_id"])
    except Exception as exc:  # noqa: BLE001
        log.warning("No se pudo emitir la actualización de la decisión %s (%s)", d["id"], type(exc).__name__)


# ============================================================ carga y comprobaciones puras

_SQL_CARGAR = """
    SELECT d.id, d.tenant_id, d.cuenta_id, d.comentario_id, d.video_id, d.comment_id, d.estado, d.motivo, d.en_rafaga,
           d.reintentos_barrido, d.texto_generado, d.cobrada_en, d.intentos_publicacion,
           d.envio_iniciado_en, d.actualizada_en,
           c.texto, c.parent_comment_id, c.autor_open_id, c.creado_tiktok, c.oculto_local, c.status_proveedor,
           cu.estado AS cuenta_estado, cu.atencion_motivo, cu.agente_activo, cu.account_id,
           v.titulo
      FROM tiktok_decisiones d
      JOIN tiktok_comentarios c ON c.id = d.comentario_id
      JOIN tiktok_cuentas cu ON cu.id = d.cuenta_id
      LEFT JOIN tiktok_videos v ON v.cuenta_id = d.cuenta_id AND v.video_id = d.video_id
     WHERE d.id = $1
"""


async def _cargar(decision_id: UUID) -> Optional[asyncpg.Record]:
    return await fetch_one(_SQL_CARGAR, decision_id)


async def _familia_activa(tenant_id: UUID) -> bool:
    familias = await fetch_value("SELECT familias FROM limites_efectivos($1)", tenant_id)
    return "tiktok" in (familias or ())


async def _con_acceso(tenant_id: UUID) -> bool:
    """Mismo criterio que `agente_ia_activo` en `on_mensaje_entrante`, sin tocar el embudo (RF-18 CA3)."""
    servicios = await get_tenant_servicios(tenant_id)
    acceso = await acceso_pagos(tenant_id)
    return bool(servicios.agente_ia_activo and acceso.permitido)


async def _motivo_omision(d: Mapping[str, Any], ahora: datetime) -> Optional[str]:
    """Las doce comprobaciones puras de RF-18 CA1, en su orden, con los datos de ahora."""
    contexto = reglas.ContextoDecision(
        familia_activa=await _familia_activa(d["tenant_id"]),
        cuenta_activa=d["cuenta_estado"] == "activa",
        atencion_motivo=d["atencion_motivo"],
        agente_activo=bool(d["agente_activo"]),
        en_rafaga=bool(d["en_rafaga"]),
        agente_disponible=bool(settings.AGENTE_EN_CODIGO) and bool(settings.ANTHROPIC_API_KEY),
        con_acceso=await _con_acceso(d["tenant_id"]),
        parent_comment_id=d["parent_comment_id"],
        autor_open_id=d["autor_open_id"],
        cuenta_account_id=d["account_id"],
        open_id_igual_account_id=settings.TIKTOK_OPEN_ID_IGUAL_ACCOUNT_ID is True,
        oculto=reglas.oculto(d["oculto_local"], d["status_proveedor"]),
        texto=d["texto"],
        creado_tiktok=d["creado_tiktok"],
    )
    return reglas.motivo_de_omision(contexto, ahora, settings.TIKTOK_AGENTE_MAX_ANTIGUEDAD_HORAS)


# ============================================================ topes


async def _tope_mensual_agotado(tenant_id: UUID) -> Optional[uso_ia.UsoIA]:
    """El uso del ciclo si el tope de llamadas de IA está agotado. Falla abierta (RF-21 CA4)."""
    try:
        uso = await uso_ia.uso_ciclo(tenant_id)
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "No se pudo consultar el uso de IA del negocio %s (%s); el agente corre",
            tenant_id, type(exc).__name__,
        )
        return None
    return uso if uso.agotado else None


async def _registrar_bloqueo_mensual(d: Mapping[str, Any], uso: uso_ia.UsoIA) -> None:
    """RF-21 CA3: `plan_limit_events` (solo ids) y la alerta única por ciclo del owner. Sin aviso público."""
    try:
        await execute(
            """
            INSERT INTO plan_limit_events (tenant_id, canal, usuario_id, mensaje_id, motivo)
            VALUES ($1, 'tiktok', NULL, $2, 'limite_llamadas_ia')
            """,
            d["tenant_id"], d["comment_id"],
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("No se pudo registrar el bloqueo por tope mensual (%s, %s)", d["id"], type(exc).__name__)
    await limite_ia.avisar_owner_una_vez(d["tenant_id"], uso, canal="tiktok")


async def reservar_topes(
    decision_id: UUID, tenant_id: UUID, video_id: str, ahora: datetime
) -> Optional[str]:
    """
    RF-21 CA5-CA9. Con el candado del negocio cuenta las decisiones de la última hora
    (excluida esta) y, si cabe, MARCA la reserva en la misma transacción; así k procesos
    simultáneos nunca superan C6/C7. Si no cabe, deja la decisión `omitido` con el motivo
    y lo devuelve. Cuentan las `en_curso` con reserva viva y toda decisión que llegó a
    `cobrada` (aunque terminara `publicada` o `fallido` después); una que se omite o falla
    antes del cobro deja de contar.
    """
    async with transaccion() as conn:
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1::text, 0))", f"tiktok_topes:{tenant_id}"
        )
        cuentas = await conn.fetchrow(
            """
            SELECT count(*) FILTER (WHERE video_id = $3) AS en_video, count(*) AS en_negocio
              FROM tiktok_decisiones
             WHERE tenant_id = $1 AND id <> $2 AND reclamada_en > $4
               AND ((estado = 'en_curso' AND tope_reservado) OR cobrada_en IS NOT NULL)
            """,
            tenant_id, decision_id, video_id, ahora - VENTANA_TOPES,
        )
        motivo = reglas.topes_por_hora(
            cuentas["en_video"], cuentas["en_negocio"],
            settings.TIKTOK_AGENTE_MAX_POR_VIDEO_HORA, settings.TIKTOK_AGENTE_MAX_POR_NEGOCIO_HORA,
        )
        if motivo is not None:
            await transicionar(conn, decision_id, "en_curso", "omitido", motivo, ahora=ahora)
        else:
            await conn.execute(
                "UPDATE tiktok_decisiones SET tope_reservado = true WHERE id = $1 AND estado = 'en_curso'",
                decision_id,
            )
    return motivo


# ============================================================ procesar


async def _reclamar(decision_id: UUID, ahora: datetime) -> bool:
    """`pendiente -> en_curso`, atómico: solo un proceso gana (RF-18 CA8)."""
    async with conexion() as conn:
        return await transicionar(
            conn, decision_id, "pendiente", "en_curso", None, ahora=ahora, reclamada_en=ahora
        )


async def procesar(decision_id: UUID, ahora: Optional[datetime] = None) -> None:
    """Decide y ejecuta una decisión pendiente (plan §11.4)."""
    ahora = ahora or _ahora()
    d = await _cargar(decision_id)
    if d is None or d["estado"] != "pendiente":
        return
    tenant_id, comment_id = d["tenant_id"], d["comment_id"]

    # Paso 0 (RF-20 CA11): si el libro ya tiene el cobro, es una retoma y NADA más se evalúa.
    if await creditos.existe_cobro(tenant_id, _referencia_cobro(comment_id)):
        if await _reclamar(decision_id, ahora):
            await _resolver_cobro_existente(decision_id, ahora, desde_barrido=False)
        return

    motivo = await _motivo_omision(d, ahora)
    if motivo is not None:
        await _cerrar(d, "pendiente", "omitido", motivo, ahora)
        return
    if not await _reclamar(decision_id, ahora):
        return

    uso = await _tope_mensual_agotado(tenant_id)
    if uso is not None:
        if await _cerrar(d, "en_curso", "omitido", "tope_mensual", ahora):
            await _registrar_bloqueo_mensual(d, uso)
        return

    motivo = await reservar_topes(decision_id, tenant_id, d["video_id"], ahora)
    if motivo is not None:
        await _emitir(d)
        return

    if await creditos.saldo_total(tenant_id) < 1:
        await _cerrar(d, "en_curso", "omitido", "sin_creditos", ahora)
        return

    try:
        generacion = await comentarios_agente.generar(tenant_id, d["texto"], d["titulo"], simulacion=False)
    except comentarios_agente.ModeloNoDisponible:
        await _cerrar(d, "en_curso", "fallido", "error_modelo", ahora)
        return
    # El consumo se registra siempre que se llamó al modelo; su fallo no impide seguir (CA7, CA8).
    await comentarios_agente.registrar_consumo(tenant_id, comment_id, generacion)

    razon = reglas.validar_salida(
        generacion.texto, generacion.prompt_negocio, settings.TIKTOK_RESPUESTA_MAX_CARACTERES
    )
    if razon is not None:
        log.info("Salida del modelo no válida para la decisión %s (%s)", decision_id, razon)
        await _cerrar(d, "en_curso", "omitido", "texto_no_valido", ahora)
        return
    texto = generacion.texto.strip()

    # El texto se persiste ANTES del cobro: una caída entre cobrar y `cobrada` se retoma con él.
    persistido = await fetch_value(
        "UPDATE tiktok_decisiones SET texto_generado = $2, actualizada_en = $3 "
        "WHERE id = $1 AND estado = 'en_curso' RETURNING id",
        decision_id, texto, ahora,
    )
    if persistido is None:
        return

    # La vigencia se repite justo antes de cobrar (RF-18 CA21b): sin cobro si ya no procede.
    vigente = await _cargar(decision_id)
    if vigente is None or vigente["estado"] != "en_curso":
        return
    motivo = await _motivo_omision(vigente, ahora)
    if motivo is not None:
        await _cerrar(d, "en_curso", "omitido", motivo, ahora)
        return

    cobro = await creditos.consumir_credito(tenant_id, HERRAMIENTA_COBRO, _referencia_cobro(comment_id))
    if not cobro.permitido:
        await _cerrar(d, "en_curso", "omitido", "sin_creditos", ahora)
        return

    async with conexion() as conn:
        ok = await transicionar(
            conn, decision_id, "en_curso", "cobrada", None, ahora=ahora, cobrada_en=ahora
        )
    if not ok:
        # El barrido la retomó mientras se generaba: la resolverá por el cobro existente.
        log.info("La decisión %s cambió de estado antes de marcarse cobrada", decision_id)
        return
    await publicar(decision_id, ahora)


async def _resolver_cobro_existente(decision_id: UUID, ahora: datetime, *, desde_barrido: bool) -> None:
    """
    RF-20 CA11, sobre una decisión `en_curso` cuyo cobro ya está en el libro: sin
    modelo, sin cobro nuevo y sin topes/saldo/validación/agotamiento. Con texto persistido
    pasa a `cobrada` y se publica; sin texto, `fallido`/`texto_perdido`. La antigüedad solo
    puede terminarla `fallido`/`publicacion_fallida` (RF-18 CA20, solo si lo inicia el barrido).
    """
    d = await _cargar(decision_id)
    if d is None or d["estado"] != "en_curso":
        return
    if not d["texto_generado"]:
        await _cerrar(d, "en_curso", "fallido", "texto_perdido", ahora)
        return
    async with conexion() as conn:
        ok = await transicionar(
            conn, decision_id, "en_curso", "cobrada", None, ahora=ahora, cobrada_en=ahora, tope_reservado=True
        )
    if ok:
        await publicar(decision_id, ahora, desde_barrido=desde_barrido, inmediato=True)


# ============================================================ publicar


def _id_registrable(valor: Any) -> bool:
    return isinstance(valor, str) and 1 <= len(valor) <= reglas.MAX_LARGO_ID


_SQL_ENVIO = """
    UPDATE tiktok_decisiones
       SET intentos_publicacion = intentos_publicacion + 1, envio_iniciado_en = $2, actualizada_en = $2
     WHERE id = $1 AND estado = 'cobrada'
       AND ( (intentos_publicacion = 0 AND envio_iniciado_en IS NULL AND ($4 OR cobrada_en < $3))
          OR (intentos_publicacion = 1 AND envio_iniciado_en < $3) )
 RETURNING intentos_publicacion
"""


async def publicar(
    decision_id: UUID, ahora: datetime, *, desde_barrido: bool = False, inmediato: bool = False
) -> str:
    """
    Publica el texto guardado de una decisión `cobrada` (plan §11.6). Devuelve
    `publicada`, `fallido`, `pendiente_de_reintento` (sigue `cobrada`) o `nada`.

    `desde_barrido` aplica la regla de antigüedad (RF-18 CA20) y exige que pase C23
    desde `cobrada_en`; `inmediato` salta esa espera (la retoma de RF-20 CA11 acaba de
    pasar a `cobrada` y debe publicarse ya). Todo envío empieza con la escritura
    condicional atómica de RF-18 CA16: sin fila afectada, este proceso NO envía.
    """
    d = await _cargar(decision_id)
    if d is None or d["estado"] != "cobrada":
        return "nada"

    # Vigencia justo antes del envío (RF-18 CA21c): con cuenta y familia se publica aunque se apagara el interruptor.
    if d["cuenta_estado"] != "activa" or not await _familia_activa(d["tenant_id"]):
        await _cerrar(d, "cobrada", "fallido", "cuenta_no_disponible", ahora)
        return "fallido"
    if desde_barrido and d["creado_tiktok"] < ahora - timedelta(hours=settings.TIKTOK_AGENTE_MAX_ANTIGUEDAD_HORAS):
        await _cerrar(d, "cobrada", "fallido", "publicacion_fallida", ahora)
        return "fallido"

    plazo = ahora - timedelta(seconds=settings.TIKTOK_PUBLICACION_REINTENTO_SEGUNDOS)
    intento = await fetch_value(_SQL_ENVIO, decision_id, ahora, plazo, (not desde_barrido) or inmediato)
    if intento is None:
        return "nada"

    cuenta = {"id": d["cuenta_id"], "tenant_id": d["tenant_id"]}
    clase: Optional[str] = None
    publicada = None
    try:
        cliente = tiktok_cliente.obtener_cliente()
        publicada = await salud.llamar(
            cuenta,
            reglas.ENDPOINT_RESPONDER,
            cliente.responder(d["account_id"], d["video_id"], d["comment_id"], d["texto_generado"]),
            ahora,
        )
    except ErrorProveedor as error:
        clase = error.clase
    except SelectorNoConfigurado:
        clase = "transitorio"
    except Exception as exc:  # noqa: BLE001
        log.warning("Fallo inesperado al publicar la decisión %s (%s)", decision_id, type(exc).__name__)
        clase = "transitorio"

    if clase is None:
        reply_id = getattr(publicada, "comment_id", None)
        async with transaccion() as conn:
            if _id_registrable(reply_id):
                await conn.execute(
                    """
                    INSERT INTO tiktok_respuestas (
                        tenant_id, cuenta_id, comentario_id, reply_comment_id, texto, origen, portal_user_id, creada_en
                    )
                    VALUES ($1, $2, $3, $4, $5, 'agente', NULL, $6)
                    ON CONFLICT (tenant_id, cuenta_id, reply_comment_id) DO NOTHING
                    """,
                    d["tenant_id"], d["cuenta_id"], d["comentario_id"], reply_id, d["texto_generado"], ahora,
                )
            else:
                log.warning("Respuesta del agente publicada sin id registrable (decisión %s)", decision_id)
            await transicionar(conn, decision_id, "cobrada", "publicada", None, ahora=ahora)
        await _emitir(d)
        return "publicada"

    # 400, 401, 403: reintentar no cambiaría nada. Transitorio/429: se espera al barrido,
    # salvo que fuera el segundo envío (RF-18 CA11, CA17). El crédito NO se reembolsa.
    definitivo = clase in ("solicitud", "autorizacion", "recurso", "consulta_prohibida")
    if definitivo or intento >= 2:
        await _cerrar(d, "cobrada", "fallido", "publicacion_fallida", ahora)
        return "fallido"
    return "pendiente_de_reintento"


# ============================================================ barrido (RF-18 CA9, CA15-CA20)

_SQL_BARRIDO_EN_VUELO = """
    SELECT * FROM (
        SELECT d.id, d.estado, d.actualizada_en, d.reintentos_barrido, d.texto_generado,
               d.intentos_publicacion, d.envio_iniciado_en, d.cobrada_en, c.creado_tiktok,
               EXISTS (SELECT 1 FROM credit_transactions ct
                        WHERE ct.tenant_id = d.tenant_id AND ct.tipo = 'gasto'
                          AND ct.referencia = 'comentario:' || d.comment_id) AS cobro_existente
          FROM tiktok_decisiones d
          JOIN tiktok_comentarios c ON c.id = d.comentario_id
         WHERE d.estado IN ('pendiente', 'en_curso')
    ) x
     WHERE x.actualizada_en < $1 OR (x.estado = 'en_curso' AND x.cobro_existente)
     ORDER BY x.actualizada_en
     LIMIT $2
"""

_SQL_BARRIDO_COBRADAS = """
    SELECT d.id, d.estado, d.actualizada_en, d.reintentos_barrido, d.texto_generado,
           d.intentos_publicacion, d.envio_iniciado_en, d.cobrada_en, c.creado_tiktok,
           false AS cobro_existente
      FROM tiktok_decisiones d
      JOIN tiktok_comentarios c ON c.id = d.comentario_id
     WHERE d.estado = 'cobrada'
       AND ((d.envio_iniciado_en IS NULL AND d.cobrada_en < $1) OR d.envio_iniciado_en < $1)
     ORDER BY d.cobrada_en
     LIMIT $2
"""


async def _actuar(accion: str, fila: Mapping[str, Any], ahora: datetime) -> None:
    decision_id = fila["id"]
    if accion == "retomar":
        if fila["estado"] == "pendiente":
            retomada = await fetch_value(
                "UPDATE tiktok_decisiones SET reintentos_barrido = reintentos_barrido + 1, actualizada_en = $2 "
                "WHERE id = $1 AND estado = 'pendiente' AND actualizada_en = $3 RETURNING id",
                decision_id, ahora, fila["actualizada_en"],
            )
            ok = retomada is not None
        else:
            async with conexion() as conn:
                ok = await transicionar(
                    conn, decision_id, "en_curso", "pendiente", None, ahora=ahora,
                    sumar_reintento=True, tope_reservado=False,
                )
        if ok:
            await procesar(decision_id, ahora)
    elif accion == "agotar":
        d = await _cargar(decision_id)
        if d is not None:
            await _cerrar(d, fila["estado"], "fallido", "reintentos_agotados", ahora)
    elif accion == "resolver_cobro_existente":
        await _resolver_cobro_existente(decision_id, ahora, desde_barrido=True)
    elif accion in ("publicar_primero", "reintentar_publicacion"):
        await publicar(decision_id, ahora, desde_barrido=True)
    elif accion in ("fallar_publicacion", "fallar_por_antiguedad"):
        d = await _cargar(decision_id)
        if d is not None:
            await _cerrar(d, "cobrada", "fallido", "publicacion_fallida", ahora)


async def barrer(ahora: Optional[datetime] = None) -> dict[str, int]:
    """
    Una pasada del barrido: retoma o agota lo vencido, resuelve cobros huérfanos y
    publica o da por fallido lo `cobrada`. `accion_de_barrido` decide para cada fila;
    cada acción es un CAS, así que varios barridos a la vez no duplican nada. Devuelve
    cuántas acciones se intentaron por tipo (solo conteos).
    """
    ahora = ahora or _ahora()
    cfg = reglas.ConfigBarrido(
        c8_horas=settings.TIKTOK_AGENTE_MAX_ANTIGUEDAD_HORAS,
        c14=settings.TIKTOK_AGENTE_REINTENTOS,
        c15_minutos=settings.TIKTOK_AGENTE_ESPERA_BARRIDO_MINUTOS,
        c23_segundos=settings.TIKTOK_PUBLICACION_REINTENTO_SEGUNDOS,
    )
    en_vuelo = await fetch_all(
        _SQL_BARRIDO_EN_VUELO, ahora - timedelta(minutes=cfg.c15_minutos), LOTE_BARRIDO
    )
    cobradas = await fetch_all(
        _SQL_BARRIDO_COBRADAS, ahora - timedelta(seconds=cfg.c23_segundos), LOTE_BARRIDO
    )
    pendientes: list[tuple[str, asyncpg.Record]] = []
    conteo: dict[str, int] = {}
    for fila in [*en_vuelo, *cobradas]:
        accion = reglas.accion_de_barrido(
            reglas.FilaDecision(
                estado=fila["estado"],
                actualizada_en=fila["actualizada_en"],
                reintentos_barrido=fila["reintentos_barrido"],
                cobro_existente=fila["cobro_existente"],
                texto_generado=fila["texto_generado"],
                intentos_publicacion=fila["intentos_publicacion"],
                envio_iniciado_en=fila["envio_iniciado_en"],
                cobrada_en=fila["cobrada_en"],
                creado_tiktok=fila["creado_tiktok"],
            ),
            ahora,
            cfg,
        )
        if accion != "nada":
            pendientes.append((accion, fila))
            conteo[accion] = conteo.get(accion, 0) + 1

    cupo = asyncio.Semaphore(CONCURRENCIA_BARRIDO)

    async def _una(accion: str, fila: asyncpg.Record) -> None:
        async with cupo:
            try:
                await _actuar(accion, fila, ahora)
            except Exception:
                # Una fila rota no debe frenar al resto; se reintenta en la próxima pasada.
                log.exception("Falló el barrido de la decisión %s (%s)", fila["id"], accion)

    await asyncio.gather(*(_una(accion, fila) for accion, fila in pendientes))
    return conteo


# ============================================================ lanzar (webhook)


async def _ejecutar(decision_id: UUID) -> None:
    # Un fallo se registra (solo el id) y nunca vuelve a NeuroAPI ni libera el
    # id de entrega: la fase síncrona ya terminó y respondió 200.
    try:
        await procesar(decision_id)
    except Exception:
        log.exception("Falló el procesamiento de la decisión de TikTok %s", decision_id)


def lanzar(decision_id: UUID) -> None:
    """Arranca `procesar` como tarea suelta; la respuesta del webhook no la espera."""
    tarea = asyncio.create_task(_ejecutar(decision_id))
    _EN_CURSO.add(tarea)
    tarea.add_done_callback(_EN_CURSO.discard)
