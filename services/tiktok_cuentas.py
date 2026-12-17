"""
Cuentas de TikTok: estado, vinculación, gating, desconexión e interruptor del
agente (spec 002, T3: RF-1 a RF-7, RF-22; plan §7).

Una cuenta de TikTok pertenece a UN negocio y a UN `account_id` activo a la vez
(dos índices únicos parciales en `tiktok_cuentas`). Aquí viven:

  - el gating de las rutas (`exigir_tiktok`), como dependencias de FastAPI para
    que 403 -> 402 -> 503 -> 409 -> 422/404 se cumpla en ese orden (un 422 de
    validación del cuerpo nunca sale antes que un 402);
  - la vinculación en dos pasos: `iniciar_vinculacion` (sesión + `auth_url`) y
    `confirmar_vinculacion`, donde el SERVIDOR pregunta a NeuroAPI quién se
    autorizó: el navegador no aporta ni negocio ni cuenta (RF-4 CA1/CA2);
  - el alta/reemplazo (`vincular_cuenta`) con los dos candados de
    `instagram_neuroapi.vincular_desde_proveedor` y la misma regla de
    `numeros_reglas.evaluar_alta`: una cuenta activa de OTRO negocio se
    rechaza como si no existiera y cuenta para el bloqueo de 5 intentos en 24 h
    que se comparte con WhatsApp e Instagram.

Nada de lo que llega del cliente elige `tenant_id` ni `account_id` (NF1, NF17 CA2).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal, Mapping, Optional
from uuid import UUID

import asyncpg
from fastapi import Depends, HTTPException

from config import settings
from deps import UsuarioActual, usuario_actual
from services import tiktok_cliente
from services.tiktok_agente import cerrar_pendientes  # noqa: F401  (también lo usan los tests de cuentas)
from services import tiktok_reglas as reglas
from services import tiktok_salud as salud
from services.numeros_bitacora import Autor
from services.numeros_reglas import VENTANA_INTENTOS, evaluar_alta
from services.numeros_whatsapp import lanzar_rechazo_alta, registrar_intento_ajeno
from services.tiktok_cliente import ErrorProveedor, MecanismoNoConfirmado, SelectorNoConfigurado
from session import conexion, execute, fetch_one, fetch_value, transaccion

logger = logging.getLogger(__name__)

FAMILIA = "tiktok"

# Si el reclamo de una confirmación lleva más de esto sin cerrarse (proceso caído), otra puede tomarla.
_RECLAMO_CADUCA = timedelta(seconds=60)
_MAX_LARGO_STATE = 512
_MAX_LARGO_NOMBRE = 100

MENSAJE_REVOCAR = (
    "Dejamos de aceptar eventos de esa cuenta de TikTok. Para retirar el acceso por completo, "
    "revócalo también en la configuración de TikTok (Seguridad y permisos): OperativAI no puede "
    "revocarlo por ti."
)

# Lo que el portal muestra de una sesión de vinculación según su código (sin pistas sobre otros negocios).
MENSAJES_SESION: dict[str, str] = {
    "cuenta_tiktok_no_encontrada": "No encontramos esa cuenta de TikTok. Revisa que sea la correcta e inténtalo de nuevo.",
    "cuenta_tiktok_ya_vinculada": "Esa cuenta de TikTok ya está vinculada a tu negocio.",
    "tiktok_cuenta_no_confirmada": "No pudimos confirmar tu cuenta de TikTok. Inténtalo de nuevo.",
    "tiktok_autorizacion_cancelada": "Cancelaste la autorización en TikTok. Puedes volver a intentarlo.",
    "tiktok_sesion_expirada": "La autorización caducó. Vuelve a vincular tu cuenta de TikTok.",
    "demasiados_intentos": "Hiciste demasiados intentos. Espera un poco antes de volver a intentarlo.",
}


# ============================================================ respuestas de error (únicas)


def error_modulo() -> HTTPException:
    return HTTPException(
        status_code=402,
        detail={
            "codigo": "modulo_desactivado",
            "modulo": FAMILIA,
            "mensaje": "TikTok no está incluido en tu plan. Mejora tu plan para usarlo.",
        },
    )


def respuesta_no_disponible() -> HTTPException:
    """
    El 503 del canal apagado o sin configurar. Es la ÚNICA fuente de esta
    respuesta: el negocio B del modo «una cuenta por clave» recibe exactamente
    la misma, byte a byte (RF-1 CA11, NF17 CA7).
    """
    return HTTPException(
        status_code=503,
        detail={"codigo": "tiktok_no_configurado", "mensaje": "TikTok no está disponible por ahora"},
    )


def error_sin_cuenta() -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={"codigo": "tiktok_sin_cuenta", "mensaje": "Primero vincula tu cuenta de TikTok."},
    )


def _http_vinculacion(error: Exception) -> HTTPException:
    """Un fallo de NeuroAPI al vincular es 502 en español (RF-3 CA6); la clave de plataforma y el selector, 503."""
    http = salud.a_http(error)
    if http.status_code in (409, 429):
        return HTTPException(status_code=502, detail=http.detail)
    return http


def _error_vinculacion_no_disponible() -> HTTPException:
    return HTTPException(
        status_code=502,
        detail={
            "codigo": "tiktok_vinculacion_no_disponible",
            "mensaje": "No pudimos iniciar la vinculación con TikTok. Inténtalo de nuevo en unos minutos.",
        },
    )


# ============================================================ plan, canal y cuenta


async def plan_incluye(tenant_id: UUID) -> bool:
    """La familia `tiktok` está en el plan que rige hoy al negocio (se lee en cada petición, RF-1 CA3)."""
    familias = await fetch_value("SELECT familias FROM limites_efectivos($1)", tenant_id)
    return FAMILIA in (familias or ())


async def canal_disponible_para(tenant_id: UUID) -> bool:
    """
    `tiktok_disponible` y, solo en el modo «una cuenta por clave» (NF17 CA7), que
    la única cuenta activa de la plataforma no sea de OTRO negocio.
    """
    if not settings.tiktok_disponible:
        return False
    if settings.TIKTOK_UNA_CUENTA_POR_CLAVE is True:
        ocupada_por_otro = await fetch_value(
            "SELECT 1 FROM tiktok_cuentas WHERE estado = 'activa' AND tenant_id <> $1 LIMIT 1", tenant_id
        )
        if ocupada_por_otro:
            return False
    return True


async def cuenta_activa(tenant_id: UUID) -> Optional[asyncpg.Record]:
    return await fetch_one(
        "SELECT * FROM tiktok_cuentas WHERE tenant_id = $1 AND estado = 'activa'", tenant_id
    )


# ============================================================ gating (RF-1 CA1)

MODOS = frozenset({"canal", "lectura_proveedor", "escritura_proveedor", "solo_cuenta", "probar", "salida"})


@dataclass
class ContextoTikTok:
    tenant_id: UUID
    usuario: UsuarioActual
    cuenta: Optional[asyncpg.Record] = None


def exigir_tiktok(modo: str):
    """
    Dependencia de FastAPI. El rol (403) lo ponen antes `negocio_actual` y
    `gerencia_actual`; esta hace el resto, en orden:

      canal                 familia (402) -> canal (503)                      vincular, confirmar
      lectura_proveedor /
      escritura_proveedor   familia -> canal -> cuenta (409)                   listar, responder, ocultar, reintentar webhook
      solo_cuenta           familia -> cuenta (sin mirar el canal)            interruptor del agente
      probar                familia (sin canal ni cuenta)                     «Probar agente»
      salida                nada (exentas, D17)                               desconectar, borrar datos
    """
    if modo not in MODOS:
        raise ValueError(f"Modo de gating desconocido: {modo!r}")

    async def _dependencia(usuario: UsuarioActual = Depends(usuario_actual)) -> ContextoTikTok:
        tenant_id = usuario.tenant_id
        if tenant_id is None:
            raise HTTPException(status_code=409, detail="El usuario no tiene un negocio asociado todavía")
        contexto = ContextoTikTok(tenant_id=tenant_id, usuario=usuario)
        if modo == "salida":
            return contexto
        if not await plan_incluye(tenant_id):
            raise error_modulo()
        if modo == "probar":
            return contexto
        if modo != "solo_cuenta" and not await canal_disponible_para(tenant_id):
            raise respuesta_no_disponible()
        if modo == "canal":
            return contexto
        contexto.cuenta = await cuenta_activa(tenant_id)
        if contexto.cuenta is None:
            raise error_sin_cuenta()
        return contexto

    return _dependencia


# ============================================================ estado (lectura pura)


def _sesion_visible(sesion: Optional[Mapping[str, Any]], ahora: datetime) -> Optional[dict[str, Any]]:
    if sesion is None:
        return None
    estado, codigo = sesion["estado"], sesion["codigo"]
    if estado == "pendiente" and sesion["expira_en"] <= ahora:
        estado, codigo = "expirada", "tiktok_sesion_expirada"
    elif estado == "cancelada":
        codigo = codigo or "tiktok_autorizacion_cancelada"
    return {
        "estado": estado,
        "resultado": sesion["resultado"],
        "codigo": codigo,
        "mensaje": MENSAJES_SESION.get(codigo or ""),
    }


async def estado(tenant_id: UUID, ahora: datetime) -> dict[str, Any]:
    """
    Estado de TikTok del negocio autenticado. Nunca llama al proveedor. Sin la
    familia no trae ningún dato de cuenta, aunque exista una (RF-1 CA2).
    """
    incluido = await plan_incluye(tenant_id)
    disponible = await canal_disponible_para(tenant_id)
    if not incluido:
        return {"incluido_en_plan": False, "disponible": disponible}

    cuenta = await cuenta_activa(tenant_id)
    sesion = await fetch_one(
        """
        SELECT estado, resultado, codigo, expira_en FROM tiktok_sesiones
         WHERE tenant_id = $1 AND estado <> 'reemplazada'
         ORDER BY creada_en DESC LIMIT 1
        """,
        tenant_id,
    )
    visible = _sesion_visible(sesion, ahora)
    if cuenta is not None:
        situacion = "requiere_atencion" if cuenta["atencion_motivo"] else "vinculada"
    elif visible is not None and visible["estado"] == "pendiente":
        situacion = "pendiente"
    else:
        situacion = "sin_vincular"
    return {
        "incluido_en_plan": True,
        "disponible": disponible,
        "estado": situacion,
        "motivo_atencion": cuenta["atencion_motivo"] if cuenta is not None else None,
        "cuenta": (
            {
                "nombre_visible": cuenta["nombre_visible"],
                "agente_activo": cuenta["agente_activo"],
                "vinculada_en": cuenta["vinculada_en"].isoformat(),
                "webhook_registrado": cuenta["webhook_registrado_en"] is not None,
            }
            if cuenta is not None
            else None
        ),
        "sesion": visible,
        "mensajes_directos": "activos" if settings.TIKTOK_DMS_ACTIVOS is True else "pendiente_aprobacion",
        "responder_a_respuestas": settings.TIKTOK_RESPONDER_A_RESPUESTAS is True,
        "max_caracteres_respuesta": settings.TIKTOK_RESPUESTA_MAX_CARACTERES,
    }


# ============================================================ intentos ajenos (contador compartido)


async def _intentos_recientes(conn: asyncpg.Connection, tenant_id: UUID, ahora: datetime) -> list[datetime]:
    filas = await conn.fetch(
        "SELECT creado_en FROM intentos_alta_ajena WHERE tenant_id = $1 AND creado_en > $2",
        tenant_id, ahora - VENTANA_INTENTOS,
    )
    return [f["creado_en"] for f in filas]


# ============================================================ iniciar la vinculación (RF-3)


async def iniciar_vinculacion(tenant_id: UUID, ahora: datetime) -> dict[str, str]:
    """429 sin llamar a NeuroAPI si el negocio está bloqueado; si no, sesión pendiente + `auth_url`."""
    async with conexion() as conn:
        intentos = await _intentos_recientes(conn, tenant_id, ahora)
    decision = evaluar_alta(
        intentos_recientes=intentos, ahora=ahora, plazas_usadas=0, tope=None, relacion_numero="libre"
    )
    if not decision.permitido:
        lanzar_rechazo_alta(decision, ahora)

    # La dirección de retorno la fija el servidor: ningún dato del cliente la influye (CA1).
    return_url = f"{settings.BASE_URL_FRONTEND}/canales?tiktok=retorno"
    cliente = tiktok_cliente.obtener_cliente()
    try:
        auth = await salud.llamar(None, reglas.ENDPOINT_AUTH_URL, cliente.crear_auth_url(return_url), ahora)
    except (ErrorProveedor, SelectorNoConfigurado) as error:
        raise _http_vinculacion(error)

    url = reglas.url_https(getattr(auth, "auth_url", None))
    state = getattr(auth, "state", None)
    if url is None or not isinstance(state, str) or not state or len(state) > _MAX_LARGO_STATE:
        logger.warning("NeuroAPI devolvió una respuesta de vinculación inservible (tenant=%s)", tenant_id)
        raise _error_vinculacion_no_disponible()

    async with transaccion() as conn:
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1::text))", str(tenant_id))
        await conn.execute(
            "UPDATE tiktok_sesiones SET estado = 'reemplazada', cerrada_en = $2 "
            "WHERE tenant_id = $1 AND estado = 'pendiente'",
            tenant_id, ahora,
        )
        await conn.execute(
            """
            INSERT INTO tiktok_sesiones (tenant_id, state, estado, creada_en, expira_en)
            VALUES ($1, $2, 'pendiente', $3, $4)
            """,
            tenant_id, state, ahora, ahora + timedelta(minutes=settings.TIKTOK_SESION_MINUTOS),
        )
    return {"auth_url": url}


# ============================================================ confirmar la vinculación (RF-4)


async def _cerrar_sesion(
    sesion_id: Any,
    estado_nuevo: str,
    ahora: datetime,
    *,
    codigo: Optional[str] = None,
    resultado: Optional[str] = None,
    conn: Optional[asyncpg.Connection] = None,
) -> None:
    consulta = (
        "UPDATE tiktok_sesiones SET estado = $2, codigo = $3, resultado = $4, cerrada_en = $5 WHERE id = $1"
    )
    args = (sesion_id, estado_nuevo, codigo, resultado, ahora)
    if conn is not None:
        await conn.execute(consulta, *args)
    else:
        await execute(consulta, *args)


async def _liberar_reclamo(sesion_id: Any) -> None:
    await execute("UPDATE tiktok_sesiones SET cerrada_en = NULL WHERE id = $1 AND estado = 'pendiente'", sesion_id)


def _account_id_verificable(valor: Any) -> Optional[str]:
    if not isinstance(valor, str):
        return None
    limpio = valor.strip()
    if not limpio or len(limpio) > reglas.MAX_LARGO_ID:
        return None
    return limpio


async def confirmar_vinculacion(tenant_id: UUID, usuario: UsuarioActual, ahora: datetime) -> dict[str, Any]:
    """
    Cierra la vinculación pendiente del negocio. El cliente no aporta ningún dato:
    el `account_id` sale de la consulta del servidor a NeuroAPI (puerta N1).
    La sesión es de un solo uso: se «reclama» con un UPDATE atómico y una segunda
    confirmación del mismo `state` no encuentra nada que reclamar.
    """
    async with transaccion() as conn:
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1::text))", str(tenant_id))
        await conn.execute(
            "UPDATE tiktok_sesiones SET estado = 'expirada', codigo = 'tiktok_sesion_expirada', cerrada_en = $2 "
            "WHERE tenant_id = $1 AND estado = 'pendiente' AND expira_en <= $2",
            tenant_id, ahora,
        )
        sesion = await conn.fetchrow(
            """
            UPDATE tiktok_sesiones SET cerrada_en = $2
             WHERE id = (SELECT id FROM tiktok_sesiones
                          WHERE tenant_id = $1 AND estado = 'pendiente'
                            AND (cerrada_en IS NULL OR cerrada_en < $3)
                          ORDER BY creada_en DESC LIMIT 1)
         RETURNING id, state
            """,
            tenant_id, ahora, ahora - _RECLAMO_CADUCA,
        )
    if sesion is None:
        return await estado(tenant_id, ahora)

    cliente = tiktok_cliente.obtener_cliente()
    try:
        auth = await salud.llamar(
            None, reglas.ENDPOINT_AUTH_URL, cliente.consultar_autorizacion(sesion["state"]), ahora
        )
    except MecanismoNoConfirmado:
        await _cerrar_sesion(sesion["id"], "fallida", ahora, codigo="tiktok_cuenta_no_confirmada")
        return await estado(tenant_id, ahora)
    except (ErrorProveedor, SelectorNoConfigurado) as error:
        await _liberar_reclamo(sesion["id"])
        raise _http_vinculacion(error)
    except Exception:
        await _liberar_reclamo(sesion["id"])
        raise

    if getattr(auth, "cancelada", False):
        await _cerrar_sesion(sesion["id"], "cancelada", ahora, codigo="tiktok_autorizacion_cancelada")
        return await estado(tenant_id, ahora)
    if not getattr(auth, "autorizada", False):
        await _liberar_reclamo(sesion["id"])
        return await estado(tenant_id, ahora)

    account_id = _account_id_verificable(getattr(auth, "account_id", None))
    if account_id is None:
        await _cerrar_sesion(sesion["id"], "fallida", ahora, codigo="tiktok_cuenta_no_confirmada")
        return await estado(tenant_id, ahora)
    nombre = getattr(auth, "nombre_visible", None)
    nombre = nombre.strip()[:_MAX_LARGO_NOMBRE] if isinstance(nombre, str) and nombre.strip() else None

    try:
        cuenta = await vincular_cuenta(tenant_id, sesion["id"], account_id, nombre, usuario, ahora)
    except Exception:
        await _liberar_reclamo(sesion["id"])
        raise
    if cuenta is not None:
        try:
            await registrar_webhook_de(cuenta, ahora)
        except (ErrorProveedor, SelectorNoConfigurado):
            pass  # ya quedó `webhook_no_registrado` con su alerta; la cuenta sigue vinculada (CA7)
    return await estado(tenant_id, ahora)


async def _relacion_con_cuenta(
    conn: asyncpg.Connection, tenant_id: UUID, account_id: str
) -> Literal["libre", "propio", "ajeno"]:
    duenos = await conn.fetch(
        "SELECT tenant_id FROM tiktok_cuentas WHERE account_id = $1 AND estado = 'activa'", account_id
    )
    if any(d["tenant_id"] != tenant_id for d in duenos):
        return "ajeno"
    return "propio" if duenos else "libre"


async def vincular_cuenta(
    tenant_id: UUID,
    sesion_id: Any,
    account_id: str,
    nombre: Optional[str],
    usuario: UsuarioActual,
    ahora: datetime,
) -> Optional[asyncpg.Record]:
    """
    Alta o reemplazo en UNA transacción con el candado del negocio y el de la
    cuenta. Devuelve la fila de la cuenta nueva si se vinculó (hay que registrar
    su webhook) o None si no (propia ya vinculada, ajena o bloqueo). El
    resultado queda en la sesión.
    """
    autor = Autor.gerencia(usuario.id, usuario.email)
    async with transaccion() as conn:
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1::text))", str(tenant_id))
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1::text))", f"tiktok:{account_id}")
        intentos = await _intentos_recientes(conn, tenant_id, ahora)
        relacion = await _relacion_con_cuenta(conn, tenant_id, account_id)
        decision = evaluar_alta(
            intentos_recientes=intentos, ahora=ahora, plazas_usadas=0, tope=None, relacion_numero=relacion
        )
        if not decision.permitido:
            if decision.cuenta_como_intento:
                await registrar_intento_ajeno(
                    conn, tenant_id, account_id, autor, ahora, len(intentos), canal="tiktok"
                )
            if decision.estado_http == 409:  # propia: ni se duplica ni cuenta como intento (RF-5 CA3)
                await _cerrar_sesion(
                    sesion_id, "completada", ahora, codigo="cuenta_tiktok_ya_vinculada",
                    resultado="propio", conn=conn,
                )
            elif decision.estado_http == 404:
                await _cerrar_sesion(
                    sesion_id, "fallida", ahora, codigo="cuenta_tiktok_no_encontrada", conn=conn
                )
            else:
                await _cerrar_sesion(sesion_id, "fallida", ahora, codigo="demasiados_intentos", conn=conn)
            return None

        try:
            # Punto de guardado: si el índice único salta, A vuelve a quedar activa (RF-6 CA5).
            async with conn.transaction():
                anteriores = await conn.fetch(
                    """
                    UPDATE tiktok_cuentas
                       SET estado = 'reemplazada', cerrada_en = $2, atencion_motivo = NULL,
                           atencion_en = NULL, atencion_por_401 = false
                     WHERE tenant_id = $1 AND estado = 'activa'
                 RETURNING id
                    """,
                    tenant_id, ahora,
                )
                for anterior in anteriores:
                    await cerrar_pendientes(conn, tenant_id, anterior["id"], "cuenta_inactiva", ahora)
                cuenta = await conn.fetchrow(
                    """
                    INSERT INTO tiktok_cuentas (tenant_id, account_id, nombre_visible, estado,
                                                agente_activo, vinculada_en)
                    VALUES ($1, $2, $3, 'activa', false, $4)
                    RETURNING *
                    """,
                    tenant_id, account_id, nombre, ahora,
                )
        except asyncpg.UniqueViolationError:
            await registrar_intento_ajeno(conn, tenant_id, account_id, autor, ahora, len(intentos), canal="tiktok")
            await _cerrar_sesion(
                sesion_id, "fallida", ahora, codigo="cuenta_tiktok_no_encontrada", conn=conn
            )
            return None
        await _cerrar_sesion(sesion_id, "completada", ahora, resultado="vinculada", conn=conn)
        return cuenta


# ============================================================ webhook propio (RF-4 CA5-CA8)


def webhook_url() -> str:
    return f"{settings.BASE_URL_BACKEND}/api/canales/tiktok/webhook"


async def registrar_webhook_de(cuenta: Mapping[str, Any], ahora: datetime) -> bool:
    """
    Registra el webhook propio de la cuenta si NeuroAPI aún no lo tiene (`GET
    /webhooks` antes, para no duplicar). Si falla marca `webhook_no_registrado`
    (con su alerta única) y relanza. Si funciona, limpia ese motivo.
    """
    cliente = tiktok_cliente.obtener_cliente()
    url = webhook_url()
    try:
        existentes = await salud.llamar(None, reglas.ENDPOINT_WEBHOOKS, cliente.listar_webhooks(), ahora)
        ya_esta = any(w.account_id == cuenta["account_id"] and w.url == url for w in existentes or [])
        if not ya_esta:
            await salud.llamar(
                None,
                reglas.ENDPOINT_WEBHOOKS_API,
                cliente.registrar_webhook(cuenta["account_id"], url, settings.NEUROAPI_TIKTOK_WEBHOOK_SECRET),
                ahora,
            )
    except (ErrorProveedor, SelectorNoConfigurado):
        await salud.marcar_atencion(cuenta, "webhook_no_registrado", False, ahora)
        raise
    await execute("UPDATE tiktok_cuentas SET webhook_registrado_en = $2 WHERE id = $1", cuenta["id"], ahora)
    await salud.limpiar_atencion(cuenta["id"], ("webhook_no_registrado",))
    return True


async def reintentar_webhook(tenant_id: UUID, ahora: datetime) -> dict[str, Any]:
    cuenta = await cuenta_activa(tenant_id)
    if cuenta is None:
        raise error_sin_cuenta()
    try:
        await registrar_webhook_de(cuenta, ahora)
    except (ErrorProveedor, SelectorNoConfigurado) as error:
        raise salud.a_http(error)
    return await estado(tenant_id, ahora)


# `cerrar_pendientes` (cierre ansioso de las decisiones `pendiente`) vive con el resto de la
# máquina de estados en `services/tiktok_agente.py` (T7); se reexporta aquí para quien lo importaba.


# ============================================================ desconectar (RF-7) e interruptor (RF-22)


async def desconectar(tenant_id: UUID, ahora: datetime) -> dict[str, Any]:
    """Idempotente. No borra datos, no llama al proveedor y no exige familia ni canal (D17)."""
    async with transaccion() as conn:
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1::text))", str(tenant_id))
        cuenta = await conn.fetchrow(
            """
            UPDATE tiktok_cuentas
               SET estado = 'desconectada', cerrada_en = $2, atencion_motivo = NULL,
                   atencion_en = NULL, atencion_por_401 = false
             WHERE tenant_id = $1 AND estado = 'activa'
         RETURNING id
            """,
            tenant_id, ahora,
        )
        if cuenta is not None:
            await cerrar_pendientes(conn, tenant_id, cuenta["id"], "cuenta_inactiva", ahora)
    return {"desconectada": cuenta is not None, "mensaje": MENSAJE_REVOCAR}


async def cambiar_interruptor(
    tenant_id: UUID, usuario: UsuarioActual, valor: bool, ahora: datetime
) -> dict[str, Any]:
    """Enciende o apaga el agente de la cuenta activa; cada cambio real queda en la bitácora (RF-22 CA2)."""
    async with transaccion() as conn:
        cuenta = await conn.fetchrow(
            "SELECT id, agente_activo FROM tiktok_cuentas WHERE tenant_id = $1 AND estado = 'activa' FOR UPDATE",
            tenant_id,
        )
        if cuenta is None:
            raise error_sin_cuenta()
        if cuenta["agente_activo"] != valor:
            await conn.execute("UPDATE tiktok_cuentas SET agente_activo = $2 WHERE id = $1", cuenta["id"], valor)
            await conn.execute(
                """
                INSERT INTO tiktok_agente_cambios (tenant_id, cuenta_id, portal_user_id, valor, creado_en)
                VALUES ($1, $2, $3, $4, $5)
                """,
                tenant_id, cuenta["id"], usuario.id, valor, ahora,
            )
            if not valor:
                await cerrar_pendientes(conn, tenant_id, cuenta["id"], "agente_apagado", ahora)
    return {"agente_activo": valor}
