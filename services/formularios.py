"""
Formularios del negocio: habilitación por `FORMS_TENANTS`, CRUD, respuestas y cupo.

El negocio sale siempre de la sesión (o del formulario consultado por slug), nunca
de la ruta o el cuerpo. Un formulario de otro negocio es 404. Nunca se escribe en
el log el contenido de las respuestas ni los teléfonos.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import secrets
from datetime import datetime
from typing import Any
from uuid import UUID

import asyncpg
from fastapi import HTTPException, status

from config import settings
from services.formularios_reglas import (
    DefinicionInvalida,
    avisos_de_cupo,
    normalizar_definicion,
    parsear_tenants_formularios,
    validar_respuesta,
)
from session import execute, fetch_all, fetch_one, fetch_value, transaccion

log = logging.getLogger("operativai.formularios")

ESTADOS = ("borrador", "publicado", "cerrado")
_MAX_FORMULARIOS_NEGOCIO = 100


# ------------------------------------------------------------
# Habilitación
# ------------------------------------------------------------
def cupo_mensual(tenant_id: UUID) -> int | None:
    """Cupo mensual de WhatsApp del negocio, o None si no tiene el servicio."""
    try:
        return parsear_tenants_formularios(settings.FORMS_TENANTS).get(tenant_id)
    except ValueError:
        # Config rota (validate() la habría frenado al arrancar): ante la duda, apagado.
        log.error("FORMS_TENANTS inválido: servicio apagado para todos")
        return None


def exigir_habilitado(tenant_id: UUID | None) -> int:
    """403 `servicio_no_habilitado` si el negocio no está en la lista. Devuelve su cupo."""
    cupo = cupo_mensual(tenant_id) if tenant_id else None
    if cupo is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"codigo": "servicio_no_habilitado", "mensaje": "Los formularios no están habilitados para tu negocio"},
        )
    return cupo


def _no_encontrado() -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Formulario no encontrado")


# ------------------------------------------------------------
# CRUD
# ------------------------------------------------------------
def _como_dict(fila: asyncpg.Record, *, con_respuestas: bool = True) -> dict[str, Any]:
    campos = fila["campos"]
    if isinstance(campos, str):
        campos = json.loads(campos)
    salida = {
        "id": fila["id"],
        "titulo": fila["titulo"],
        "descripcion": fila["descripcion"],
        "campos": campos,
        "mensaje_final": fila["mensaje_final"],
        "slug": fila["slug"],
        "estado": fila["estado"],
        "creado_en": fila["creado_en"],
        "actualizado_en": fila["actualizado_en"],
    }
    if con_respuestas and "respuestas" in fila.keys():
        salida["respuestas"] = fila["respuestas"]
    return salida


_SELECT = """
    SELECT f.*, (SELECT COUNT(*) FROM formulario_respuestas r WHERE r.formulario_id = f.id) AS respuestas
      FROM formularios f
"""


async def listar(tenant_id: UUID) -> list[dict[str, Any]]:
    filas = await fetch_all(_SELECT + " WHERE f.tenant_id = $1 ORDER BY f.creado_en DESC LIMIT 200", tenant_id)
    return [_como_dict(f) for f in filas]


async def obtener(tenant_id: UUID, formulario_id: UUID) -> dict[str, Any]:
    fila = await fetch_one(_SELECT + " WHERE f.tenant_id = $1 AND f.id = $2", tenant_id, formulario_id)
    if fila is None:
        raise _no_encontrado()
    return _como_dict(fila)


def _definicion_o_422(campos: Any) -> list[dict[str, Any]]:
    try:
        return normalizar_definicion(campos)
    except DefinicionInvalida as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e)) from e


async def crear(
    tenant_id: UUID,
    usuario_id: UUID,
    titulo: str,
    descripcion: str | None,
    campos: list[dict[str, Any]],
    mensaje_final: str | None,
) -> dict[str, Any]:
    limpios = _definicion_o_422(campos)
    total = await fetch_value("SELECT COUNT(*) FROM formularios WHERE tenant_id = $1", tenant_id)
    if total >= _MAX_FORMULARIOS_NEGOCIO:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Llegaste al máximo de {_MAX_FORMULARIOS_NEGOCIO} formularios. Elimina alguno.",
        )
    fila = await fetch_one(
        """
        INSERT INTO formularios (tenant_id, titulo, descripcion, campos, mensaje_final, slug, creado_por)
        VALUES ($1, $2, $3, $4::jsonb, $5, $6, $7)
        RETURNING id
        """,
        tenant_id,
        titulo.strip(),
        (descripcion or "").strip() or None,
        json.dumps(limpios),
        (mensaje_final or "").strip() or None,
        secrets.token_urlsafe(18),
        usuario_id,
    )
    return await obtener(tenant_id, fila["id"])


async def actualizar(tenant_id: UUID, formulario_id: UUID, cambios: dict[str, Any]) -> dict[str, Any]:
    """Cambia solo las claves presentes. Los campos no se tocan si ya hay respuestas (409)."""
    actual = await obtener(tenant_id, formulario_id)
    sets: list[str] = []
    valores: list[Any] = []

    def _poner(columna: str, valor: Any, cast: str = "") -> None:
        valores.append(valor)
        sets.append(f"{columna} = ${len(valores) + 2}{cast}")

    if "titulo" in cambios and cambios["titulo"] is not None:
        _poner("titulo", cambios["titulo"].strip())
    if "descripcion" in cambios:
        _poner("descripcion", (cambios["descripcion"] or "").strip() or None)
    if "mensaje_final" in cambios:
        _poner("mensaje_final", (cambios["mensaje_final"] or "").strip() or None)
    if "campos" in cambios and cambios["campos"] is not None:
        limpios = _definicion_o_422(cambios["campos"])
        if limpios != actual["campos"] and actual["respuestas"]:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "codigo": "con_respuestas",
                    "mensaje": "Ya hay respuestas: no se pueden cambiar los campos. Duplica el formulario para uno nuevo.",
                },
            )
        _poner("campos", json.dumps(limpios), "::jsonb")
    if not sets:
        return actual
    await execute(
        f"UPDATE formularios SET {', '.join(sets)}, actualizado_en = NOW() WHERE tenant_id = $1 AND id = $2",
        tenant_id,
        formulario_id,
        *valores,
    )
    return await obtener(tenant_id, formulario_id)


async def cambiar_estado(tenant_id: UUID, formulario_id: UUID, estado: str) -> dict[str, Any]:
    if estado not in ESTADOS:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Estado no válido")
    actual = await obtener(tenant_id, formulario_id)
    if estado == "publicado" and not actual["campos"]:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Agrega al menos un campo antes de publicar el formulario",
        )
    await execute(
        "UPDATE formularios SET estado = $3, actualizado_en = NOW() WHERE tenant_id = $1 AND id = $2",
        tenant_id,
        formulario_id,
        estado,
    )
    return await obtener(tenant_id, formulario_id)


async def eliminar(tenant_id: UUID, formulario_id: UUID) -> None:
    borrado = await fetch_value(
        "DELETE FROM formularios WHERE tenant_id = $1 AND id = $2 RETURNING id", tenant_id, formulario_id
    )
    if borrado is None:
        raise _no_encontrado()


# ------------------------------------------------------------
# Respuestas (gestión)
# ------------------------------------------------------------
async def listar_respuestas(
    tenant_id: UUID, formulario_id: UUID, limite: int = 50, antes: datetime | None = None
) -> list[dict[str, Any]]:
    await obtener(tenant_id, formulario_id)
    filas = await fetch_all(
        """
        SELECT id, datos, envio_id, creado_en
          FROM formulario_respuestas
         WHERE tenant_id = $1 AND formulario_id = $2
           AND ($4::timestamptz IS NULL OR creado_en < $4)
         ORDER BY creado_en DESC
         LIMIT $3
        """,
        tenant_id,
        formulario_id,
        max(1, min(limite, 200)),
        antes,
    )
    salida = []
    for f in filas:
        datos = f["datos"]
        salida.append(
            {
                "id": f["id"],
                "datos": json.loads(datos) if isinstance(datos, str) else datos,
                "por_envio": f["envio_id"] is not None,
                "creado_en": f["creado_en"],
            }
        )
    return salida


def _celda_segura(valor: Any) -> str:
    """Texto de celda de CSV; neutraliza la inyección de fórmulas en Excel/Sheets."""
    if valor is None:
        return ""
    if isinstance(valor, bool):
        return "Sí" if valor else "No"
    if isinstance(valor, list):
        valor = "; ".join(str(v) for v in valor)
    texto = str(valor)
    if texto[:1] in ("=", "+", "-", "@", "\t", "\r"):
        texto = "'" + texto
    return texto


async def respuestas_csv(tenant_id: UUID, formulario_id: UUID) -> str:
    formulario = await obtener(tenant_id, formulario_id)
    filas = await fetch_all(
        """
        SELECT datos, creado_en FROM formulario_respuestas
         WHERE tenant_id = $1 AND formulario_id = $2
         ORDER BY creado_en ASC LIMIT 10000
        """,
        tenant_id,
        formulario_id,
    )
    campos = formulario["campos"]
    salida = io.StringIO()
    w = csv.writer(salida)
    w.writerow(["Fecha (UTC)"] + [_celda_segura(c["etiqueta"]) for c in campos])
    for f in filas:
        datos = f["datos"]
        datos = json.loads(datos) if isinstance(datos, str) else datos
        w.writerow([f["creado_en"].strftime("%Y-%m-%d %H:%M")] + [_celda_segura(datos.get(c["id"])) for c in campos])
    return salida.getvalue()


# ------------------------------------------------------------
# Vista y respuesta públicas (por slug)
# ------------------------------------------------------------
async def publico_por_slug(slug: str) -> asyncpg.Record:
    """
    Formulario publicado de un negocio habilitado, o 404 (mismo mensaje para todo:
    no existe, no está publicado, está cerrado o el negocio ya no tiene el servicio).
    """
    fila = await fetch_one("SELECT * FROM formularios WHERE slug = $1", slug)
    if fila is None or fila["estado"] != "publicado" or cupo_mensual(fila["tenant_id"]) is None:
        raise _no_encontrado()
    return fila


async def vista_publica(slug: str, token: str | None) -> dict[str, Any]:
    fila = await publico_por_slug(slug)
    ya_respondido = False
    if token:
        estado = await fetch_value(
            "SELECT estado FROM formulario_envios WHERE token = $1 AND formulario_id = $2", token, fila["id"]
        )
        ya_respondido = estado == "respondido"
    campos = fila["campos"]
    return {
        "titulo": fila["titulo"],
        "descripcion": fila["descripcion"],
        "campos": json.loads(campos) if isinstance(campos, str) else campos,
        "mensaje_final": fila["mensaje_final"],
        "ya_respondido": ya_respondido,
    }


async def guardar_respuesta(slug: str, token: str | None, datos: Any) -> str | None:
    """
    Valida y guarda. Con `token` válido (de este formulario) la respuesta queda ligada
    al envío y el token no sirve una segunda vez (409). Un token desconocido = 404
    (no revela si existió). Devuelve el mensaje final. Lanza `RespuestaInvalida`.
    """
    fila = await publico_por_slug(slug)
    campos = fila["campos"]
    campos = json.loads(campos) if isinstance(campos, str) else campos
    limpio = validar_respuesta(campos, datos)

    async with transaccion() as conn:
        envio_id = None
        if token:
            envio = await conn.fetchrow(
                "SELECT id, estado FROM formulario_envios WHERE token = $1 AND formulario_id = $2 FOR UPDATE",
                token,
                fila["id"],
            )
            if envio is None:
                raise _no_encontrado()
            if envio["estado"] == "respondido":
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Este enlace ya se usó para responder")
            envio_id = envio["id"]
        await conn.execute(
            """
            INSERT INTO formulario_respuestas (formulario_id, tenant_id, envio_id, datos)
            VALUES ($1, $2, $3, $4::jsonb)
            """,
            fila["id"],
            fila["tenant_id"],
            envio_id,
            json.dumps(limpio),
        )
        if envio_id:
            await conn.execute(
                "UPDATE formulario_envios SET estado = 'respondido', respondido_en = NOW() WHERE id = $1", envio_id
            )
    return fila["mensaje_final"]


# ------------------------------------------------------------
# Cupo mensual
# ------------------------------------------------------------
_MES_SQL = "(date_trunc('month', NOW() AT TIME ZONE 'UTC'))::date"


async def estado_cupo(tenant_id: UUID) -> dict[str, Any]:
    cupo = cupo_mensual(tenant_id) or 0
    usado = await fetch_value(
        f"SELECT usado FROM formulario_cupo_uso WHERE tenant_id = $1 AND mes = {_MES_SQL}", tenant_id
    )
    usado = int(usado or 0)
    return {
        "cupo": cupo,
        "usado": usado,
        "restante": max(0, cupo - usado),
        "envio_activo": bool(settings.FORMS_ENVIO_ACTIVO and settings.FORMS_PLANTILLA_GLOBAL),
    }


async def reservar_cupo(tenant_id: UUID, cantidad: int, cupo: int) -> tuple[bool, int, int]:
    """
    Reserva `cantidad` mensajes de forma atómica. Devuelve (ok, usado_antes, usado_despues);
    sin cupo suficiente no escribe nada y ok=False.
    """
    async with transaccion() as conn:
        await conn.execute(
            f"INSERT INTO formulario_cupo_uso (tenant_id, mes) VALUES ($1, {_MES_SQL}) ON CONFLICT DO NOTHING",
            tenant_id,
        )
        fila = await conn.fetchrow(
            f"""
            SELECT usado FROM formulario_cupo_uso WHERE tenant_id = $1 AND mes = {_MES_SQL} FOR UPDATE
            """,
            tenant_id,
        )
        antes = int(fila["usado"])
        if antes + cantidad > cupo:
            return False, antes, antes
        await conn.execute(
            f"UPDATE formulario_cupo_uso SET usado = usado + $2 WHERE tenant_id = $1 AND mes = {_MES_SQL}",
            tenant_id,
            cantidad,
        )
        return True, antes, antes + cantidad


async def liberar_cupo(tenant_id: UUID, cantidad: int) -> None:
    if cantidad <= 0:
        return
    await execute(
        f"""
        UPDATE formulario_cupo_uso SET usado = GREATEST(0, usado - $2)
         WHERE tenant_id = $1 AND mes = {_MES_SQL}
        """,
        tenant_id,
        cantidad,
    )


async def avisar_cupo(tenant_id: UUID, antes: int, despues: int, cupo: int) -> None:
    """Alerta al owner al cruzar el 80 % y al llegar al 100 % (una vez por mes y umbral). Nunca lanza."""
    try:
        cruzo_80, llego_100 = avisos_de_cupo(antes, despues, cupo)
        if not (cruzo_80 or llego_100):
            return
        from realtime import avisar_gerencia

        for activo, columna, titulo, mensaje in (
            (cruzo_80, "aviso_80", "Formularios: 80 % del cupo", "Ya usaste el 80 % de tus mensajes de formularios de este mes."),
            (llego_100, "aviso_100", "Formularios: cupo agotado", "Usaste todos tus mensajes de formularios de este mes. Podrás volver a enviar el mes que viene."),
        ):
            if not activo:
                continue
            marcado = await fetch_value(
                f"""
                UPDATE formulario_cupo_uso SET {columna} = true
                 WHERE tenant_id = $1 AND mes = {_MES_SQL} AND {columna} = false
                RETURNING 1
                """,
                tenant_id,
            )
            if marcado:
                await avisar_gerencia(tenant_id, "formularios_cupo", titulo, mensaje, {"cupo": cupo, "usado": despues})
    except Exception:  # noqa: BLE001
        log.exception("No se pudo avisar del cupo de formularios (tenant %s)", tenant_id)
