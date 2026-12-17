"""
Salud de la cuenta de TikTok y traducción de errores del proveedor
(spec 002, T2: RF-17 y RF-24; plan §10).

Toda llamada saliente a NeuroAPI pasa por `llamar`: registra el éxito o el fallo
de esa cuenta, marca `requiere_atencion` (con una única alerta por transición
NULL -> motivo) y clasifica un 401 repetido en varios negocios como
`clave_plataforma_invalida`. Aquí no se escribe nunca el cuerpo del proveedor ni
texto de comentarios: solo ids, endpoint, estado y motivo.

`llamar` vuelve a lanzar el `ErrorProveedor` (ya clasificado y, si procede,
escalado) para que cada llamador decida; `a_http` lo convierte a la respuesta del
portal con los mensajes de RF-17 (ningún fallo del proveedor es un 500).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from typing import Any, Awaitable, Mapping, Optional

from fastapi import HTTPException

import realtime
from config import settings
from services import tiktok_reglas as reglas
from services.tiktok_cliente import ErrorProveedor, SelectorNoConfigurado
from session import execute, fetch_one, transaccion

logger = logging.getLogger(__name__)

TIPO_ALERTA_CUENTA = "tiktok_cuenta_atencion"
TIPO_ALERTA_PLATAFORMA = "tiktok_clave_plataforma"
MOTIVOS_QUE_LIMPIA_UN_EXITO = ("autorizacion_revocada", "fallas_sostenidas")

TEXTOS_ALERTA: dict[str, tuple[str, str]] = {
    "autorizacion_revocada": (
        "Tu cuenta de TikTok necesita atención",
        "TikTok dejó de aceptar la conexión de tu cuenta de TikTok. Vuelve a vincularla desde Canales.",
    ),
    "fallas_sostenidas": (
        "Tu cuenta de TikTok necesita atención",
        "TikTok no responde de forma sostenida para tu cuenta de TikTok. Revisa su estado en Canales.",
    ),
    "webhook_no_registrado": (
        "Tu cuenta de TikTok necesita atención",
        "No se pudo registrar el aviso de comentarios nuevos de tu cuenta de TikTok. "
        "Reintenta el registro desde Canales.",
    ),
}

# clase -> (código, mensaje al portal, estado HTTP). Mensajes de RF-17.
_TRADUCCION: dict[str, tuple[str, str, int]] = {
    "solicitud": ("tiktok_solicitud_rechazada", "TikTok no aceptó la solicitud", 502),
    "autorizacion": ("tiktok_requiere_atencion", "La conexión con TikTok necesita atención", 409),
    "consulta_prohibida": ("tiktok_consulta_prohibida", "TikTok no permitió la consulta", 502),
    "recurso": (
        "tiktok_recurso_no_disponible",
        "TikTok no permite esa acción sobre este video o comentario "
        "(puede ser privado o haber sido borrado)",
        409,
    ),
    "limite": ("tiktok_limite", "TikTok pidió esperar unos segundos", 429),
    "transitorio": ("tiktok_no_responde", "TikTok no responde por ahora", 502),
    "dm_pendiente": ("tiktok_no_responde", "TikTok no responde por ahora", 502),
}


def a_http(error: Exception) -> HTTPException:
    """Traduce un fallo del proveedor a la respuesta del portal (RF-17, NF11)."""
    if isinstance(error, SelectorNoConfigurado):
        return HTTPException(
            status_code=503,
            detail={"codigo": "tiktok_no_configurado", "mensaje": "TikTok no está disponible por ahora"},
        )
    clase = getattr(error, "clase", "transitorio")
    if getattr(error, "clave_plataforma", False):
        return HTTPException(
            status_code=503,
            detail={"codigo": "tiktok_no_disponible", "mensaje": "TikTok no está disponible por ahora"},
        )
    codigo, mensaje, estado = _TRADUCCION.get(clase, _TRADUCCION["transitorio"])
    return HTTPException(status_code=estado, detail={"codigo": codigo, "mensaje": mensaje})


# ============================================================ marcar y limpiar


async def marcar_atencion(
    cuenta: Mapping[str, Any], motivo: str, por_401: bool, ahora: datetime
) -> bool:
    """
    Pasa la cuenta activa a `requiere_atencion` solo si no tenía ya un motivo.
    La alerta se emite únicamente si el UPDATE devolvió fila: ese es el candado
    atómico de «una sola vez mientras siga marcada» (RF-24 CA10). Nunca lanza.
    """
    try:
        fila = await fetch_one(
            """
            UPDATE tiktok_cuentas
               SET atencion_motivo = $2, atencion_en = $3, atencion_por_401 = $4
             WHERE id = $1 AND estado = 'activa' AND atencion_motivo IS NULL
         RETURNING id
            """,
            cuenta["id"], motivo, ahora, por_401,
        )
    except Exception:
        logger.exception("No se pudo marcar atención en la cuenta %s", cuenta.get("id"))
        return False
    if fila is None:
        return False
    titulo, mensaje = TEXTOS_ALERTA[motivo]
    try:
        await realtime.broadcast_alerta(
            cuenta["tenant_id"],
            TIPO_ALERTA_CUENTA,
            titulo,
            mensaje,
            {"cuenta_id": str(cuenta["id"]), "motivo": motivo},
            portal_user_id=None,
        )
    except Exception:
        logger.exception("No se pudo emitir la alerta de la cuenta %s", cuenta.get("id"))
    return True


async def limpiar_atencion(cuenta_id: Any, motivos: Optional[tuple[str, ...]] = None) -> bool:
    """Limpia `requiere_atencion` (todos los motivos o solo los dados). True si limpió algo."""
    fila = await fetch_one(
        """
        UPDATE tiktok_cuentas
           SET atencion_motivo = NULL, atencion_en = NULL, atencion_por_401 = false
         WHERE id = $1 AND atencion_motivo IS NOT NULL
           AND ($2::text[] IS NULL OR atencion_motivo = ANY($2::text[]))
     RETURNING id
        """,
        cuenta_id, list(motivos) if motivos else None,
    )
    return fila is not None


# ============================================================ 401 y clave de plataforma


async def _levantar_clasificacion() -> None:
    await execute(
        "UPDATE tiktok_plataforma_estado SET clave_invalida_desde = NULL "
        "WHERE id = 1 AND clave_invalida_desde IS NOT NULL"
    )


async def _clasificar_plataforma(conn, ahora: datetime, negocios: int, *, revertir: bool) -> bool:
    """
    Paso 3 de plan §10.3. Solo la primera clasificación (el UPDATE devuelve fila)
    revierte marcas y crea la alerta única de gerencia. True si fue la nueva.
    """
    nueva = await conn.fetchrow(
        "UPDATE tiktok_plataforma_estado SET clave_invalida_desde = $1 "
        "WHERE id = 1 AND clave_invalida_desde IS NULL RETURNING id",
        ahora,
    )
    if nueva is None:
        return False
    ventana = settings.TIKTOK_401_VENTANA_MINUTOS
    if revertir:
        await conn.execute(
            """
            UPDATE tiktok_cuentas
               SET atencion_motivo = NULL, atencion_en = NULL, atencion_por_401 = false
             WHERE atencion_motivo = 'autorizacion_revocada' AND atencion_por_401
               AND atencion_en >= $1
            """,
            ahora - timedelta(minutes=ventana),
        )
    await conn.execute(
        """
        INSERT INTO gerencia_alertas (tipo, tenant_id, titulo, detalle)
        VALUES ($1, NULL, $2, $3::jsonb)
        ON CONFLICT (tipo) WHERE tenant_id IS NULL AND revisada_en IS NULL DO NOTHING
        """,
        TIPO_ALERTA_PLATAFORMA,
        "La clave de TikTok de la plataforma parece inválida o revocada",
        json.dumps({"negocios": negocios, "ventana_min": ventana}),
    )
    return True


async def registrar_401(
    tenant_id: Any, cuenta: Optional[Mapping[str, Any]], ahora: datetime
) -> bool:
    """
    RF-24 CA15/CA16. True = el 401 se clasificó como `clave_plataforma_invalida`
    (la cuenta NO se marca); False = se marcó la cuenta como `autorizacion_revocada`.
    Un 401 en `/auth-url` (sin cuenta) cuenta como clave de plataforma directamente.
    """
    una_cuenta = settings.TIKTOK_UNA_CUENTA_POR_CLAVE is True
    async with transaccion() as conn:
        vigente = await conn.fetchval(
            "SELECT clave_invalida_desde IS NOT NULL FROM tiktok_plataforma_estado WHERE id = 1"
        )
        negocios = 0
        if cuenta is not None and tenant_id is not None:
            await conn.execute(
                "INSERT INTO tiktok_401_eventos (tenant_id, cuenta_id, creado_en) VALUES ($1, $2, $3)",
                tenant_id, cuenta["id"], ahora,
            )
            negocios = await conn.fetchval(
                "SELECT count(DISTINCT tenant_id) FROM tiktok_401_eventos WHERE creado_en > $1",
                ahora - timedelta(minutes=settings.TIKTOK_401_VENTANA_MINUTOS),
            )
        if cuenta is None:
            clave = True
        elif una_cuenta:
            clave = False
        else:
            clave = bool(vigente) or reglas.es_clave_plataforma(
                negocios, settings.TIKTOK_401_NEGOCIOS_PARA_PLATAFORMA, False
            )
        if clave:
            if not vigente:
                await _clasificar_plataforma(conn, ahora, negocios, revertir=True)
            return True
        if una_cuenta and not vigente:
            await _clasificar_plataforma(conn, ahora, negocios, revertir=False)
    await marcar_atencion(cuenta, "autorizacion_revocada", True, ahora)
    return False


# ============================================================ éxito y fallos


async def _registrar_exito(cuenta: Mapping[str, Any], endpoint: str) -> None:
    en_videos = endpoint == reglas.ENDPOINT_VIDEOS
    await execute(
        """
        UPDATE tiktok_cuentas
           SET fallos_consecutivos = 0,
               primer_fallo_en = NULL,
               fallos_403_videos = CASE WHEN $2 THEN 0 ELSE fallos_403_videos END,
               atencion_motivo = CASE WHEN atencion_motivo = ANY($3::text[]) THEN NULL ELSE atencion_motivo END,
               atencion_en = CASE WHEN atencion_motivo = ANY($3::text[]) THEN NULL ELSE atencion_en END,
               atencion_por_401 = CASE WHEN atencion_motivo = ANY($3::text[]) THEN false ELSE atencion_por_401 END
         WHERE id = $1
           AND (fallos_consecutivos <> 0 OR primer_fallo_en IS NOT NULL
                OR ($2 AND fallos_403_videos <> 0)
                OR atencion_motivo = ANY($3::text[]))
        """,
        cuenta["id"], en_videos, list(MOTIVOS_QUE_LIMPIA_UN_EXITO),
    )
    await _levantar_clasificacion()


async def _registrar_transitorio(cuenta: Mapping[str, Any], ahora: datetime) -> None:
    async with transaccion() as conn:
        fila = await conn.fetchrow(
            "SELECT fallos_consecutivos, primer_fallo_en FROM tiktok_cuentas WHERE id = $1 FOR UPDATE",
            cuenta["id"],
        )
        if fila is None:
            return
        n, primero, marcar = reglas.siguiente_contador_fallas(
            fila["fallos_consecutivos"], fila["primer_fallo_en"], ahora,
            settings.TIKTOK_FALLAS_PARA_ATENCION, settings.TIKTOK_VENTANA_FALLAS_MINUTOS,
        )
        await conn.execute(
            "UPDATE tiktok_cuentas SET fallos_consecutivos = $2, primer_fallo_en = $3 WHERE id = $1",
            cuenta["id"], n, primero,
        )
    if marcar:
        await marcar_atencion(cuenta, "fallas_sostenidas", False, ahora)


async def _registrar_403_videos(cuenta: Mapping[str, Any], ahora: datetime) -> bool:
    """Suma al contador de 403 en `/videos`; True si llegó a C21 y marcó la cuenta."""
    async with transaccion() as conn:
        n = await conn.fetchval(
            "SELECT fallos_403_videos FROM tiktok_cuentas WHERE id = $1 FOR UPDATE", cuenta["id"]
        )
        if n is None:
            return False
        n, marcar = reglas.siguiente_403_videos(n, False, settings.TIKTOK_403_VIDEOS_PARA_REVOCADA)
        await conn.execute("UPDATE tiktok_cuentas SET fallos_403_videos = $2 WHERE id = $1", cuenta["id"], n)
    if marcar:
        await marcar_atencion(cuenta, "autorizacion_revocada", False, ahora)
    return marcar


async def llamar(
    cuenta: Optional[Mapping[str, Any]],
    endpoint: str,
    coro: Awaitable[Any],
    ahora: datetime,
) -> Any:
    """
    Espera `coro` (una llamada al proveedor) y registra su resultado en la
    cuenta. Éxito = respuesta 2xx de un endpoint con selector. Los fallos se
    relanzan como `ErrorProveedor` ya clasificado; `SelectorNoConfigurado` pasa
    de largo sin contarse. Registrar la salud nunca rompe la llamada.
    """
    try:
        resultado = await coro
    except ErrorProveedor as error:
        try:
            await _registrar_fallo(cuenta, endpoint, error, ahora)
        except Exception:
            logger.exception("No se pudo registrar el fallo de TikTok (%s)", endpoint)
        raise
    if cuenta is not None and endpoint in reglas.ENDPOINTS_CON_SELECTOR:
        try:
            await _registrar_exito(cuenta, endpoint)
        except Exception:
            logger.exception("No se pudo registrar el éxito de TikTok (%s)", endpoint)
    return resultado


async def _registrar_fallo(
    cuenta: Optional[Mapping[str, Any]], endpoint: str, error: ErrorProveedor, ahora: datetime
) -> None:
    clase = error.clase
    if clase == "autorizacion":
        error.clave_plataforma = await registrar_401(
            cuenta["tenant_id"] if cuenta else None, cuenta, ahora
        )
    elif cuenta is None:
        return
    elif clase == "consulta_prohibida":
        if await _registrar_403_videos(cuenta, ahora):
            error.clase = "autorizacion"
    elif clase == "transitorio":
        await _registrar_transitorio(cuenta, ahora)
    # solicitud, recurso, limite, dm_pendiente: no cuentan (RF-24 CA4, RF-17 CA9)
