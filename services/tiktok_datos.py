"""
Datos de TikTok del negocio: borrado a petición (spec 002, T3: RF-32) y
retención automática (T7: RF-30).

Borra todo lo de terceros del negocio (comentarios con su moderación,
respuestas, decisiones del agente, entregas, videos en caché y sesiones de
vinculación) y deja una constancia con SOLO conteos. Conserva lo que es
contabilidad o evidencia del negocio: las cuentas inactivas (identificador,
nombre visible, estado y fechas), la bitácora del interruptor del agente, las
alertas `tiktok_cuenta_atencion`, los `plan_limit_events` de TikTok, los
créditos cobrados y `tenant_token_usage`. Con una cuenta activa no se borra nada.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from fastapi import HTTPException

from config import settings
from deps import UsuarioActual
from session import transaccion

log = logging.getLogger("operativai.tiktok.datos")

# Los eventos de 401 solo sirven para clasificar la clave de plataforma (ventana de
# minutos); a las 24 h se purgan por higiene (plan §19, observación 11).
HORAS_EVENTOS_401 = 24

# Orden de borrado (de los hijos a los padres) y nombre del conteo en la constancia.
_TABLAS: tuple[tuple[str, str], ...] = (
    ("respuestas", "tiktok_respuestas"),
    ("decisiones", "tiktok_decisiones"),
    ("comentarios", "tiktok_comentarios"),
    ("entregas", "tiktok_entregas"),
    ("videos", "tiktok_videos"),
    ("sesiones", "tiktok_sesiones"),
)


def _error_cuenta_activa() -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={
            "codigo": "tiktok_cuenta_activa",
            "mensaje": "Desconecta tu cuenta de TikTok antes de borrar sus datos.",
        },
    )


async def borrar(tenant_id: UUID, usuario: UsuarioActual, ahora: datetime) -> dict[str, Any]:
    """
    409 `tiktok_cuenta_activa` si hay cuenta activa (no borra nada). Sin datos
    que borrar responde sin efecto y sin constancia nueva (RF-32 CA5). Todo se
    filtra por el negocio autenticado (CA7).
    """
    async with transaccion() as conn:
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1::text))", str(tenant_id))
        activa = await conn.fetchval(
            "SELECT 1 FROM tiktok_cuentas WHERE tenant_id = $1 AND estado = 'activa'", tenant_id
        )
        if activa:
            raise _error_cuenta_activa()

        conteos: dict[str, int] = {}
        for nombre, tabla in _TABLAS:
            conteos[nombre] = await conn.fetchval(
                f"WITH borradas AS (DELETE FROM {tabla} WHERE tenant_id = $1 RETURNING 1) "
                "SELECT count(*) FROM borradas",
                tenant_id,
            )
        hubo_datos = any(conteos.values())
        if hubo_datos:
            await conn.execute(
                """
                INSERT INTO tiktok_borrados (tenant_id, portal_user_id, conteos, creado_en)
                VALUES ($1, $2, $3::jsonb, $4)
                """,
                tenant_id, usuario.id, json.dumps(conteos), ahora,
            )
    return {"borrado": hubo_datos, "conteos": conteos}


async def aplicar_retencion(ahora: datetime) -> dict[str, int]:
    """
    RF-30 CA1/CA2. Borra los comentarios con más de C11 días (por cascada, sus
    respuestas y decisiones) y las entregas con más de C12 días; además purga los
    eventos de 401 de más de 24 h. NO toca videos, cuentas ni sesiones. Aplica a todos
    los negocios por igual: la antigüedad es la única regla. Devuelve solo conteos.
    """
    async with transaccion() as conn:
        comentarios = await conn.fetchval(
            "WITH borradas AS (DELETE FROM tiktok_comentarios WHERE recibido_en < $1 RETURNING 1) "
            "SELECT count(*) FROM borradas",
            ahora - timedelta(days=settings.TIKTOK_RETENCION_COMENTARIOS_DIAS),
        )
        entregas = await conn.fetchval(
            "WITH borradas AS (DELETE FROM tiktok_entregas WHERE recibida_en < $1 RETURNING 1) "
            "SELECT count(*) FROM borradas",
            ahora - timedelta(days=settings.TIKTOK_RETENCION_ENTREGAS_DIAS),
        )
        eventos_401 = await conn.fetchval(
            "WITH borradas AS (DELETE FROM tiktok_401_eventos WHERE creado_en < $1 RETURNING 1) "
            "SELECT count(*) FROM borradas",
            ahora - timedelta(hours=HORAS_EVENTOS_401),
        )
    resultado = {"comentarios": comentarios, "entregas": entregas, "eventos_401": eventos_401}
    log.info("Retención de TikTok aplicada: %s", resultado)
    return resultado
