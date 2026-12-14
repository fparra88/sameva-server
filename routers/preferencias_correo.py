"""
Preferencias de correo del usuario de la sesión: qué categorías de correo
quiere recibir. Siempre sobre la cuenta de la sesión (no hay `{id}` en la
ruta). Cualquier rol del portal puede cambiar las suyas, pero solo ve las
categorías que le aplican. En "ver como" las escrituras ya las corta
deps.usuario_actual con 403.

Los correos de seguridad no están en el catálogo: no se pueden apagar.
"""

from fastapi import APIRouter, Depends, HTTPException, status

from deps import UsuarioActual, usuario_actual
from schemas import CategoriaCorreoOut, PreferenciasCorreoIn, PreferenciasCorreoOut
from services import preferencias_correo as prefs

router = APIRouter(prefix="/preferencias", tags=["preferencias"])


async def _estado(usuario: UsuarioActual) -> PreferenciasCorreoOut:
    apagadas = await prefs.apagadas(usuario.id)
    return PreferenciasCorreoOut(
        categorias=[
            CategoriaCorreoOut(
                id=c.id, etiqueta=c.etiqueta, descripcion=c.descripcion, activo=c.id not in apagadas
            )
            for c in prefs.categorias_para_rol(usuario.role)
        ]
    )


@router.get("/correo", response_model=PreferenciasCorreoOut)
async def ver_preferencias_correo(
    usuario: UsuarioActual = Depends(usuario_actual),
) -> PreferenciasCorreoOut:
    return await _estado(usuario)


@router.put("/correo", response_model=PreferenciasCorreoOut)
async def guardar_preferencias_correo(
    datos: PreferenciasCorreoIn, usuario: UsuarioActual = Depends(usuario_actual)
) -> PreferenciasCorreoOut:
    """Aplica solo las categorías enviadas; 422 si alguna no existe o no es de su rol."""
    permitidas = {c.id for c in prefs.categorias_para_rol(usuario.role)}
    invalidas = sorted(set(datos.categorias) - permitidas)
    if invalidas:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Categoría de correo no válida: {', '.join(invalidas)}",
        )
    await prefs.guardar(usuario.id, datos.categorias)
    return await _estado(usuario)
