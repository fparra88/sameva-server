"""
Envío de WhatsApp, agnóstico de proveedor (patrón Adapter/Strategy).

Hoy el proveedor activo es NeuroAPI (`NeuroApiProvider`, WhatsApp Cloud API
oficial vía BSP). `MetaProvider` es el destino final: un stub vacío,
listo para completarse el día que se apruebe Acceso Avanzado, sin que
routers ni jobs tengan que cambiar una sola línea — solo `WHATSAPP_PROVIDER`
en el entorno.

Todo el código de negocio debe depender únicamente de `ProveedorWhatsApp`
(vía `obtener_proveedor()`), nunca de `NeuroApiProvider`
ni de `httpx` directamente. Eso es lo que hace que cambiar de proveedor sea
un cambio de variable de entorno y no una migración de código.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

import httpx
from fastapi import HTTPException, status

from config import settings

log = logging.getLogger("operativai.whatsapp")


# ============================================================
# Tipos comunes, sin forma propia de ningún proveedor
# ============================================================
@dataclass
class ResultadoEnvio:
    """Lo que le importa a quien llama, sin importar quién mandó el mensaje."""

    id_mensaje: str
    estado: str | None = None
    crudo: dict[str, Any] = field(default_factory=dict, repr=False)


class ProveedorWhatsAppError(Exception):
    """Error al hablar con la API del proveedor (HTTP, credenciales, etc)."""

    def __init__(
        self, mensaje: str, *, status_code: int | None = None, cuerpo: str | None = None
    ):
        self.mensaje = mensaje
        self.status_code = status_code
        # Cuerpo de la respuesta del proveedor (recortado). Spec 004: de ahí se
        # lee el código de Meta de un error de plantilla; nunca se muestra al usuario.
        self.cuerpo = cuerpo
        super().__init__(mensaje)


# Códigos de error de la Cloud API de Meta -> texto para quien usa el portal.
# Nunca se muestra el cuerpo crudo del proveedor.
_MENSAJES_META: dict[int, str] = {
    0: "WhatsApp rechazó la sesión del negocio. Reconecta el número en Canales.",
    3: "El número de WhatsApp no tiene permiso para enviar. Revisa la conexión en Canales.",
    10: "El número de WhatsApp no tiene permiso para enviar. Revisa la conexión en Canales.",
    100: "WhatsApp no aceptó el mensaje (datos no válidos). Revisa el contenido y el número del cliente.",
    190: "La conexión con WhatsApp expiró. Reconecta el número en Canales.",
    368: "Meta bloqueó temporalmente el envío de mensajes de este número.",
    130429: "Se alcanzó el límite de envío de WhatsApp. Espera un momento y reintenta.",
    130472: "El cliente forma parte de un experimento de Meta y no puede recibir este mensaje.",
    131000: "WhatsApp no pudo entregar el mensaje por un error temporal de Meta. Reintenta en unos minutos.",
    131005: "El número de WhatsApp no tiene permiso para enviar este mensaje. Revisa la conexión en Canales.",
    131008: "Al mensaje le falta un dato obligatorio.",
    131009: "El mensaje tiene un valor no válido para WhatsApp.",
    131016: "WhatsApp está saturado. Reintenta en unos minutos.",
    131021: "No se puede enviar un mensaje al mismo número de WhatsApp del negocio.",
    131026: "No se pudo entregar: el cliente no tiene WhatsApp, no aceptó los términos o usa una versión antigua.",
    131031: "La cuenta de WhatsApp Business está bloqueada o restringida por Meta.",
    131042: "Problema de pago en la cuenta de WhatsApp Business. Revisa el método de pago en Meta.",
    131045: "El número de WhatsApp no está registrado correctamente. Reconéctalo en Canales.",
    131047: "Pasaron más de 24 h desde el último mensaje del cliente. Envía una plantilla aprobada.",
    131048: "Meta limitó los mensajes de este número por detectar spam.",
    131049: "Meta no entregó el mensaje para proteger la experiencia del cliente. Reintenta más tarde.",
    131051: "WhatsApp no admite este tipo de archivo o mensaje.",
    131052: "WhatsApp no pudo descargar el archivo del cliente.",
    131053: "WhatsApp no pudo subir el archivo. Revisa formato y tamaño.",
    131056: "Demasiados mensajes seguidos al mismo cliente. Espera un momento y reintenta.",
    132000: "La plantilla necesita otra cantidad de variables.",
    132001: "La plantilla no existe o no está aprobada en ese idioma.",
    132007: "El texto de la plantilla incumple las políticas de WhatsApp.",
    132012: "Los valores de la plantilla no tienen el formato esperado.",
    132015: "La plantilla está pausada por baja calidad.",
    132016: "La plantilla está deshabilitada por baja calidad.",
    133010: "El número de WhatsApp no está registrado. Reconéctalo en Canales.",
}


def codigo_meta(cuerpo: str | None) -> int | None:
    """Extrae el código de error de Meta del cuerpo de NeuroAPI o de la Graph API."""
    if not cuerpo:
        return None
    try:
        data = json.loads(cuerpo)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    candidatos: list[Any] = [data.get("meta_code")]
    for nodo in (data.get("error"), (data.get("details") or {}).get("error") if isinstance(data.get("details"), dict) else None):
        if isinstance(nodo, dict):
            candidatos.append(nodo.get("code"))
    for c in candidatos:
        try:
            if c is not None:
                return int(c)
        except (TypeError, ValueError):
            continue
    return None


def a_http(e: ProveedorWhatsAppError) -> HTTPException:
    """Traduce un error de proveedor a una respuesta HTTP con sentido."""
    if e.status_code == 429:
        codigo = status.HTTP_429_TOO_MANY_REQUESTS
    else:
        # 401/403 son credencial nuestra, no del cliente; el resto, fallo del proveedor.
        codigo = status.HTTP_502_BAD_GATEWAY
    cod_meta = codigo_meta(e.cuerpo)
    detalle = _MENSAJES_META.get(cod_meta) if cod_meta is not None else None
    if detalle is None and cod_meta is not None:
        detalle = f"WhatsApp no pudo enviar el mensaje (código {cod_meta}). Reintenta o contacta a soporte."
    return HTTPException(status_code=codigo, detail=detalle or e.mensaje)


def cuerpo_media(
    destinatario: str,
    tipo: str,
    url: str,
    nombre: str | None = None,
    leyenda: str | None = None,
) -> dict[str, Any]:
    """
    Cuerpo de un mensaje de imagen o documento para NeuroAPI
    (`POST /messaging/send`), con el mismo shape mínimo que el de texto. La
    Graph API usa el mismo objeto `image`/`document`; solo le suma
    `messaging_product` y `recipient_type` (ver services/conversaciones.py).
    El archivo se referencia por `link`, que el proveedor descarga.
    """
    if tipo not in ("image", "document"):
        raise ValueError(f"tipo de media no soportado: {tipo!r}")
    media: dict[str, Any] = {"link": url}
    if leyenda:
        media["caption"] = leyenda
    if tipo == "document" and nombre:
        media["filename"] = nombre
    return {"to": destinatario, "type": tipo, tipo: media}


# ============================================================
# Interfaz común
# ============================================================
class ProveedorWhatsApp(ABC):
    """
    Contrato que cualquier proveedor de WhatsApp tiene que cumplir.

    Equivale al `IWhatsAppProvider` del patrón Adapter/Strategy: los
    nombres van en snake_case y sin el prefijo `I` para seguir la
    convención Python/PEP 8 del resto del backend, no una diferencia de
    diseño.
    """

    @abstractmethod
    async def enviar_mensaje(self, conversation_id: str, texto: str) -> ResultadoEnvio:
        """
        Manda texto libre dentro de una conversación ya abierta (ventana
        de 24h). `conversation_id` es el id que el proveedor asignó a esa
        conversación, no el teléfono del contacto.
        """
        ...

    async def enviar_media(
        self,
        destinatario: str,
        tipo: str,
        url: str,
        nombre: str | None = None,
        leyenda: str | None = None,
    ) -> ResultadoEnvio:
        """
        Manda una imagen (`tipo="image"`) o un documento (`tipo="document"`)
        que el proveedor descarga de `url` (HTTPS pública). No es abstracto:
        un proveedor sin soporte de media falla con un error controlado en
        vez de obligar a todos a implementarlo.
        """
        raise ProveedorWhatsAppError(
            f"{type(self).__name__} no soporta el envío de archivos"
        )

    @abstractmethod
    async def enviar_plantilla(
        self,
        destinatario: str,
        plantilla: str,
        idioma: str = "es",
        parametros: list[str] | None = None,
    ) -> ResultadoEnvio:
        """
        Inicia conversación fuera de la ventana de 24h con una plantilla
        aprobada. `destinatario` es el teléfono en formato E.164
        (ej. "+525512345678"), `plantilla` el nombre exacto registrado
        ante Meta, `parametros` los valores posicionales de sus variables.
        """
        ...

    @abstractmethod
    def verificar_webhook(self, cuerpo_crudo: bytes, headers: dict[str, str]) -> bool:
        """
        Valida la firma de un webhook entrante contra el secreto del
        proveedor. `cuerpo_crudo` tiene que ser exactamente los bytes que
        llegaron en el POST (antes de json.loads/request.json()): si se
        re-serializa el JSON para firmar, el HMAC no va a coincidir aunque
        el contenido sea "el mismo", porque el orden de llaves o los
        espacios pueden variar.
        """
        ...


# ============================================================
# NeuroAPI (NeuroChat) — BSP sobre WhatsApp Cloud API oficial
# ============================================================
class NeuroApiProvider(ProveedorWhatsApp):
    """
    Implementación contra la API REST de NeuroAPI (NeuroChat), un BSP sobre
    la WhatsApp Cloud API oficial de Meta.

    NeuroAPI no expone un endpoint por
    conversación: todo se manda a un único `POST /messaging/send` con el
    teléfono destino (`to`) y un `type` ("text" | "template" | ...). Por eso
    `enviar_mensaje` recibe en `conversation_id` directamente el teléfono
    del contacto en formato E.164 (sin '+'), no un id de conversación del
    proveedor — es la única implementación de `ProveedorWhatsApp` donde ese
    parámetro no es un id propio del proveedor, precisamente porque NeuroAPI
    no tiene ese concepto.

    Aplica la misma regla de Meta que documenta el resto del código: texto
    libre solo dentro de la ventana de 24h desde el último mensaje del
    cliente; fuera de ella, Meta exige `enviar_plantilla` con una plantilla
    aprobada (si no, responde 500 NEUROAPI_SEND_ERROR / error 131047 de
    Graph API).
    """

    def __init__(
        self,
        api_key: str,
        webhook_secret: str,
        base_url: str,
        phone_number_id: str = "",
    ):
        self._api_key = api_key
        self._webhook_secret = webhook_secret
        self._base_url = base_url.rstrip("/")
        self._phone_number_id = phone_number_id

    def _headers(self) -> dict[str, str]:
        return {
            "x-api-key": self._api_key,
            "Content-Type": "application/json",
        }

    async def _post(self, cuerpo: dict[str, Any]) -> dict[str, Any]:
        if not self._api_key:
            raise ProveedorWhatsAppError(
                "NEUROAPI_API_KEY sin configurar", status_code=None
            )
        if self._phone_number_id:
            cuerpo = {**cuerpo, "from_phone_number_id": self._phone_number_id}

        url = f"{self._base_url}/neuroapi/messaging/send"
        async with httpx.AsyncClient(timeout=20) as cliente:
            try:
                r = await cliente.post(url, json=cuerpo, headers=self._headers())
            except httpx.RequestError as e:
                raise ProveedorWhatsAppError(f"No se pudo contactar a NeuroAPI: {e}") from e

        if r.status_code >= 400:
            log.warning("NeuroAPI messaging/send -> %s: %s", r.status_code, r.text[:500])
            raise ProveedorWhatsAppError(
                f"NeuroAPI respondió {r.status_code}",
                status_code=r.status_code,
                cuerpo=r.text[:2000],
            )
        try:
            return r.json()
        except ValueError:
            return {}

    @staticmethod
    def _a_resultado(data: dict[str, Any]) -> ResultadoEnvio:
        # Contrato documentado: {"success": true, "data": {"message_id": ...,
        # "status": ...}}. Se cae a la raíz del payload si algún día cambia
        # la forma, en vez de reventar con un KeyError.
        cuerpo = data.get("data") if isinstance(data.get("data"), dict) else data
        return ResultadoEnvio(
            id_mensaje=str(cuerpo.get("message_id") or cuerpo.get("id") or ""),
            estado=cuerpo.get("status"),
            crudo=data,
        )

    async def enviar_mensaje(self, conversation_id: str, texto: str) -> ResultadoEnvio:
        # Ver docstring de la clase: acá `conversation_id` es el teléfono
        # E.164 del contacto, no un id de conversación de NeuroAPI.
        data = await self._post(
            {
                "to": conversation_id,
                "type": "text",
                "text": {"body": texto, "preview_url": False},
            }
        )
        return self._a_resultado(data)

    async def enviar_media(
        self,
        destinatario: str,
        tipo: str,
        url: str,
        nombre: str | None = None,
        leyenda: str | None = None,
    ) -> ResultadoEnvio:
        data = await self._post(cuerpo_media(destinatario, tipo, url, nombre, leyenda))
        return self._a_resultado(data)

    async def enviar_plantilla(
        self,
        destinatario: str,
        plantilla: str,
        idioma: str = "es",
        parametros: list[str] | None = None,
    ) -> ResultadoEnvio:
        cuerpo: dict[str, Any] = {
            "to": destinatario,
            "type": "template",
            "template": {
                "name": plantilla,
                "language": {"code": idioma},
            },
        }
        if parametros:
            cuerpo["template"]["components"] = [
                {
                    "type": "body",
                    "parameters": [{"type": "text", "text": p} for p in parametros],
                }
            ]

        data = await self._post(cuerpo)
        return self._a_resultado(data)

    async def enviar_plantilla_con_componentes(
        self,
        destinatario: str,
        plantilla: str,
        idioma: str,
        componentes: list[dict[str, Any]],
    ) -> ResultadoEnvio:
        """
        Como `enviar_plantilla`, pero con `template.components[]` ya armado
        (header/body con sus `parameters`), para las plantillas de cada negocio.
        """
        template: dict[str, Any] = {"name": plantilla, "language": {"code": idioma}}
        if componentes:
            template["components"] = componentes
        data = await self._post({"to": destinatario, "type": "template", "template": template})
        return self._a_resultado(data)

    def verificar_webhook(self, cuerpo_crudo: bytes, headers: dict[str, str]) -> bool:
        """
        Firma esperada: cabecera `X-Hub-Signature-256: sha256=<hex>`, HMAC
        sobre el cuerpo crudo del POST (antes de json.loads). Mismo esquema
        que usa Meta directamente para sus webhooks.
        """
        if not self._webhook_secret:
            log.warning("NEUROAPI_WEBHOOK_SECRET sin configurar: webhook rechazado")
            return False

        firma = headers.get("x-hub-signature-256") or headers.get("X-Hub-Signature-256")
        if not firma or not firma.startswith("sha256="):
            return False

        recibido = firma[len("sha256=") :]
        esperado = hmac.new(
            self._webhook_secret.encode(), cuerpo_crudo, hashlib.sha256
        ).hexdigest()

        # compare_digest y no ==: comparación en tiempo constante.
        return hmac.compare_digest(esperado, recibido)


# ============================================================
# Meta (stub — destino final, hoy sin usar)
# ============================================================
class MetaProvider(ProveedorWhatsApp):
    """
    Placeholder para cuando la app de Meta tenga Acceso Avanzado aprobado
    y se migre de NeuroAPI a la Cloud API de Meta directamente.

    Implementación intencionalmente vacía: existe para que el resto del
    código (routers, jobs) ya pueda depender de `ProveedorWhatsApp` sin
    esperar a la migración. `services/meta.py` ya tiene el cliente HTTP de
    Graph API (OAuth, páginas, perfil de contacto); esta clase debería
    reusar ese mismo `httpx.AsyncClient` y `settings.graph_url` en vez de
    duplicar lógica de auth.
    """

    async def enviar_mensaje(self, conversation_id: str, texto: str) -> ResultadoEnvio:
        raise NotImplementedError("MetaProvider.enviar_mensaje: pendiente de migración")

    async def enviar_plantilla(
        self,
        destinatario: str,
        plantilla: str,
        idioma: str = "es",
        parametros: list[str] | None = None,
    ) -> ResultadoEnvio:
        raise NotImplementedError("MetaProvider.enviar_plantilla: pendiente de migración")

    def verificar_webhook(self, cuerpo_crudo: bytes, headers: dict[str, str]) -> bool:
        raise NotImplementedError("MetaProvider.verificar_webhook: pendiente de migración")


# ============================================================
# Inyección de dependencias: qué proveedor usar
# ============================================================
_PROVEEDORES = {
    "neuroapi": lambda: NeuroApiProvider(
        api_key=settings.NEUROAPI_API_KEY,
        webhook_secret=settings.NEUROAPI_WEBHOOK_SECRET,
        base_url=settings.NEUROAPI_API_BASE_URL,
        phone_number_id=settings.NEUROAPI_PHONE_NUMBER_ID,
    ),
    "meta": MetaProvider,
}


@lru_cache
def obtener_proveedor() -> ProveedorWhatsApp:
    """
    Instancia única del proveedor activo, elegido por `WHATSAPP_PROVIDER`.

    `@lru_cache` sin argumentos = se arma una sola vez por proceso, igual
    que `config.get_settings()`. Si `WHATSAPP_PROVIDER` trae un valor que
    no existe, falla al arrancar y no en medio del primer envío.
    """
    nombre = settings.WHATSAPP_PROVIDER
    fabrica = _PROVEEDORES.get(nombre)
    if fabrica is None:
        raise RuntimeError(
            f"WHATSAPP_PROVIDER={nombre!r} no es válido "
            f"(opciones: {', '.join(_PROVEEDORES)})"
        )
    return fabrica()
