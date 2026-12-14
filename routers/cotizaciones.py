"""
Cotizaciones en PDF: plantilla del negocio, vista previa, listado y descarga.

Emitir y enviar una cotización a un cliente vive en
routers/conversaciones.py (POST /conversaciones/{id}/cotizacion), porque
hereda los permisos de la conversación (quién la ve, quién puede contestar).

Permisos:
  - Ver la plantilla: el equipo del negocio y el vendedor (la necesita para
    calcular el total al armar una cotización). El logo: el equipo del negocio.
  - Cambiar plantilla, logo y pedir la vista previa: gerencia (owner, superadmin).
  - Listar y descargar: el negocio ve todas; el vendedor solo las que emitió.
"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Body, Depends, File, HTTPException, Query, Response, UploadFile, status

from deps import (
    ROL_VENDEDOR,
    ROLES_NEGOCIO,
    UsuarioActual,
    gerencia_actual,
    negocio_actual,
    requiere_herramienta,
    tenant_actual,
    usuario_actual,
)
from schemas import CotizacionDetalleOut, CotizacionOut, PlantillaCotizacionIn, PlantillaCotizacionOut
from services import adjuntos
from services import cotizaciones as svc

router = APIRouter(
    prefix="/cotizaciones",
    tags=["cotizaciones"],
    dependencies=[Depends(requiere_herramienta("agente", lectura_sin_plan=True))],
)


def _cabeceras_pdf(nombre: str) -> dict[str, str]:
    return {**adjuntos.cabeceras_descarga(nombre, privado=True), "X-Content-Type-Options": "nosniff"}


def alcance_cotizaciones(usuario: UsuarioActual) -> UUID | None:
    """None = ve todas las del negocio; un id = solo las que emitió (vendedor)."""
    if usuario.role in ROLES_NEGOCIO:
        return None
    if usuario.role == ROL_VENDEDOR:
        return usuario.id
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Esta sección no está disponible para tu rol")


# ------------------------------------------------------------
# Plantilla
# ------------------------------------------------------------
@router.get("/plantilla", response_model=PlantillaCotizacionOut)
async def plantilla_ver(usuario: UsuarioActual = Depends(usuario_actual), tenant_id: UUID = Depends(tenant_actual)):
    alcance_cotizaciones(usuario)  # 403 a roles que no cotizan (proveedor)
    return PlantillaCotizacionOut(**await svc.obtener_plantilla(tenant_id))


@router.put("/plantilla", response_model=PlantillaCotizacionOut, dependencies=[Depends(gerencia_actual)])
async def plantilla_guardar(datos: PlantillaCotizacionIn, tenant_id: UUID = Depends(tenant_actual)):
    return PlantillaCotizacionOut(**await svc.guardar_plantilla(tenant_id, datos.model_dump()))


@router.put("/plantilla/logo", response_model=PlantillaCotizacionOut, dependencies=[Depends(gerencia_actual)])
async def logo_subir(archivo: UploadFile = File(...), tenant_id: UUID = Depends(tenant_actual)):
    """PNG o JPG, hasta 1 MB y 1200 px de lado. 413 pesa de más, 415 tipo, 422 medidas."""
    contenido = await archivo.read(svc.LOGO_MAX_BYTES + 1)
    return PlantillaCotizacionOut(**await svc.guardar_logo(tenant_id, contenido, archivo.filename))


@router.get("/plantilla/logo", dependencies=[Depends(negocio_actual)])
async def logo_ver(tenant_id: UUID = Depends(tenant_actual)) -> Response:
    """Con token, no pública (el portal la pide como blob)."""
    logo = await svc.leer_logo(tenant_id)
    if logo is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="El negocio no tiene logo")
    contenido, mime = logo
    return Response(
        content=contenido,
        media_type=mime,
        headers={"Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff"},
    )


@router.delete("/plantilla/logo", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(gerencia_actual)])
async def logo_borrar(tenant_id: UUID = Depends(tenant_actual)):
    await svc.borrar_logo(tenant_id)


@router.post("/plantilla/vista-previa", dependencies=[Depends(gerencia_actual)])
async def plantilla_vista_previa(
    datos: PlantillaCotizacionIn | None = Body(None),
    tenant_id: UUID = Depends(tenant_actual),
) -> Response:
    """
    PDF de ejemplo con datos ficticios. Con cuerpo usa esos valores sin
    guardarlos (para probar antes de guardar); sin cuerpo, la plantilla guardada.
    """
    pdf = await svc.vista_previa(tenant_id, datos.model_dump() if datos else None)
    return Response(content=pdf, media_type="application/pdf", headers=_cabeceras_pdf("vista-previa.pdf"))


# ------------------------------------------------------------
# Cotizaciones emitidas
# ------------------------------------------------------------
@router.get("", response_model=list[CotizacionOut])
async def listar(
    conversacion_id: UUID | None = Query(None),
    user_id: UUID | None = Query(None, description="Solo las de este cliente."),
    q: str | None = Query(None, max_length=100, description="Folio o nombre del cliente."),
    origen: Literal["agente", "persona"] | None = Query(None),
    estado: Literal["emitida", "enviada"] | None = Query(None),
    vigencia: Literal["vigente", "vencida"] | None = Query(None),
    antes: datetime | None = Query(None, description="Cursor: `created_at` de la última que ya tienes."),
    limite: int = Query(50, ge=1, le=200),
    usuario: UsuarioActual = Depends(usuario_actual),
    tenant_id: UUID = Depends(tenant_actual),
):
    filas = await svc.listar(
        tenant_id, solo_de=alcance_cotizaciones(usuario), conversacion_id=conversacion_id, user_id=user_id,
        texto=q, origen=origen, estado=estado, vigencia=vigencia, antes=antes, limite=limite,
    )
    return [CotizacionOut(**f) for f in filas]


@router.get("/{cotizacion_id}", response_model=CotizacionDetalleOut)
async def ver(
    cotizacion_id: UUID,
    usuario: UsuarioActual = Depends(usuario_actual),
    tenant_id: UUID = Depends(tenant_actual),
):
    """Con partidas y cada envío. El vendedor solo ve las que emitió; otra da 404."""
    return CotizacionDetalleOut(**await svc.detalle(tenant_id, cotizacion_id, solo_de=alcance_cotizaciones(usuario)))


@router.get("/{cotizacion_id}/pdf")
async def descargar_pdf(
    cotizacion_id: UUID,
    usuario: UsuarioActual = Depends(usuario_actual),
    tenant_id: UUID = Depends(tenant_actual),
) -> Response:
    folio, pdf = await svc.leer_pdf(tenant_id, cotizacion_id, solo_de=alcance_cotizaciones(usuario))
    return Response(content=pdf, media_type="application/pdf", headers=_cabeceras_pdf(svc.nombre_archivo(folio)))
