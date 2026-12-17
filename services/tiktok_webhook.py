"""
Fase síncrona del webhook propio de TikTok (spec 002, T4; plan §8.3).

Todo ocurre en UNA transacción con un candado por cuenta: registrar la entrega
(idempotencia y conteo de ráfaga), guardar el comentario y crear la decisión del
agente. Cualquier excepción revierte todo, así el id de entrega queda libre para
el reintento de NeuroAPI (RF-10 CA6). El aviso en tiempo real y el lanzamiento
del agente ocurren DESPUÉS del `COMMIT` y su fallo no cambia nada (RF-10 CA7/CA8).

Nunca se registra texto de comentarios ni nombres: solo ids y conteos (NF10).
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from uuid import UUID

import asyncpg

import realtime
from config import settings
from services import tiktok_agente
from services import tiktok_reglas as reglas
from session import transaccion

log = logging.getLogger("operativai.tiktok.webhook")

VENTANA_RAFAGA_SEGUNDOS = 60


async def _guardar_entrega(
    conn: asyncpg.Connection, tenant_id: UUID, cuenta_id: UUID, delivery_id: Optional[str], ahora: datetime
) -> bool:
    """
    False = duplicado por id (la restricción única decide, no una consulta previa).
    Sin id o con id que no es UUID: fila mínima de conteo con `delivery_id` NULL.
    """
    if delivery_id is not None and reglas.es_uuid(delivery_id):
        fila = await conn.fetchrow(
            """
            INSERT INTO tiktok_entregas (tenant_id, cuenta_id, delivery_id, recibida_en)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (delivery_id) WHERE delivery_id IS NOT NULL DO NOTHING
            RETURNING id
            """,
            tenant_id, cuenta_id, uuid.UUID(delivery_id), ahora,
        )
        return fila is not None
    await conn.execute(
        "INSERT INTO tiktok_entregas (tenant_id, cuenta_id, delivery_id, recibida_en) VALUES ($1, $2, NULL, $3)",
        tenant_id, cuenta_id, ahora,
    )
    return True


async def _guardar_comentario(
    conn: asyncpg.Connection,
    tenant_id: UUID,
    cuenta_id: UUID,
    evento: reglas.EventoComentario,
    ahora: datetime,
) -> UUID:
    """
    Video (solo el id si no existe) y comentario. Si el comentario ya estaba por
    el refresco en vivo no se duplica: se actualizan solo los campos que trae el
    webhook y se conserva todo lo demás (RF-9 CA11).
    """
    await conn.execute(
        """
        INSERT INTO tiktok_videos (tenant_id, cuenta_id, video_id, visto_en)
        VALUES ($1, $2, $3, $4)
        ON CONFLICT (cuenta_id, video_id) DO NOTHING
        """,
        tenant_id, cuenta_id, evento.video_id, ahora,
    )
    return await conn.fetchval(
        """
        INSERT INTO tiktok_comentarios (
            tenant_id, cuenta_id, video_id, comment_id, parent_comment_id, texto,
            creado_tiktok, recibido_en, autor_open_id, autor_nombre
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
        ON CONFLICT (tenant_id, cuenta_id, comment_id) DO UPDATE SET
            texto = EXCLUDED.texto,
            parent_comment_id = COALESCE(EXCLUDED.parent_comment_id, tiktok_comentarios.parent_comment_id),
            autor_open_id = COALESCE(EXCLUDED.autor_open_id, tiktok_comentarios.autor_open_id),
            autor_nombre = COALESCE(EXCLUDED.autor_nombre, tiktok_comentarios.autor_nombre)
        RETURNING id
        """,
        tenant_id,
        cuenta_id,
        evento.video_id,
        evento.comment_id,
        evento.parent_comment_id,
        reglas.recortar_texto(evento.texto, settings.TIKTOK_COMENTARIO_MAX_CARACTERES_GUARDADOS),
        reglas.parsear_fecha(evento.create_time, ahora),
        ahora,
        evento.open_id,
        evento.display_name,
    )


async def _crear_decision(
    conn: asyncpg.Connection,
    tenant_id: UUID,
    cuenta_id: UUID,
    comentario_id: UUID,
    evento: reglas.EventoComentario,
    en_rafaga: bool,
    ahora: datetime,
) -> Optional[UUID]:
    """Sin fila devuelta = ya había decisión para (negocio, comentario): no es la primera entrega."""
    return await conn.fetchval(
        """
        INSERT INTO tiktok_decisiones (
            tenant_id, cuenta_id, comentario_id, video_id, comment_id,
            estado, en_rafaga, creada_en, actualizada_en
        )
        VALUES ($1, $2, $3, $4, $5, 'pendiente', $6, $7, $7)
        ON CONFLICT (tenant_id, comment_id) DO NOTHING
        RETURNING id
        """,
        tenant_id, cuenta_id, comentario_id, evento.video_id, evento.comment_id, en_rafaga, ahora,
    )


async def procesar_entrega(
    objeto: Any, delivery_id: Optional[str], ahora: Optional[datetime] = None
) -> None:
    """
    Procesa una entrega con firma ya validada. No devuelve nada: todo resultado
    «normal» (incluidas las entregas ignoradas y los duplicados) es un 200 sin
    datos; una excepción significa fallo interno (el router responde 503).
    """
    evento = reglas.parsear_evento(objeto)
    if isinstance(evento, reglas.Ignorado):
        log.info("Entrega de TikTok ignorada (%s)", evento.motivo)
        return

    decision_id: Optional[UUID] = None
    tenant_id: Optional[UUID] = None
    async with transaccion() as conn:
        cuenta = await conn.fetchrow(
            "SELECT id, tenant_id FROM tiktok_cuentas WHERE account_id = $1 AND estado = 'activa'",
            evento.account_id,
        )
        if cuenta is None:
            log.info("Entrega de TikTok de una cuenta sin vinculación activa")
            return
        tenant_id, cuenta_id = cuenta["tenant_id"], cuenta["id"]

        familias = await conn.fetchval("SELECT familias FROM limites_efectivos($1)", tenant_id)
        if "tiktok" not in (familias or ()):
            log.info("Entrega de TikTok de un negocio sin la familia (cuenta=%s)", cuenta_id)
            return

        # Serializa las entregas de UNA cuenta: el conteo de ráfaga es exacto
        # aunque haya varios procesos. La hora se toma ya con el candado, así el
        # orden de las horas es el de los commits.
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended('tiktok_entregas:' || $1::text, 0))",
            str(cuenta_id),
        )
        ahora = ahora or datetime.now(timezone.utc)

        if not await _guardar_entrega(conn, tenant_id, cuenta_id, delivery_id, ahora):
            log.info("Entrega de TikTok duplicada (delivery=%s)", delivery_id)
            return

        recientes = await conn.fetchval(
            "SELECT count(*) FROM tiktok_entregas WHERE cuenta_id = $1 AND recibida_en > $2",
            cuenta_id, ahora - timedelta(seconds=VENTANA_RAFAGA_SEGUNDOS),
        )
        en_rafaga = recientes > settings.TIKTOK_WEBHOOK_MAX_POR_MINUTO_CUENTA

        comentario_id = await _guardar_comentario(conn, tenant_id, cuenta_id, evento, ahora)
        decision_id = await _crear_decision(
            conn, tenant_id, cuenta_id, comentario_id, evento, en_rafaga, ahora
        )

    if decision_id is None:
        log.info("Entrega de TikTok repetida para un comentario ya recibido (comentario=%s)", evento.comment_id)
        return

    log.info(
        "Comentario de TikTok recibido (delivery=%s, cuenta=%s, video=%s, comentario=%s, en_rafaga=%s)",
        delivery_id, cuenta_id, evento.video_id, evento.comment_id, en_rafaga,
    )
    # Tras el COMMIT: ninguna de las dos cosas puede cambiar el 200 ni lo guardado.
    try:
        await realtime.emitir_tiktok(tenant_id, "tiktok_comentario_nuevo", evento.video_id, evento.comment_id)
    except Exception as e:
        log.error("No se pudo emitir el aviso de comentario nuevo (%s)", type(e).__name__)
    try:
        tiktok_agente.lanzar(decision_id)
    except Exception as e:
        log.error("No se pudo lanzar el agente (decision=%s, %s)", decision_id, type(e).__name__)
