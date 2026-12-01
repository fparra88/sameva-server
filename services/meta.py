"""
Cliente de Meta Graph API.

Nota sobre acceso: mientras la app no tenga Acceso Avanzado aprobado
en App Review, /me/accounts solo devolverá páginas de usuarios que
tengan un rol en la app. El código no cambia cuando se apruebe;
simplemente empezarán a llegar más páginas.
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from fastapi import HTTPException, status

from config import settings

log = logging.getLogger("operativai.meta")


class MetaError(Exception):
    def __init__(self, code: int | None, mensaje: str, subcode: int | None = None):
        self.code = code
        self.subcode = subcode
        self.mensaje = mensaje
        super().__init__(mensaje)


DIAGNOSTICOS = {
    3: "La app no tiene permiso para esta operación. Revisa Acceso Avanzado.",
    10: "Faltan permisos en la app de Meta.",
    190: "El token expiró o fue revocado. Hay que reconectar la cuenta.",
    200: "Faltan permisos sobre esta página.",
    613: "Se alcanzó el límite de peticiones. Intenta más tarde.",
}


def _revisar_error(data: dict[str, Any]) -> None:
    if "error" not in data:
        return
    err = data["error"]
    code = err.get("code")
    log.warning("Graph API error: %s", err)
    raise MetaError(
        code=code,
        subcode=err.get("error_subcode"),
        mensaje=DIAGNOSTICOS.get(code, err.get("message", "Error de Meta")),
    )


async def _get(client: httpx.AsyncClient, path: str, params: dict) -> dict:
    r = await client.get(f"{settings.graph_url}{path}", params=params)
    data = r.json()
    _revisar_error(data)
    return data


# ============================================================
# OAuth
# ============================================================
async def intercambiar_code(code: str, redirect_uri: str) -> dict:
    """
    code → user access token de corta duración.

    Un code del SDK de JS (login por popup) no está atado a ningún
    redirect_uri nuestro -- Facebook distingue "parámetro ausente" de
    "parámetro presente pero vacío", y mandarlo vacío ("redirect_uri=")
    igual lo rechaza con 400. Por eso, si viene vacío, se omite el
    parámetro por completo en vez de mandarlo vacío.
    """
    params: dict[str, Any] = {
        "client_id": settings.META_APP_ID,
        "client_secret": settings.META_APP_SECRET,
        "code": code,
    }
    if redirect_uri:
        params["redirect_uri"] = redirect_uri
    async with httpx.AsyncClient(timeout=20) as client:
        return await _get(client, "/oauth/access_token", params)


async def token_larga_duracion(short_token: str) -> dict:
    """Token de corta duración → uno de ~60 días."""
    async with httpx.AsyncClient(timeout=20) as client:
        return await _get(
            client,
            "/oauth/access_token",
            {
                "grant_type": "fb_exchange_token",
                "client_id": settings.META_APP_ID,
                "client_secret": settings.META_APP_SECRET,
                "fb_exchange_token": short_token,
            },
        )


async def info_token(token: str) -> dict:
    """Debug del token: a qué app pertenece, qué scopes trae, cuándo expira."""
    app_token = f"{settings.META_APP_ID}|{settings.META_APP_SECRET}"
    async with httpx.AsyncClient(timeout=20) as client:
        data = await _get(
            client,
            "/debug_token",
            {"input_token": token, "access_token": app_token},
        )
    return data.get("data", {})


# ============================================================
# Páginas y cuentas
# ============================================================
async def listar_paginas(user_token: str) -> list[dict]:
    """
    Páginas que el usuario autorizó, con su Instagram vinculado si lo tiene.
    El access_token de cada página, derivado de un user token de larga
    duración, no expira mientras el usuario no revoque el acceso.
    """
    async with httpx.AsyncClient(timeout=25) as client:
        data = await _get(
            client,
            "/me/accounts",
            {
                "access_token": user_token,
                "fields": "id,name,access_token,instagram_business_account{id,username}",
                "limit": 100,
            },
        )
    return data.get("data", [])


# ============================================================
# Perfil de un contacto
# ============================================================
async def perfil_contacto(
    canal: str,
    contacto_id: str,
    page_token: str,
) -> dict[str, str | None]:
    """
    Nombre (y @usuario en Instagram) de quien escribió, a partir del id
    que llega en el webhook.

    Los campos que se piden cambian según el canal, y pedir uno que el
    canal no soporta hace fallar la petición entera:

      instagram -> name, username   (Instagram Messaging User Profile)
      facebook  -> first_name, last_name  (Messenger no expone username)

    Solo funciona para contactos que ya le escribieron a la página: es el
    permiso que da esa conversación lo que habilita la consulta.
    """
    if canal == "instagram":
        fields = "name,username"
    elif canal == "facebook":
        fields = "first_name,last_name"
    else:
        raise MetaError(
            code=None,
            mensaje=f"El canal {canal} no tiene API de perfil de contacto",
        )

    async with httpx.AsyncClient(timeout=20) as client:
        data = await _get(
            client,
            f"/{contacto_id}",
            {"access_token": page_token, "fields": fields},
        )

    if canal == "instagram":
        nombre = (data.get("name") or "").strip() or None
        usuario = (data.get("username") or "").strip() or None
    else:
        partes = [data.get("first_name"), data.get("last_name")]
        nombre = " ".join(p.strip() for p in partes if p and p.strip()) or None
        usuario = None

    return {"nombre": nombre, "username": usuario}


async def suscribir_app_a_pagina(page_id: str, page_token: str) -> None:
    """
    Sin esto, Meta no manda los webhooks de esa página aunque el
    webhook de la app esté configurado.
    """
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.post(
            f"{settings.graph_url}/{page_id}/subscribed_apps",
            params={
                "access_token": page_token,
                "subscribed_fields": "messages,messaging_postbacks",
            },
        )
        data = r.json()
        _revisar_error(data)


async def desuscribir_app_de_pagina(page_id: str, page_token: str) -> None:
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.delete(
            f"{settings.graph_url}/{page_id}/subscribed_apps",
            params={"access_token": page_token},
        )
        data = r.json()
        _revisar_error(data)


async def obtener_waba_id(phone_number_id: str, token: str) -> str:
    """
    De qué WhatsApp Business Account es un phone_number_id -- channel_credentials
    no la guarda (solo el phone_number_id), así que hay que resolverla para
    hablar con la API de plantillas de esa WABA (services/meta_plantillas.py).
    """
    async with httpx.AsyncClient(timeout=20) as client:
        data = await _get(
            client,
            f"/{phone_number_id}",
            {"access_token": token, "fields": "whatsapp_business_account"},
        )
    waba_id = (data.get("whatsapp_business_account") or {}).get("id")
    if not waba_id:
        raise MetaError(
            code=None,
            mensaje="No se pudo resolver la WhatsApp Business Account de ese número",
        )
    return waba_id


async def suscribir_app_a_waba(waba_id: str, token: str) -> None:
    """
    Igual que suscribir_app_a_pagina pero para una WhatsApp Business Account:
    sin esto, Meta no manda los webhooks de mensajes entrantes de esa WABA.
    A diferencia de una página, una WABA no toma `subscribed_fields` aquí.
    """
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.post(
            f"{settings.graph_url}/{waba_id}/subscribed_apps",
            params={"access_token": token},
        )
        data = r.json()
        _revisar_error(data)


# ============================================================
# Envío de mensajes (handoff humano)
# ============================================================
async def enviar_texto(url: str, access_token: str, body: dict[str, Any]) -> dict:
    """
    POST genérico contra la Graph API para mandar un mensaje.

    Mismo endpoint (`/{id}/messages`) y mismo shape de body que ya arma el
    nodo "Prepara envio" de entrada-canal-universal para whatsapp/facebook/
    instagram — quien llama a esto arma `url`/`body` igual que ese nodo, acá
    solo se centraliza el POST + manejo de error, igual que ya existe para
    los GET de este módulo.
    """
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.post(
            url,
            headers={"Authorization": f"Bearer {access_token}"},
            json=body,
        )
        data = r.json()
        _revisar_error(data)
    return data


def expira_en(segundos: int | None) -> datetime | None:
    if not segundos:
        return None
    return datetime.now(timezone.utc) + timedelta(seconds=segundos)


def a_http(e: MetaError) -> HTTPException:
    """Traduce un error de Meta a una respuesta HTTP con sentido."""
    if e.code in (190, 102):
        # Token de Meta del canal vencido/revocado. NO puede ser 401: el
        # frontend (apiFetch) lo lee como sesión del portal expirada, borra
        # los tokens y manda a /login, y el mensaje nunca se envía.
        codigo = status.HTTP_409_CONFLICT
    elif e.code in (3, 10, 200):
        codigo = status.HTTP_403_FORBIDDEN
    elif e.code == 613:
        codigo = status.HTTP_429_TOO_MANY_REQUESTS
    else:
        codigo = status.HTTP_502_BAD_GATEWAY
    return HTTPException(status_code=codigo, detail=e.mensaje)
