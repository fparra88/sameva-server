"""
OperativAI — API del portal.

Arranque local:
    uvicorn main:socket_app --reload --port 8000

`socket_app` y no `app`: el WebSocket de alertas (realtime.py) va montado
encima de la app de FastAPI, y uvicorn tiene que arrancar esa capa de afuera
para que /socket.io/* llegue a python-socketio en vez de a FastAPI.
"""
import logging
from contextlib import asynccontextmanager

import socketio
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

# Sin esto, los logger.info(...) de todo services/ y routers/ (logger.name
# empieza con "operativai.") no tienen handler propio ni root configurado:
# Python los descarta en silencio, solo WARNING+ llega a la consola por el
# "last resort handler" por defecto. Deja ver, por ejemplo, "Mensaje no
# atendido: %s" en services/agente/ingreso.py -- sin esto, un mensaje
# descartado no deja ningún rastro, ni error ni éxito.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s :: %(message)s",
)

from routers import (
    agenda,
    agente,
    agente_webhook,
    alertas,
    auth,
    calendario,
    canales,
    canales_neuroapi_webhook,
    clientes,
    conversaciones,
    conversaciones_historial,
    cotizaciones,
    cuenta,
    dispositivos,
    embudo,
    equipo,
    acceso_soporte,
    avisos_cita_config,
    vista_gerencia,
    eventos,
    gerencia,
    gerencia_operacion,
    gerencia_planes,
    gerencia_incidencias,
    herramientas,
    formularios,
    formularios_publico,
    incidencias,
    media,
    onboarding,
    pagos,
    pagos_connect,
    pagos_stripe,
    plantillas_whatsapp,
    plantillas_whatsapp_tenant,
    perfil,
    preferencias_correo,
    pipeline_config,
    planes_publicos,
    reportes,
    tareas,
    tiktok,
    tiktok_webhook,
    vendedores,
    visitas,
)

from config import settings
from jobs.alertas_background import iniciar_scheduler
from services import gerencia_equipo, herramientas_calendario
from session import close_pool, init_pool
from realtime import sio


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.validate()
    await init_pool()
    await gerencia_equipo.sembrar_principal()
    # Negocios que encendieron el calendario antes de que las herramientas
    # del agente se crearan solas; también refresca URL y token.
    await herramientas_calendario.sincronizar_todos()
    scheduler = iniciar_scheduler()
    yield
    scheduler.shutdown()
    await close_pool()

app = FastAPI(
    title="OperativAI API",
    version="0.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.FRONTEND_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router, prefix="/api")
# Perfil personal (datos + foto) del usuario de la sesión, desde /preferencias.
app.include_router(perfil.router, prefix="/api")
# Qué categorías de correo quiere recibir cada usuario (sql/84).
app.include_router(preferencias_correo.router, prefix="/api")
app.include_router(cuenta.router, prefix="/api")
# Cuestionario de bienvenida: prompt, módulos y plan recomendado.
app.include_router(onboarding.router, prefix="/api")
# Cuentas de member/vendedor por invitación (el lado del invitado está en auth).
app.include_router(equipo.router, prefix="/api")
app.include_router(acceso_soporte.router, prefix="/api")
app.include_router(incidencias.router, prefix="/api")
app.include_router(canales.router, prefix="/api")
# Alta de WhatsApp vía NeuroAPI Connect Sessions: el único endpoint del
# módulo de canales sin JWT, autenticado por firma HMAC (ver comentario del
# bloque de cobros más abajo, mismo criterio).
app.include_router(canales_neuroapi_webhook.router, prefix="/api")
# Webhook de entrada del agente (WhatsApp/Instagram/Facebook/widget). Sin
# JWT, como los dos de arriba: cada camino trae su propia firma. Reemplaza
# a `/canal-entrada` de n8n y solo atiende con AGENTE_EN_CODIGO encendida.
app.include_router(agente_webhook.router, prefix="/api")
app.include_router(agente.router, prefix="/api")
app.include_router(conversaciones.router, prefix="/api")
app.include_router(conversaciones.router_contexto, prefix="/api")
app.include_router(conversaciones_historial.router, prefix="/api")
# Cotizaciones en PDF con la plantilla del negocio (sql/82). Emitir y enviar
# vive en conversaciones: POST /conversaciones/{id}/cotizacion.
app.include_router(cotizaciones.router, prefix="/api")
# Sin JWT: lo descargan NeuroAPI/Meta con un token aleatorio (routers/media.py).
app.include_router(media.router, prefix="/api")
app.include_router(herramientas.router, prefix="/api")
# Canal TikTok (spec 002): estado, vinculación, interruptor, desconexión y borrado.
app.include_router(tiktok.router, prefix="/api")
# Webhook propio de TikTok: sin JWT, autenticado por la firma HMAC de NeuroAPI.
app.include_router(tiktok_webhook.router, prefix="/api")
# Formularios del negocio (sql/87): gestión con JWT y vista/respuesta públicas por slug+token.
app.include_router(formularios.router, prefix="/api")
app.include_router(formularios_publico.router, prefix="/api")

# Módulo de gestión de vendedores (embudo de chat). Son cuatro routers y no
# uno porque las rutas cuelgan de cuatro raíces distintas.
app.include_router(vendedores.router_vendedores, prefix="/api")
app.include_router(vendedores.router_tenants, prefix="/api")
app.include_router(vendedores.router_pipeline, prefix="/api")
app.include_router(pipeline_config.router, prefix="/api")
app.include_router(embudo.router, prefix="/api")
app.include_router(alertas.router, prefix="/api")
# Tokens de push de la app móvil: cada alerta de broadcast_alerta sale
# también como push (services/push.py) a los mismos destinatarios.
app.include_router(dispositivos.router, prefix="/api")

# Cobros. La pasarela activa la decide PAYMENT_PROVIDER: hoy Stripe, con
# Mercado Pago inhabilitado pero sin borrar. Cada una tiene su webhook, y
# son los únicos endpoints del módulo sin JWT: se autentican por firma HMAC.
#   Stripe       -> /api/pagos/stripe/webhook
#   Mercado Pago -> /api/pagos/webhook  (503 mientras no sea el proveedor)
app.include_router(pagos.router, prefix="/api")
app.include_router(planes_publicos.router, prefix="/api")
app.include_router(pagos_stripe.router, prefix="/api")
# Cobros propios de cada negocio (Stripe Connect) — ver routers/pagos_connect.py.
app.include_router(pagos_connect.router, prefix="/api")

# CRM de campo: cartera, visitas con geocerca, seguimientos y reportes.
# Convive con el embudo de chat de arriba; comparten la tabla vendedores.
app.include_router(clientes.router, prefix="/api")
app.include_router(visitas.router, prefix="/api")
app.include_router(tareas.router, prefix="/api")
app.include_router(reportes.router, prefix="/api")
# Agenda de ventas: tareas de campo + seguimientos del embudo en un solo
# calendario. Lee de los dos módulos de arriba según cuál esté encendido.
app.include_router(agenda.router, prefix="/api")

# Módulo de calendarios: reservas para barberías/salones. Independiente de
# los dos módulos de arriba, aunque comparte el mismo patrón de flag en
# tenant_servicios.
app.include_router(calendario.router_calendario, prefix="/api")

# Panel de plataforma: nivel gerencia (tabla gerencia_users), no el rol
# owner de un tenant. Ve todos los negocios, así que no filtra por tenant.
app.include_router(gerencia.router, prefix="/api")
app.include_router(gerencia_operacion.router, prefix="/api")
app.include_router(gerencia_planes.router, prefix="/api")
app.include_router(gerencia_incidencias.router, prefix="/api")
app.include_router(plantillas_whatsapp.router, prefix="/api")
app.include_router(plantillas_whatsapp_tenant.router, prefix="/api")
app.include_router(avisos_cita_config.router, prefix="/api")
app.include_router(vista_gerencia.router, prefix="/api")

# Lo llama n8n con X-Internal-Token, no el frontend.
app.include_router(eventos.router, prefix="/api")


@app.get("/api/salud")
async def salud():
    return {"ok": True}

# El WebSocket de alertas vive en su propia capa ASGI, montada encima de
# FastAPI: /socket.io/* lo atiende python-socketio, todo lo demás sigue
# yendo a `app` sin cambios. Ver realtime.py para la autenticación y los
# eventos.

socket_app = socketio.ASGIApp(sio, other_asgi_app=app, socketio_path="socket.io")