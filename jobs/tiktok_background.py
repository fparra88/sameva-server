"""
Jobs de background del canal TikTok (spec 002, T7).

Dos trabajos, registrados en el scheduler de jobs/alertas_background.py (un solo
AsyncIOScheduler por proceso):

  - cada C24 segundos (`job_barrido`): retoma, agota y publica las decisiones del
    agente que quedaron a medias (RF-18 CA9, CA15-CA20, RF-20 CA11). SOLO se registra
    con `TIKTOK_CANAL_HABILITADO` verdadero (RF-31 CA4): con el canal apagado las
    decisiones en vuelo quedan paradas hasta reactivarlo;
  - una vez al día a las 04:30 UTC (`job_retencion`): borra los comentarios con más de
    C11 días y las entregas con más de C12 (RF-30). Se registra SIEMPRE: la retención
    sigue funcionando aunque el canal esté apagado.

Ningún trabajo propaga un error: uno que falle no debe tumbar al scheduler ni a los
demás jobs. Los logs llevan solo conteos e ids, nunca texto de comentarios.
"""

import logging
from datetime import datetime, timezone

from services import tiktok_agente, tiktok_datos

log = logging.getLogger("operativai.jobs.tiktok")

JOB_ID_BARRIDO = "tiktok_barrido"
JOB_ID_RETENCION = "tiktok_retencion"

# Hora fija de la retención (UTC), lejos de las demás tareas diarias (resumen, 04:15 de números).
RETENCION_HORA_UTC = 4
RETENCION_MINUTO_UTC = 30


async def job_barrido() -> None:
    try:
        conteo = await tiktok_agente.barrer()
        if conteo:
            log.info("Barrido de TikTok: %s", conteo)
    except Exception:
        log.exception("Falló el barrido del agente de TikTok; se reintenta en la próxima pasada")


async def job_retencion() -> None:
    try:
        await tiktok_datos.aplicar_retencion(datetime.now(timezone.utc))
    except Exception:
        log.exception("Falló la retención de datos de TikTok; se reintenta mañana")
