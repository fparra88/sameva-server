"""
Gestión de formularios del negocio (`/api/formularios`).

Solo owner/superadmin/member (`negocio_actual`) de un negocio listado en
`FORMS_TENANTS` (`habilitado`). El negocio sale de la sesión. "Ver como" no escribe
(lo corta `deps.usuario_actual`).
"""

from datetime import datetime
from typing import Any, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from deps import UsuarioActual, negocio_actual
from services import formularios as srv
from services import formularios_envio as envio
from session import fetch_all

router = APIRouter(prefix="/formularios", tags=["formularios"])


async def habilitado(usuario: UsuarioActual = Depends(negocio_actual)) -> UsuarioActual:
    srv.exigir_habilitado(usuario.tenant_id)
    return usuario


class FormularioIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    titulo: str = Field(min_length=1, max_length=120)
    descripcion: Optional[str] = Field(default=None, max_length=1000)
    campos: list[dict[str, Any]] = Field(default_factory=list, max_length=30)
    mensaje_final: Optional[str] = Field(default=None, max_length=500)


class FormularioCambios(BaseModel):
    model_config = ConfigDict(extra="forbid")

    titulo: Optional[str] = Field(default=None, min_length=1, max_length=120)
    descripcion: Optional[str] = Field(default=None, max_length=1000)
    campos: Optional[list[dict[str, Any]]] = Field(default=None, max_length=30)
    mensaje_final: Optional[str] = Field(default=None, max_length=500)


class EstadoIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    estado: str


class EnvioIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contacto_ids: list[UUID] = Field(default_factory=list, max_length=500)
    telefonos: list[str] = Field(default_factory=list, max_length=500)
    # Casilla obligatoria: el negocio afirma tener permiso de estas personas.
    declara_permiso: bool = False


# Rutas fijas antes de /{formulario_id}.
@router.get("/cupo")
async def ver_cupo(usuario: UsuarioActual = Depends(habilitado)) -> dict[str, Any]:
    return await srv.estado_cupo(usuario.tenant_id)


@router.get("/contactos")
async def contactos(
    q: Optional[str] = Query(default=None, max_length=80),
    usuario: UsuarioActual = Depends(habilitado),
) -> list[dict[str, Any]]:
    """Contactos del negocio con WhatsApp, para elegir destinatarios (máx. 100)."""
    filas = await fetch_all(
        """
        SELECT id, display_name, whatsapp_id FROM users
         WHERE tenant_id = $1 AND COALESCE(whatsapp_id, '') <> ''
           AND ($2::text IS NULL OR display_name ILIKE '%' || $2 || '%' OR whatsapp_id ILIKE '%' || $2 || '%')
         ORDER BY display_name NULLS LAST LIMIT 100
        """,
        usuario.tenant_id,
        (q or "").strip() or None,
    )
    return [{"id": f["id"], "nombre": f["display_name"], "telefono": f["whatsapp_id"]} for f in filas]


@router.get("")
async def listar(usuario: UsuarioActual = Depends(habilitado)) -> list[dict[str, Any]]:
    return await srv.listar(usuario.tenant_id)


@router.post("", status_code=status.HTTP_201_CREATED)
async def crear(datos: FormularioIn, usuario: UsuarioActual = Depends(habilitado)) -> dict[str, Any]:
    return await srv.crear(
        usuario.tenant_id, usuario.id, datos.titulo, datos.descripcion, datos.campos, datos.mensaje_final
    )


@router.get("/{formulario_id}")
async def ver(formulario_id: UUID, usuario: UsuarioActual = Depends(habilitado)) -> dict[str, Any]:
    return await srv.obtener(usuario.tenant_id, formulario_id)


@router.patch("/{formulario_id}")
async def cambiar(
    formulario_id: UUID, datos: FormularioCambios, usuario: UsuarioActual = Depends(habilitado)
) -> dict[str, Any]:
    return await srv.actualizar(usuario.tenant_id, formulario_id, datos.model_dump(exclude_unset=True))


@router.put("/{formulario_id}/estado")
async def poner_estado(
    formulario_id: UUID, datos: EstadoIn, usuario: UsuarioActual = Depends(habilitado)
) -> dict[str, Any]:
    return await srv.cambiar_estado(usuario.tenant_id, formulario_id, datos.estado)


@router.delete("/{formulario_id}", status_code=status.HTTP_204_NO_CONTENT)
async def borrar(formulario_id: UUID, usuario: UsuarioActual = Depends(habilitado)) -> Response:
    await srv.eliminar(usuario.tenant_id, formulario_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{formulario_id}/respuestas")
async def respuestas(
    formulario_id: UUID,
    limite: int = Query(default=50, ge=1, le=200),
    antes: Optional[datetime] = None,
    usuario: UsuarioActual = Depends(habilitado),
) -> list[dict[str, Any]]:
    return await srv.listar_respuestas(usuario.tenant_id, formulario_id, limite, antes)


@router.get("/{formulario_id}/respuestas.csv")
async def respuestas_csv(formulario_id: UUID, usuario: UsuarioActual = Depends(habilitado)) -> Response:
    contenido = await srv.respuestas_csv(usuario.tenant_id, formulario_id)
    return Response(
        content="\ufeff" + contenido,  # BOM: Excel abre bien los acentos
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="respuestas.csv"', "Cache-Control": "no-store"},
    )


@router.get("/{formulario_id}/envios")
async def envios(formulario_id: UUID, usuario: UsuarioActual = Depends(habilitado)) -> list[dict[str, Any]]:
    return await envio.listar_envios(usuario.tenant_id, formulario_id)


@router.post("/{formulario_id}/envios")
async def enviar(
    formulario_id: UUID, datos: EnvioIn, usuario: UsuarioActual = Depends(habilitado)
) -> dict[str, Any]:
    if not datos.contacto_ids and not datos.telefonos:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Elige al menos un destinatario")
    return await envio.enviar(
        usuario.tenant_id,
        usuario.id,
        formulario_id,
        contacto_ids=datos.contacto_ids,
        telefonos=[t[:40] for t in datos.telefonos],
        declara_permiso=datos.declara_permiso,
    )
