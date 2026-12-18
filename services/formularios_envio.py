"""
Envío de formularios por WhatsApp desde la línea de la cuenta global.

Salvaguardas (la línea es de OperativAI y Meta mide su calidad):
  - interruptor maestro + plantilla aprobada (`FORMS_ENVIO_ACTIVO`, `FORMS_PLANTILLA_GLOBAL`);
  - declaración obligatoria de permiso de los destinatarios (se guarda como evidencia);
  - tope por envío y por día, y cupo mensual del negocio reservado ANTES de enviar
    (un fallo lo libera);
  - nunca a quien pidió la baja (`formulario_bajas`, o la baja del agente del negocio);
  - el mensaje nombra al negocio y el enlace lleva un token de un solo uso.

Nunca se escribe en el log un teléfono ni el contenido de una respuesta.
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
from typing import Any
from uuid import UUID

from fastapi import HTTPException, status

from config import settings
from services import cuenta_global_wa, formularios
from services.agente import bajas
from services.avisos_cita_reglas import EstadoTelefono, clasificar_telefono
from services.formularios_reglas import TEXTO_DECLARACION_VERSION
from services.whatsapp import ProveedorWhatsAppError
from session import execute, fetch_all, fetch_value

log = logging.getLogger("operativai.formularios_envio")

IDIOMA = "es_MX"
# Texto fijo (no lo genera el modelo). Sin "ALTA": esta línea no atiende conversaciones.
ACUSE_BAJA = "Listo, no volveremos a enviarte formularios por este medio."
_CONCURRENCIA = 5
_BLANCOS = re.compile(r"\s+")

# Estados por destinatario que ve el portal.
ENVIADO, FALLIDO = "enviado", "fallido"
OMITIDO_BAJA, OMITIDO_REPETIDO, OMITIDO_TELEFONO = "omitido_baja", "omitido_repetido", "omitido_telefono"


def _error(codigo: str, mensaje: str, http: int = status.HTTP_409_CONFLICT, **extra: Any) -> HTTPException:
    return HTTPException(status_code=http, detail={"codigo": codigo, "mensaje": mensaje, **extra})


def _param(texto: str, maximo: int) -> str:
    """Parámetro de plantilla: una línea, sin espacios repetidos (Meta rechaza saltos y tabs)."""
    limpio = _BLANCOS.sub(" ", texto or "").strip()
    return limpio[: maximo - 1] + "…" if len(limpio) > maximo else limpio


def enlace_publico(slug: str, token: str) -> str:
    return f"{settings.BASE_URL_FRONTEND}/f/{slug}?t={token}"


def componentes_plantilla(negocio: str, titulo: str, enlace: str) -> list[dict[str, Any]]:
    textos = [_param(negocio, 60) or "Un negocio", _param(titulo, 60), enlace]
    return [{"type": "body", "parameters": [{"type": "text", "text": t} for t in textos]}]


def normalizar_destinatarios(telefonos: list[str]) -> tuple[list[str], list[str]]:
    """(E.164 únicos en orden, los que no se pudieron normalizar)."""
    validos: list[str] = []
    invalidos: list[str] = []
    vistos: set[str] = set()
    for crudo in telefonos:
        estado, e164 = clasificar_telefono(crudo)
        if estado is not EstadoTelefono.VALIDO or e164 is None:
            invalidos.append(crudo)
        elif e164 not in vistos:
            vistos.add(e164)
            validos.append(e164)
    return validos, invalidos


async def _telefonos_de_contactos(tenant_id: UUID, contacto_ids: list[UUID]) -> tuple[list[str], set[str]]:
    """Teléfonos de WhatsApp de contactos del negocio + los que están de baja en su agente."""
    if not contacto_ids:
        return [], set()
    filas = await fetch_all(
        "SELECT id, whatsapp_id FROM users WHERE tenant_id = $1 AND id = ANY($2::uuid[])",
        tenant_id,
        contacto_ids,
    )
    telefonos: list[str] = []
    de_baja: set[str] = set()
    for f in filas:
        estado, e164 = clasificar_telefono(f["whatsapp_id"] if f["whatsapp_id"] else None)
        if estado is not EstadoTelefono.VALIDO or e164 is None:
            continue
        telefonos.append(e164)
        if await bajas.esta_de_baja(tenant_id, "whatsapp", str(f["id"])):
            de_baja.add(e164)
    return telefonos, de_baja


async def _en_baja_global(telefonos: list[str]) -> set[str]:
    if not telefonos:
        return set()
    filas = await fetch_all("SELECT telefono FROM formulario_bajas WHERE telefono = ANY($1::text[])", telefonos)
    return {f["telefono"] for f in filas}


async def enviar(
    tenant_id: UUID,
    portal_user_id: UUID,
    formulario_id: UUID,
    *,
    contacto_ids: list[UUID],
    telefonos: list[str],
    declara_permiso: bool,
) -> dict[str, Any]:
    cupo = formularios.exigir_habilitado(tenant_id)
    if not (settings.FORMS_ENVIO_ACTIVO and settings.FORMS_PLANTILLA_GLOBAL):
        raise _error(
            "envio_no_disponible",
            "El envío por WhatsApp aún no está disponible. Puedes compartir el enlace del formulario.",
            status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    if not declara_permiso:
        raise _error(
            "falta_declaracion",
            "Debes confirmar que tienes permiso de estas personas para escribirles por WhatsApp",
            status.HTTP_422_UNPROCESSABLE_ENTITY,
        )
    formulario = await formularios.obtener(tenant_id, formulario_id)
    if formulario["estado"] != "publicado":
        raise _error("formulario_no_publicado", "Publica el formulario antes de enviarlo")

    # --- destinatarios ---
    de_crm, de_baja_negocio = await _telefonos_de_contactos(tenant_id, contacto_ids)
    pegados, invalidos = normalizar_destinatarios(telefonos)
    todos, _ = normalizar_destinatarios(de_crm + pegados)
    if not todos and not invalidos:
        raise _error("sin_destinatarios", "Elige al menos un destinatario", status.HTTP_422_UNPROCESSABLE_ENTITY)
    if len(todos) + len(invalidos) > settings.FORMS_LIMITE_DESTINATARIOS_ENVIO:
        raise _error(
            "demasiados_destinatarios",
            f"Máximo {settings.FORMS_LIMITE_DESTINATARIOS_ENVIO} destinatarios por envío",
            status.HTTP_422_UNPROCESSABLE_ENTITY,
        )

    resultados: list[dict[str, str]] = [{"telefono": t, "estado": OMITIDO_TELEFONO} for t in invalidos]
    de_baja = de_baja_negocio | await _en_baja_global(todos)
    ya_enviados = {
        f["telefono"]
        for f in await fetch_all(
            """
            SELECT telefono FROM formulario_envios
             WHERE formulario_id = $1 AND telefono = ANY($2::text[]) AND estado IN ('pendiente','enviado','respondido')
            """,
            formulario_id,
            todos,
        )
    }
    a_enviar: list[str] = []
    for t in todos:
        if t in de_baja:
            resultados.append({"telefono": t, "estado": OMITIDO_BAJA})
        elif t in ya_enviados:
            resultados.append({"telefono": t, "estado": OMITIDO_REPETIDO})
        else:
            a_enviar.append(t)
    if not a_enviar:
        return {"resultados": resultados, "enviados": 0, "fallidos": 0, "cupo": await formularios.estado_cupo(tenant_id)}

    # --- tope diario del negocio ---
    hoy = await fetch_value(
        "SELECT COUNT(*) FROM formulario_envios WHERE tenant_id = $1 AND creado_en > NOW() - INTERVAL '24 hours'",
        tenant_id,
    )
    if hoy + len(a_enviar) > settings.FORMS_LIMITE_ENVIOS_DIA:
        raise _error(
            "limite_diario",
            "Alcanzaste el límite de envíos de las últimas 24 horas. Intenta más tarde.",
            status.HTTP_429_TOO_MANY_REQUESTS,
        )

    # --- cupo mensual ---
    ok, antes, despues = await formularios.reservar_cupo(tenant_id, len(a_enviar), cupo)
    if not ok:
        raise _error(
            "cupo_agotado",
            f"Te quedan {max(0, cupo - antes)} mensajes este mes y quieres enviar {len(a_enviar)}",
            restante=max(0, cupo - antes),
        )

    await execute(
        """
        INSERT INTO formulario_optin_declaraciones (tenant_id, formulario_id, portal_user_id, destinatarios, texto_version)
        VALUES ($1, $2, $3, $4, $5)
        """,
        tenant_id,
        formulario_id,
        portal_user_id,
        len(a_enviar),
        TEXTO_DECLARACION_VERSION,
    )
    negocio = await fetch_value("SELECT name FROM tenants WHERE id = $1", tenant_id) or ""

    try:
        proveedor = await cuenta_global_wa.obtener_proveedor_global()
    except ProveedorWhatsAppError:
        await formularios.liberar_cupo(tenant_id, len(a_enviar))
        raise _error(
            "envio_no_disponible",
            "No se pudo preparar el envío. Intenta más tarde.",
            status.HTTP_503_SERVICE_UNAVAILABLE,
        ) from None

    sem = asyncio.Semaphore(_CONCURRENCIA)

    async def _uno(telefono: str) -> dict[str, str]:
        token = secrets.token_urlsafe(24)
        envio_id = await fetch_value(
            """
            INSERT INTO formulario_envios (formulario_id, tenant_id, telefono, token)
            VALUES ($1, $2, $3, $4) RETURNING id
            """,
            formulario_id,
            tenant_id,
            telefono,
            token,
        )
        async with sem:
            try:
                res = await proveedor.enviar_plantilla_con_componentes(
                    telefono,
                    settings.FORMS_PLANTILLA_GLOBAL,
                    IDIOMA,
                    componentes_plantilla(negocio, formulario["titulo"], enlace_publico(formulario["slug"], token)),
                )
            except Exception as e:  # noqa: BLE001 - un destinatario no frena al resto
                codigo = getattr(e, "status_code", None)
                log.warning("Envío de formulario fallido (estado %s, tipo %s)", codigo, type(e).__name__)
                await execute(
                    "UPDATE formulario_envios SET estado = 'fallido', motivo = $2 WHERE id = $1",
                    envio_id,
                    "error_proveedor",
                )
                await formularios.liberar_cupo(tenant_id, 1)
                return {"telefono": telefono, "estado": FALLIDO}
        await execute(
            "UPDATE formulario_envios SET estado = 'enviado', mensaje_id = $2, enviado_en = NOW() WHERE id = $1",
            envio_id,
            res.id_mensaje,
        )
        return {"telefono": telefono, "estado": ENVIADO}

    hechos = await asyncio.gather(*(_uno(t) for t in a_enviar))
    resultados.extend(hechos)
    await formularios.avisar_cupo(tenant_id, antes, despues, cupo)
    return {
        "resultados": resultados,
        "enviados": sum(1 for r in hechos if r["estado"] == ENVIADO),
        "fallidos": sum(1 for r in hechos if r["estado"] == FALLIDO),
        "cupo": await formularios.estado_cupo(tenant_id),
    }


async def listar_envios(tenant_id: UUID, formulario_id: UUID, limite: int = 100) -> list[dict[str, Any]]:
    await formularios.obtener(tenant_id, formulario_id)
    filas = await fetch_all(
        """
        SELECT id, telefono, estado, motivo, creado_en, enviado_en, respondido_en
          FROM formulario_envios WHERE tenant_id = $1 AND formulario_id = $2
         ORDER BY creado_en DESC LIMIT $3
        """,
        tenant_id,
        formulario_id,
        max(1, min(limite, 500)),
    )
    return [dict(f) for f in filas]


# ------------------------------------------------------------
# Bajas en la línea global
# ------------------------------------------------------------
async def procesar_baja_entrante(evento: dict[str, Any], phone_number_id: str) -> bool:
    """
    Gancho del webhook de NeuroAPI. Si alguien que recibió un formulario en las últimas
    72 h escribe a la línea global una palabra de baja, se registra en `formulario_bajas`
    y se le contesta el acuse (la ventana de 24 h está abierta porque escribió él).
    True = el mensaje se consumió (no llega al agente del tenant de la línea). Nunca lanza.
    """
    try:
        from services import respuesta_cuenta_global as rcg

        remitente = rcg.extraer_remitente(evento)
        if not remitente:
            return False
        texto = _texto_entrante(evento)
        palabra = bajas.palabra_de_baja(texto)
        if palabra is None:
            return False
        tenant_global = rcg._tenant_global()
        if tenant_global is None or not await rcg._es_linea_global(tenant_global, phone_number_id):
            return False
        variantes = ["+" + v for v in rcg.variantes_digitos(remitente)]
        telefono = await fetch_value(
            """
            SELECT telefono FROM formulario_envios
             WHERE telefono = ANY($1::text[]) AND estado IN ('enviado','respondido')
               AND enviado_en > NOW() - INTERVAL '72 hours'
             LIMIT 1
            """,
            variantes,
        )
        if telefono is None:
            return False
        await execute(
            "INSERT INTO formulario_bajas (telefono, palabra) VALUES ($1, $2) ON CONFLICT (telefono) DO NOTHING",
            telefono,
            palabra,
        )
        await cuenta_global_wa.enviar_texto_global(telefono, ACUSE_BAJA)
        return True
    except Exception:  # noqa: BLE001
        log.exception("Falló el registro de baja de formularios; el mensaje sigue su flujo")
        return False


def _texto_entrante(evento: dict[str, Any]) -> str | None:
    fuentes: list[dict[str, Any]] = []
    for entrada in evento.get("entry") or []:
        for cambio in (entrada.get("changes") or []) if isinstance(entrada, dict) else []:
            valor = cambio.get("value") if isinstance(cambio, dict) else None
            if isinstance(valor, dict):
                fuentes.append(valor)
    if isinstance(evento.get("data"), dict):
        fuentes.append(evento["data"])
    fuentes.append(evento)
    for f in fuentes:
        for m in f.get("messages") or []:
            if isinstance(m, dict):
                cuerpo = (m.get("text") or {}).get("body") if isinstance(m.get("text"), dict) else m.get("text")
                if isinstance(cuerpo, str):
                    return cuerpo
    return None
