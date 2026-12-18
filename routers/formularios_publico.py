"""
Formularios públicos (`/api/f/{slug}`), sin JWT.

Se autentican por el slug (aleatorio) y, si el enlace vino por WhatsApp, por el token
de un solo uso (`?t=`). Devuelven solo título, descripción y campos: nunca el negocio
ni datos de otras respuestas. 404 uniforme para todo lo que no se puede mostrar.
"""

from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from services import formularios as srv
from services.formularios_reglas import MAX_BYTES_RESPUESTA, RespuestaInvalida
from services.limite_publico import limitar_por_ip

router = APIRouter(prefix="/f", tags=["formularios-publico"])

_LIMITE_VER = (60, 60)
_LIMITE_RESPONDER = (15, 60)


class RespuestaIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    datos: dict[str, Any] = Field(default_factory=dict)
    token: Optional[str] = Field(default=None, max_length=64)
    # Señuelo: una persona no lo ve ni lo llena; un bot sí.
    sitio_web: Optional[str] = Field(default=None, max_length=200)


@router.get("/{slug}")
async def ver(slug: str, request: Request, response: Response, t: Optional[str] = None) -> dict[str, Any]:
    limitar_por_ip(request, *_LIMITE_VER, "form_ver")
    response.headers["Cache-Control"] = "no-store"
    return await srv.vista_publica(slug[:64], (t or "")[:64] or None)


@router.post("/{slug}/responder", status_code=status.HTTP_201_CREATED)
async def responder(slug: str, datos: RespuestaIn, request: Request, response: Response) -> dict[str, Any]:
    limitar_por_ip(request, *_LIMITE_RESPONDER, "form_responder")
    response.headers["Cache-Control"] = "no-store"
    largo = request.headers.get("content-length")
    if largo and largo.isdigit() and int(largo) > MAX_BYTES_RESPUESTA * 2:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="Respuesta demasiado grande")
    if datos.sitio_web:
        return {"ok": True, "mensaje_final": None}  # bot: se finge éxito y no se guarda nada
    try:
        mensaje = await srv.guardar_respuesta(slug[:64], datos.token, datos.datos)
    except RespuestaInvalida as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail={"errores": e.errores}) from e
    return {"ok": True, "mensaje_final": mensaje}
