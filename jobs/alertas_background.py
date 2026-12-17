"""
Job de background: alerta cuando un lead lleva mucho tiempo sin moverse.

No hay tabla de jobs ni cola aparte: es un único AsyncIOScheduler
(APScheduler) que vive dentro del mismo proceso de uvicorn, arrancado y
parado desde el lifespan de main.py. Alcanza para una sola instancia; si el
backend llega a correr en más de un worker/proceso a la vez, cada uno
dispararía su propia revisión en paralelo — el candado de duplicados por
alerta evita que eso duplique alertas, pero no evita el trabajo repetido de
recorrer la tabla dos veces. Ese es el momento de sacar esto del proceso web
(un cron aparte, o un job de verdad en algo como Celery).
"""

import logging
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from config import settings
from deps import ROLES_GERENCIA
from jobs.pagos_background import job_pausar_suscripciones_vencidas
from jobs.pagos_background import JOB_ID as JOB_ID_PAGOS
from jobs.gerencia_background import JOB_ID as JOB_ID_CONSUMO
from jobs.gerencia_background import job_consumo_anomalo
from jobs.numeros_background import JOB_ID_INTENTOS as JOB_ID_NUMEROS_INTENTOS
from jobs.numeros_background import JOB_ID_REEVALUACION as JOB_ID_NUMEROS_REEVALUACION
from jobs.numeros_background import JOB_ID_RETENCION as JOB_ID_NUMEROS_RETENCION
from jobs.numeros_background import (
    job_limpiar_intentos,
    job_numeros_reevaluacion,
    job_retencion_ocultas,
)
from jobs.perfil_background import JOB_ID as JOB_ID_PERFIL
from jobs.perfil_background import job_recordatorio_perfil
from jobs.recordatorios_cita_background import JOB_ID as JOB_ID_RECORDATORIOS_CITA
from jobs.recordatorios_cita_background import job_recordatorios_cita
from jobs.reservas_background import JOB_ID as JOB_ID_RESERVAS
from jobs.reservas_background import job_reservas_vencidas
from jobs.tareas_background import JOB_ID as JOB_ID_TAREAS
from jobs.tareas_background import job_tareas_vencidas
from jobs.tiktok_background import (
    JOB_ID_BARRIDO as JOB_ID_TIKTOK_BARRIDO,
    JOB_ID_RETENCION as JOB_ID_TIKTOK_RETENCION,
    RETENCION_HORA_UTC as TIKTOK_RETENCION_HORA_UTC,
    RETENCION_MINUTO_UTC as TIKTOK_RETENCION_MINUTO_UTC,
    job_barrido as job_tiktok_barrido,
    job_retencion as job_tiktok_retencion,
)
from realtime import broadcast_alerta
from services.correo import ErrorEnvioCorreo, enviar_resumen_alertas
from services.pipeline_estados import ESTADOS_CERRADOS
from services.preferencias_correo import RESUMEN_DIARIO, sql_no_apagada
from session import fetch_all, fetch_value

log = logging.getLogger("operativai.jobs.alertas")

JOB_ID = "alertas_sin_actividad"
JOB_ID_RESUMEN = "resumen_diario_alertas"

# Una alerta por lead cada 24h como máximo, sin importar cada cuánto corre
# el job: correrlo seguido sirve para detectar pronto el cruce del umbral de
# `ALERTA_SIN_ACTIVIDAD_DIAS`, no para insistir con el mismo lead cada hora.
_VENTANA_DEDUP_HORAS = 24

# Mismo tratamiento del "null" literal y mismo fallback nombre/handle que
# _NOMBRE_CLIENTE/_HANDLE_CLIENTE en routers/vendedores.py: n8n interpola
# undefined como esa cadena al insertar en `users`. `client_pipeline` no
# guarda el nombre del cliente — sale de `users` igual que en el resto del
# módulo de vendedores.
_SELECT_INACTIVOS = """
    SELECT
        cp.tenant_id,
        cp.user_id,
        NULLIF(NULLIF(TRIM(u.display_name), ''), 'null') AS cliente_nombre,
        COALESCE(
            NULLIF(NULLIF(TRIM(u.whatsapp_id), ''), 'null'),
            NULLIF(NULLIF(TRIM(u.instagram_id), ''), 'null'),
            NULLIF(NULLIF(TRIM(u.facebook_id), ''), 'null')
        ) AS cliente_handle,
        cp.vendedor_id,
        v.nombre AS vendedor_nombre,
        cp.actualizado_en
    FROM client_pipeline cp
    JOIN users u ON u.id = cp.user_id
    LEFT JOIN vendedores v ON v.id = cp.vendedor_id
    WHERE cp.estado <> ALL($1::text[])
      AND cp.actualizado_en < $2
    ORDER BY cp.actualizado_en ASC
"""

_YA_AVISADO = """
    SELECT id FROM alertas
    WHERE tenant_id = $1
      AND tipo = 'sin_actividad'
      AND datos->>'cliente_id' = $2
      AND creado_en > NOW() - make_interval(hours => $3)
    LIMIT 1
"""


async def job_detectar_sin_actividad() -> None:
    """
    Una pasada sobre todos los tenants. La llama el scheduler; no hay
    endpoint HTTP para esto porque no hace falta pedirlo a mano — si algún
    día hace falta un botón de "revisar ahora", es un one-liner en un router
    que llame a esta misma función.
    """
    limite = datetime.now(timezone.utc) - timedelta(days=settings.ALERTA_SIN_ACTIVIDAD_DIAS)

    inactivos = await fetch_all(_SELECT_INACTIVOS, list(ESTADOS_CERRADOS), limite)
    if not inactivos:
        return

    disparadas = 0
    for lead in inactivos:
        ya_avisado = await fetch_value(
            _YA_AVISADO,
            lead["tenant_id"],
            str(lead["user_id"]),
            _VENTANA_DEDUP_HORAS,
        )
        if ya_avisado is not None:
            continue

        nombre = lead["cliente_nombre"] or lead["cliente_handle"] or "Cliente sin nombre"
        # Real, no el fijo `7` del umbral: dos leads que cruzaron el límite
        # en corridas distintas llevan tiempos distintos de verdad.
        dias_inactivo = (datetime.now(timezone.utc) - lead["actualizado_en"]).days

        await broadcast_alerta(
            lead["tenant_id"],
            tipo="sin_actividad",
            titulo="⚠️ Lead sin actividad",
            mensaje=(
                f"{nombre} (a cargo de {lead['vendedor_nombre']}) "
                f"lleva {dias_inactivo} días sin movimiento"
                if lead["vendedor_nombre"]
                else f"{nombre} lleva {dias_inactivo} días sin movimiento y sin vendedor asignado"
            ),
            datos={
                "cliente_id": str(lead["user_id"]),
                "cliente_nombre": nombre,
                "vendedor_id": str(lead["vendedor_id"]) if lead["vendedor_id"] else None,
                "vendedor_nombre": lead["vendedor_nombre"],
                "dias_inactivo": dias_inactivo,
                "ultima_actualizacion": lead["actualizado_en"].isoformat(),
            },
        )
        disparadas += 1

    log.info(
        "Revisión de inactividad: %s leads sin movimiento, %s alertas nuevas",
        len(inactivos),
        disparadas,
    )


_SELECT_NO_LEIDAS = """
    SELECT a.tenant_id, t.name AS tenant_nombre, a.titulo
    FROM alertas a
    JOIN tenants t ON t.id = a.tenant_id
    WHERE a.leido = false
      -- Las personales (recordatorio de perfil) ya mandan su propio correo
      -- a su dueño; no son asunto del resumen del negocio.
      AND a.portal_user_id IS NULL
    ORDER BY a.tenant_id, a.creado_en DESC
"""

# Mismo query que _emails_gerencia en routers/alertas.py: se duplica en vez
# de importar un helper privado de otro módulo por cuatro líneas de SQL.
_SELECT_EMAILS_GERENCIA = f"""
    SELECT email FROM portal_users
    WHERE tenant_id = $1 AND role = ANY($2::text[]) AND is_active = true
    {sql_no_apagada("portal_users", 3)}
"""


async def job_resumen_diario_alertas() -> None:
    """
    Una vez al día (RESUMEN_ALERTAS_HORA_UTC), un correo por gerencia con
    todo lo que ese tenant sigue teniendo sin leer. No hay dedupe entre
    corridas como en job_detectar_sin_actividad: corre una sola vez por día
    a hora fija, no hace falta.
    """
    filas = await fetch_all(_SELECT_NO_LEIDAS)
    if not filas:
        return

    por_tenant: dict[str, dict] = {}
    for fila in filas:
        grupo = por_tenant.setdefault(
            fila["tenant_id"], {"nombre": fila["tenant_nombre"], "alertas": []}
        )
        grupo["alertas"].append({"titulo": fila["titulo"]})

    correos_enviados = 0
    for tenant_id, info in por_tenant.items():
        emails = await fetch_all(
            _SELECT_EMAILS_GERENCIA, tenant_id, list(ROLES_GERENCIA), RESUMEN_DIARIO
        )
        for fila_email in emails:
            try:
                await enviar_resumen_alertas(
                    fila_email["email"], info["nombre"], info["alertas"]
                )
                correos_enviados += 1
            except ErrorEnvioCorreo:
                log.error(
                    "No se pudo mandar el resumen diario a %s (tenant=%s)",
                    fila_email["email"],
                    tenant_id,
                )

    log.info(
        "Resumen diario de alertas: %s tenants con pendientes, %s correos enviados",
        len(por_tenant),
        correos_enviados,
    )


def iniciar_scheduler() -> AsyncIOScheduler:
    """Arranca el scheduler. Se llama una sola vez, desde el lifespan de main.py."""
    scheduler = AsyncIOScheduler(timezone="UTC")
    scheduler.add_job(
        job_detectar_sin_actividad,
        "interval",
        hours=settings.ALERTA_SIN_ACTIVIDAD_INTERVALO_HORAS,
        id=JOB_ID,
        name="Detectar leads sin actividad",
        # Si una corrida se alarga (tenant con mucho volumen), la próxima
        # espera en vez de apilarse encima.
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        job_resumen_diario_alertas,
        CronTrigger(hour=settings.RESUMEN_ALERTAS_HORA_UTC, minute=0),
        id=JOB_ID_RESUMEN,
        name="Resumen diario de alertas por correo",
        max_instances=1,
        coalesce=True,
    )
    # No es un job "de alertas", pero es el único scheduler que corre en el
    # proceso: se registra acá en vez de abrir un AsyncIOScheduler aparte
    # solo para una tarea.
    scheduler.add_job(
        job_pausar_suscripciones_vencidas,
        "interval",
        hours=settings.SUSCRIPCION_REVISION_INTERVALO_HORAS,
        id=JOB_ID_PAGOS,
        name="Pausar suscripciones vencidas",
        max_instances=1,
        coalesce=True,
    )
    # Consumo anómalo de IA, para el equipo de plataforma. Mismo motivo que
    # el de pagos para vivir en este scheduler.
    scheduler.add_job(
        job_consumo_anomalo,
        "interval",
        hours=settings.CONSUMO_ANOMALO_INTERVALO_HORAS,
        id=JOB_ID_CONSUMO,
        name="Detectar consumo anómalo de IA",
        max_instances=1,
        coalesce=True,
    )
    # Recordatorio diario de perfil incompleto (jobs/perfil_background.py).
    # Corre cada hora, pero a cada usuario le toca como mucho uno por día.
    scheduler.add_job(
        job_recordatorio_perfil,
        "interval",
        hours=settings.PERFIL_RECORDATORIO_INTERVALO_HORAS,
        id=JOB_ID_PERFIL,
        name="Recordatorio de perfil incompleto",
        max_instances=1,
        coalesce=True,
    )
    # Citas confirmadas que ya pasaron -> 'no_asistio' (jobs/reservas_background.py).
    scheduler.add_job(
        job_reservas_vencidas,
        "interval",
        minutes=settings.RESERVAS_VENCIDAS_INTERVALO_MINUTOS,
        id=JOB_ID_RESERVAS,
        name="Dar por no asistidas las citas vencidas",
        max_instances=1,
        coalesce=True,
    )
    # Recordatorio de cita por WhatsApp 5 h antes (jobs/recordatorios_cita_background.py).
    # La no duplicación la garantiza la unicidad en BD, no este scheduler.
    scheduler.add_job(
        job_recordatorios_cita,
        "interval",
        minutes=settings.AVISOS_CITA_REVISION_MINUTOS,
        id=JOB_ID_RECORDATORIOS_CITA,
        name="Recordatorio de cita por WhatsApp",
        max_instances=1,
        coalesce=True,
    )
    # Tareas de seguimiento pendientes cuya fecha pasó -> 'vencida'
    # (jobs/tareas_background.py).
    scheduler.add_job(
        job_tareas_vencidas,
        "interval",
        minutes=settings.TAREAS_VENCIDAS_INTERVALO_MINUTOS,
        id=JOB_ID_TAREAS,
        name="Marcar vencidas las tareas de seguimiento",
        max_instances=1,
        coalesce=True,
    )
    # Varios números de WhatsApp (spec 005a, jobs/numeros_background.py): cola de
    # reevaluación del cupo y suscripciones vencidas (la primera pasada lanza el
    # despliegue de una sola vez), limpieza de intentos y retención de 12 meses.
    scheduler.add_job(
        job_numeros_reevaluacion,
        "interval",
        minutes=settings.NUMEROS_REEVALUACION_INTERVALO_MINUTOS,
        id=JOB_ID_NUMEROS_REEVALUACION,
        name="Reevaluar el cupo de números de WhatsApp",
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        job_limpiar_intentos,
        "interval",
        hours=1,
        id=JOB_ID_NUMEROS_INTENTOS,
        name="Limpiar intentos de alta ajena de números",
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        job_retencion_ocultas,
        CronTrigger(hour=settings.NUMEROS_RETENCION_HORA_UTC, minute=15),
        id=JOB_ID_NUMEROS_RETENCION,
        name="Retención de 12 meses de conversaciones ocultas",
        max_instances=1,
        coalesce=True,
    )
    # Canal TikTok (spec 002, jobs/tiktok_background.py). La retención corre siempre; el
    # barrido del agente solo con el canal habilitado (RF-31 CA4): apagado, las decisiones
    # en vuelo quedan paradas. Cambiar TIKTOK_CANAL_HABILITADO exige reiniciar el proceso.
    scheduler.add_job(
        job_tiktok_retencion,
        CronTrigger(hour=TIKTOK_RETENCION_HORA_UTC, minute=TIKTOK_RETENCION_MINUTO_UTC, timezone="UTC"),
        id=JOB_ID_TIKTOK_RETENCION,
        name="Retención de datos de TikTok",
        max_instances=1,
        coalesce=True,
    )
    if settings.TIKTOK_CANAL_HABILITADO is True:
        scheduler.add_job(
            job_tiktok_barrido,
            "interval",
            seconds=settings.TIKTOK_BARRIDO_SEGUNDOS,
            id=JOB_ID_TIKTOK_BARRIDO,
            name="Barrido del agente de comentarios de TikTok",
            max_instances=1,
            coalesce=True,
        )
    scheduler.start()
    log.info(
        "Scheduler de alertas iniciado: sin_actividad cada %sh (umbral %s días), "
        "resumen diario a las %s:00 UTC, suscripciones vencidas cada %sh",
        settings.ALERTA_SIN_ACTIVIDAD_INTERVALO_HORAS,
        settings.ALERTA_SIN_ACTIVIDAD_DIAS,
        settings.RESUMEN_ALERTAS_HORA_UTC,
        settings.SUSCRIPCION_REVISION_INTERVALO_HORAS,
    )
    return scheduler
