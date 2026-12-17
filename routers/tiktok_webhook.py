"""
Webhook propio de TikTok (spec 002, T4; plan §8.1): `POST /api/canales/tiktok/webhook`.

Sin JWT: lo autentica la firma HMAC de NeuroAPI. Es el único endpoint público de
TikTok (RF-8 CA9). Orden exacto: canal disponible -> tamaño -> firma (siempre) ->
solo si la firma falla, límite suave por IP -> procesar. Una firma válida NUNCA
toca el contador por IP, venga de la IP que venga (RF-8 CA2).
"""

from __future__ import annotations

import ipaddress
import json
import logging

from fastapi import APIRouter, HTTPException, Request, status

from config import settings
from services import limite_publico, tiktok_webhook
from services import tiktok_reglas as reglas

router = APIRouter(prefix="/canales/tiktok", tags=["tiktok"])

log = logging.getLogger("operativai.tiktok.webhook")


def _proxies_de_confianza() -> list:
    redes = []
    for item in settings.TIKTOK_PROXIES_CONFIANZA.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            redes.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            continue
    return redes


async def _leer_cuerpo(request: Request) -> bytes:
    """Lee el cuerpo por trozos y corta con 413 al pasar C3 bytes (nunca `request.body()` sin tope)."""
    maximo = settings.TIKTOK_WEBHOOK_MAX_BYTES
    declarado = request.headers.get("content-length")
    if declarado is not None:
        try:
            if int(declarado) > maximo:
                raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "Cuerpo demasiado grande")
        except ValueError:
            pass  # cabecera ilegible: manda el conteo real de bytes
    trozos: list[bytes] = []
    total = 0
    async for trozo in request.stream():
        total += len(trozo)
        if total > maximo:
            raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "Cuerpo demasiado grande")
        trozos.append(trozo)
    return b"".join(trozos)


@router.post("/webhook", status_code=200)
async def webhook(request: Request) -> dict[str, bool]:
    # 1. Canal habilitado y secreto configurado (cubre C22 falso y secreto vacío).
    if not settings.tiktok_disponible:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "tiktok_no_configurado")

    # 2. Tamaño acotado.
    cuerpo = await _leer_cuerpo(request)

    # 3. Firma, siempre, sobre los bytes tal como llegaron.
    firma = request.headers.get("x-neuroapi-signature")
    if not reglas.firma_valida(cuerpo, firma, settings.NEUROAPI_TIKTOK_WEBHOOK_SECRET):
        # 4. Solo aquí se consulta (y cuenta) el límite por IP.
        ip = reglas.ip_cliente(
            request.client.host if request.client else None,
            request.headers.get("x-forwarded-for"),
            _proxies_de_confianza(),
        )
        limite_publico.limitar_por_clave(
            ip,
            settings.TIKTOK_WEBHOOK_MAX_FIRMAS_INVALIDAS_MINUTO_IP,
            60,
            "tiktok_firma_invalida",
            mensaje="Demasiadas solicitudes.",
        )
        log.warning("Webhook de TikTok con firma ausente o inválida (bytes=%d)", len(cuerpo))
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Firma inválida")

    # 5. Firma válida: se interpreta el JSON y se procesa.
    try:
        objeto = json.loads(cuerpo)
    except (ValueError, RecursionError):
        objeto = None

    try:
        await tiktok_webhook.procesar_entrega(objeto, request.headers.get("x-neuroapi-delivery-id"))
    except Exception as e:
        # La transacción ya se revirtió: el id queda libre para el reintento.
        log.error("Falló la fase síncrona del webhook de TikTok (%s)", type(e).__name__)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "No disponible por ahora") from None
    return {"recibido": True}
