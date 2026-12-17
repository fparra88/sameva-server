"""
API del portal para el canal TikTok (spec 002, plan §7.4).

Router propio y NO dentro de `routers/canales.py`: ese cuelga
`requiere_herramienta("agente")` y un comodín `DELETE /{channel_type}`. Aquí el
gating (familia -> canal -> cuenta) son dependencias de FastAPI (`exigir_tiktok`)
para que 403 -> 402 -> 503 -> 409 -> 422/404 se cumpla en ese orden.

Nace cerrado para vendedor y proveedor (`negocio_actual`); la configuración exige
owner/superadmin (`gerencia_actual`). Ninguna ruta acepta `tenant_id` ni
`account_id` del cliente. Esta tarea (T3) cubre estado, vinculación, interruptor,
desconexión y borrado; T5 añade videos, hilo, responder y ocultar/mostrar
(lectura y moderación del almacén de comentarios). «Probar agente» (T6) reutiliza `services/agente/comentarios`.
"""

from datetime import datetime, timezone
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from deps import gerencia_actual, negocio_actual, tenant_actual
from schemas import TikTokAgenteIn, TikTokModerarIn, TikTokProbarIn, TikTokResponderIn, TikTokSinCuerpo
from config import settings
from services import limite_publico, tiktok_comentarios, tiktok_cuentas, tiktok_datos, tiktok_reglas
from services.agente import comentarios as agente_comentarios
from services.tiktok_cuentas import ContextoTikTok, exigir_tiktok

router = APIRouter(prefix="/tiktok", tags=["tiktok"], dependencies=[Depends(negocio_actual)])


def _ahora() -> datetime:
    return datetime.now(timezone.utc)


@router.get("/estado")
async def estado(tenant_id: UUID = Depends(tenant_actual)):
    return await tiktok_cuentas.estado(tenant_id, _ahora())


@router.post("/vincular", dependencies=[Depends(gerencia_actual)])
async def vincular(
    cuerpo: Optional[TikTokSinCuerpo] = None,
    ctx: ContextoTikTok = Depends(exigir_tiktok("canal")),
):
    return await tiktok_cuentas.iniciar_vinculacion(ctx.tenant_id, _ahora())


@router.post("/confirmar", dependencies=[Depends(gerencia_actual)])
async def confirmar(
    cuerpo: Optional[TikTokSinCuerpo] = None,
    ctx: ContextoTikTok = Depends(exigir_tiktok("canal")),
):
    return await tiktok_cuentas.confirmar_vinculacion(ctx.tenant_id, ctx.usuario, _ahora())


@router.post("/webhook/reintentar", dependencies=[Depends(gerencia_actual)])
async def reintentar_webhook(
    cuerpo: Optional[TikTokSinCuerpo] = None,
    ctx: ContextoTikTok = Depends(exigir_tiktok("escritura_proveedor")),
):
    return await tiktok_cuentas.reintentar_webhook(ctx.tenant_id, _ahora())


@router.post("/desconectar", dependencies=[Depends(gerencia_actual)])
async def desconectar(
    cuerpo: Optional[TikTokSinCuerpo] = None,
    ctx: ContextoTikTok = Depends(exigir_tiktok("salida")),
):
    return await tiktok_cuentas.desconectar(ctx.tenant_id, _ahora())


@router.put("/agente", dependencies=[Depends(gerencia_actual)])
async def interruptor_agente(
    cuerpo: TikTokAgenteIn,
    ctx: ContextoTikTok = Depends(exigir_tiktok("solo_cuenta")),
):
    return await tiktok_cuentas.cambiar_interruptor(ctx.tenant_id, ctx.usuario, cuerpo.activo, _ahora())


@router.delete("/datos", dependencies=[Depends(gerencia_actual)])
async def borrar_datos(
    cuerpo: Optional[TikTokSinCuerpo] = None,
    ctx: ContextoTikTok = Depends(exigir_tiktok("salida")),
):
    return await tiktok_datos.borrar(ctx.tenant_id, ctx.usuario, _ahora())

@router.post("/agente/probar", dependencies=[Depends(gerencia_actual)])
async def probar_agente(
    cuerpo: TikTokProbarIn,
    ctx: ContextoTikTok = Depends(exigir_tiktok("probar")),
):
    """
    «Probar agente» (RF-23): el texto que el agente publicaría para un comentario de
    ejemplo. Misma llamada, reglas y validación que en producción, pero sin proveedor,
    sin escribir filas, sin cobrar, sin consumo y fuera de los topes por hora y del
    mensual. Solo está limitado a C19 pruebas por minuto y negocio.
    """
    limite_publico.limitar_por_clave(
        str(ctx.tenant_id),
        settings.TIKTOK_PRUEBAS_POR_MINUTO,
        60,
        "tiktok_probar",
        "Demasiadas pruebas seguidas. Espera un momento e inténtalo de nuevo.",
    )
    maximo = settings.TIKTOK_RESPUESTA_MAX_CARACTERES
    try:
        generacion = await agente_comentarios.generar(
            ctx.tenant_id, cuerpo.texto, cuerpo.titulo_video, simulacion=True
        )
    except agente_comentarios.ModeloNoDisponible:
        return {
            "texto": "",
            "publicaria": False,
            "motivo": agente_comentarios.MENSAJE_NO_DISPONIBLE,
            "max_caracteres": maximo,
        }
    razon = tiktok_reglas.validar_salida(generacion.texto, generacion.prompt_negocio, maximo)
    return {
        "texto": generacion.texto.strip(),
        "publicaria": razon is None,
        "motivo": None if razon is None else agente_comentarios.motivo_legible(razon, maximo),
        "max_caracteres": maximo,
    }


# ============================================================ videos y comentarios (T5)
# Negocio y cuenta salen de `exigir_tiktok` (servidor): ninguna ruta recibe `account_id`.


@router.get("/videos")
async def listar_videos(
    cursor: Optional[str] = Query(None, max_length=2048),
    ctx: ContextoTikTok = Depends(exigir_tiktok("lectura_proveedor")),
):
    return await tiktok_comentarios.listar_videos(ctx.cuenta, cursor, _ahora())


@router.get("/videos/{video_id}/comentarios")
async def listar_hilo(
    video_id: str,
    cursor: Optional[str] = Query(None, max_length=2048),
    ctx: ContextoTikTok = Depends(exigir_tiktok("lectura_proveedor")),
):
    return await tiktok_comentarios.listar_hilo(ctx.cuenta, video_id, cursor, _ahora())


@router.get("/comentarios/{comment_id}/respuestas")
async def hilo_completo(
    comment_id: str,
    ctx: ContextoTikTok = Depends(exigir_tiktok("lectura_proveedor")),
):
    return await tiktok_comentarios.hilo_completo(ctx.cuenta, comment_id, _ahora())


@router.post("/comentarios/{comment_id}/responder")
async def responder(
    comment_id: str,
    cuerpo: TikTokResponderIn,
    ctx: ContextoTikTok = Depends(exigir_tiktok("escritura_proveedor")),
):
    return await tiktok_comentarios.responder(
        ctx.cuenta, ctx.usuario, comment_id, cuerpo.video_id, cuerpo.texto, _ahora()
    )


@router.post("/comentarios/{comment_id}/moderacion")
async def moderar(
    comment_id: str,
    cuerpo: TikTokModerarIn,
    ctx: ContextoTikTok = Depends(exigir_tiktok("escritura_proveedor")),
):
    return await tiktok_comentarios.moderar(
        ctx.cuenta, ctx.usuario, comment_id, cuerpo.video_id, cuerpo.accion, _ahora()
    )
