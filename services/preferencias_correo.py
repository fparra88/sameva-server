"""
Preferencias de correo por usuario del portal.

Qué correos recibe cada persona se elige por CATEGORÍA (no por cada tipo de
alerta). Solo se guardan las categorías apagadas (`portal_user_preferencias_
correo`, sql/84): sin fila = activa. Apagar un correo no apaga la alerta en la
campana ni el WebSocket.

Nunca se pueden apagar, y por eso no están aquí: verificación y recuperación de
contraseña, invitaciones y la solicitud de acceso de soporte (flujos de
seguridad), ni los correos de gerencia de plataforma.

`CATEGORIA_POR_TIPO` es la única fuente del mapa tipo de alerta → categoría. Un
tipo que no esté (uno nuevo al que nadie le asignó categoría) cae en
`CATEGORIA_POR_DEFECTO`, así nunca se escapa de las preferencias ni se pierde.
"""

from dataclasses import dataclass
from uuid import UUID

from deps import ROL_PROVEEDOR, ROL_VENDEDOR, ROLES_GERENCIA, ROLES_NEGOCIO
from session import fetch_all, fetch_value, transaccion

# Ids de categoría (los usa también la API y el portal).
VENTAS = "ventas"
CONVERSACIONES = "conversaciones"
AGENDA = "agenda"
CANALES = "canales"
RESUMEN_DIARIO = "resumen_diario"
RECORDATORIO_PERFIL = "recordatorio_perfil"

CATEGORIA_POR_DEFECTO = CANALES

_ROLES_PERSONALES = frozenset({ROL_VENDEDOR, ROL_PROVEEDOR})


@dataclass(frozen=True)
class Categoria:
    id: str
    etiqueta: str
    descripcion: str
    # Roles a los que se les muestra (y a los que de verdad les llega).
    roles: frozenset[str]


CATEGORIAS: tuple[Categoria, ...] = (
    Categoria(
        VENTAS,
        "Ventas y leads",
        "Nuevos leads, cambios de etapa, cierres, leads asignados y leads sin actividad.",
        ROLES_NEGOCIO | _ROLES_PERSONALES,
    ),
    Categoria(
        CONVERSACIONES,
        "Conversaciones",
        "Conversaciones transferidas a una persona, asignadas, tomadas o devueltas a la IA.",
        ROLES_NEGOCIO | _ROLES_PERSONALES,
    ),
    Categoria(
        AGENDA,
        "Agenda",
        "Citas creadas, canceladas o reprogramadas y avisos de cita que no se enviaron.",
        ROLES_NEGOCIO | _ROLES_PERSONALES,
    ),
    Categoria(
        CANALES,
        "Canales y configuración",
        "Números de WhatsApp pausados, configuración incompleta, límite de llamadas de IA, "
        "base de datos conectada, cuenta de TikTok que requiere atención y otros avisos del sistema.",
        ROLES_NEGOCIO,
    ),
    Categoria(
        RESUMEN_DIARIO,
        "Resumen diario",
        "Un correo al día con las alertas que sigues sin leer.",
        ROLES_GERENCIA,
    ),
    Categoria(
        RECORDATORIO_PERFIL,
        "Recordatorios de perfil",
        "Aviso diario mientras tu perfil esté incompleto.",
        ROLES_NEGOCIO,
    ),
)

CATEGORIAS_POR_ID: dict[str, Categoria] = {c.id: c for c in CATEGORIAS}

_TIPOS_POR_CATEGORIA: dict[str, tuple[str, ...]] = {
    VENTAS: ("nuevo_lead", "cambio_etapa", "cierre", "lead_asignado", "sin_actividad"),
    CONVERSACIONES: (
        "conversacion_transferida",
        "conversacion_asignada",
        "mensaje_conversacion_asignada",
        "conversacion_tomada",
        "conversacion_liberada",
        "conversacion_devuelta_ia",
        "asignacion_fallida",
    ),
    AGENDA: (
        "reserva_creada",
        "reserva_cancelada",
        "agenda_reprogramada",
        "aviso_cita_no_enviado",
    ),
    CANALES: (
        "numeros_pausados",
        "numeros_recortados",
        "numero_configuracion_incompleta",
        "avisos_cita_oferta_rechazada",
        "avisos_cita_plantilla_inutilizable",
        "db_externa_error",
        "limite_llamadas_ia",
        "tiktok_cuenta_atencion",
        "formularios_cupo",
    ),
}

CATEGORIA_POR_TIPO: dict[str, str] = {
    tipo: cat for cat, tipos in _TIPOS_POR_CATEGORIA.items() for tipo in tipos
}


def categoria_de_tipo(tipo: str) -> str:
    """Categoría de preferencias de un tipo de alerta (desconocido = por defecto)."""
    return CATEGORIA_POR_TIPO.get(tipo, CATEGORIA_POR_DEFECTO)


def categorias_para_rol(rol: str) -> list[Categoria]:
    return [c for c in CATEGORIAS if rol in c.roles]


async def apagadas(portal_user_id: UUID) -> set[str]:
    """Categorías que esta cuenta tiene apagadas."""
    filas = await fetch_all(
        "SELECT categoria FROM portal_user_preferencias_correo "
        "WHERE portal_user_id = $1 AND NOT activo",
        portal_user_id,
    )
    return {f["categoria"] for f in filas}


async def correo_activo(portal_user_id: UUID, categoria: str) -> bool:
    """True si la cuenta no apagó la categoría (sin fila = activa)."""
    apagada = await fetch_value(
        "SELECT 1 FROM portal_user_preferencias_correo "
        "WHERE portal_user_id = $1 AND categoria = $2 AND NOT activo",
        portal_user_id,
        categoria,
    )
    return apagada is None


async def guardar(portal_user_id: UUID, cambios: dict[str, bool]) -> None:
    """
    Aplica los cambios {categoria: activa}. Una categoría activa borra su fila
    (sin fila = activa); una apagada la guarda con UPSERT, así dos pestañas no
    se pisan. El llamador ya validó que las categorías existen y son del rol.
    """
    async with transaccion() as conn:
        for categoria, activa in cambios.items():
            if activa:
                await conn.execute(
                    "DELETE FROM portal_user_preferencias_correo "
                    "WHERE portal_user_id = $1 AND categoria = $2",
                    portal_user_id,
                    categoria,
                )
            else:
                await conn.execute(
                    """
                    INSERT INTO portal_user_preferencias_correo (portal_user_id, categoria, activo)
                    VALUES ($1, $2, false)
                    ON CONFLICT (portal_user_id, categoria)
                    DO UPDATE SET activo = false, actualizado_en = NOW()
                    """,
                    portal_user_id,
                    categoria,
                )


# Fragmento SQL para filtrar destinatarios: `{alias}` es el alias de portal_users
# y `{param}` el número del parámetro ($N) con la categoría.
def sql_no_apagada(alias: str, param: int) -> str:
    return (
        f"AND NOT EXISTS (SELECT 1 FROM portal_user_preferencias_correo pc "
        f"WHERE pc.portal_user_id = {alias}.id AND pc.categoria = ${param} AND NOT pc.activo)"
    )


__all__ = [
    "CATEGORIAS",
    "CATEGORIAS_POR_ID",
    "CATEGORIA_POR_TIPO",
    "CATEGORIA_POR_DEFECTO",
    "categoria_de_tipo",
    "categorias_para_rol",
    "apagadas",
    "correo_activo",
    "guardar",
    "sql_no_apagada",
]
