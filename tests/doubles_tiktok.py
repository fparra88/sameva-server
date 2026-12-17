"""
Dobles de prueba del canal TikTok (spec 002, plan §6.2).

`ClienteTikTokFalso` implementa el Protocol `ClienteTikTok` en memoria: registra
cada llamada y permite programar respuestas y errores por método. Los servicios,
routers, webhook y agente de las siguientes tareas lo usan para no tocar la red.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any, Callable, Optional
from uuid import uuid4

from services.tiktok_cliente import (
    AuthUrl,
    Autorizacion,
    ComentarioProv,
    ErrorProveedor,
    MecanismoNoConfirmado,
    PaginaComentarios,
    PaginaVideos,
    RespuestaPublicada,
    ResultadoDM,
    WebhookRegistrado,
)
from services.tiktok_reglas import ENDPOINT_VIDEOS


class ClienteTikTokFalso:
    def __init__(self) -> None:
        self.llamadas: list[tuple[str, dict[str, Any]]] = []
        self._respuestas: dict[str, Any] = {}
        self._errores: dict[str, list[Exception]] = {}
        self._contador = 0

    # ---- programación
    def programar(self, metodo: str, valor: Any) -> None:
        """Valor fijo o `callable(**kwargs)` (puede ser async) para ese método."""
        self._respuestas[metodo] = valor

    def fallar(self, metodo: str, error: Exception | list[Exception]) -> None:
        """
        Un error (se lanza siempre) o una lista (se consume uno por llamada;
        agotada, el método vuelve a responder normal).
        """
        self._errores[metodo] = list(error) if isinstance(error, list) else [error]
        if not isinstance(error, list):
            self._errores[metodo] = [error] * 10_000

    def fallar_con(self, metodo: str, clase: str, status: Optional[int], endpoint: str) -> None:
        self.fallar(metodo, ErrorProveedor(clase, status, endpoint))

    def llamadas_de(self, metodo: str) -> list[dict[str, Any]]:
        return [kw for m, kw in self.llamadas if m == metodo]

    # ---- núcleo
    async def _atender(self, metodo: str, por_defecto: Any, **kwargs: Any) -> Any:
        self.llamadas.append((metodo, kwargs))
        pendientes = self._errores.get(metodo)
        if pendientes:
            raise pendientes.pop(0)
        if metodo in self._respuestas:
            valor = self._respuestas[metodo]
            if callable(valor):
                resultado = valor(**kwargs)
                if hasattr(resultado, "__await__"):
                    resultado = await resultado
                return resultado
            return valor
        return por_defecto() if callable(por_defecto) else por_defecto

    def _siguiente(self) -> int:
        self._contador += 1
        return self._contador

    # ---- Protocol
    async def crear_auth_url(self, return_url: str) -> AuthUrl:
        return await self._atender(
            "crear_auth_url",
            lambda: AuthUrl(f"https://auth.tiktok.test/o/{self._siguiente()}", f"state-{uuid4()}"),
            return_url=return_url,
        )

    async def consultar_autorizacion(self, state: str) -> Autorizacion:
        def sin_mecanismo():
            raise MecanismoNoConfirmado()

        return await self._atender("consultar_autorizacion", sin_mecanismo, state=state)

    async def listar_webhooks(self) -> list[WebhookRegistrado]:
        return await self._atender("listar_webhooks", lambda: [])

    async def registrar_webhook(self, account_id: str, url: str, secret: str) -> None:
        return await self._atender(
            "registrar_webhook", None, account_id=account_id, url=url, secret=secret
        )

    async def listar_videos(self, cuenta: str, *, max_count: int, cursor: Optional[str]) -> PaginaVideos:
        return await self._atender(
            "listar_videos", lambda: PaginaVideos([], None, False),
            cuenta=cuenta, max_count=max_count, cursor=cursor,
        )

    async def listar_comentarios(
        self, cuenta: str, video_id: str, *, cursor: Optional[str]
    ) -> PaginaComentarios:
        return await self._atender(
            "listar_comentarios", lambda: PaginaComentarios([], None, False),
            cuenta=cuenta, video_id=video_id, cursor=cursor,
        )

    async def listar_respuestas(self, cuenta: str, video_id: str, comment_id: str) -> list[ComentarioProv]:
        return await self._atender(
            "listar_respuestas", lambda: [], cuenta=cuenta, video_id=video_id, comment_id=comment_id
        )

    async def responder(self, cuenta: str, video_id: str, comment_id: str, texto: str) -> RespuestaPublicada:
        return await self._atender(
            "responder", lambda: RespuestaPublicada(f"resp-{self._siguiente()}", "PUBLISHED"),
            cuenta=cuenta, video_id=video_id, comment_id=comment_id, texto=texto,
        )

    async def moderar(self, cuenta: str, video_id: str, comment_id: str, accion: str) -> None:
        return await self._atender(
            "moderar", None, cuenta=cuenta, video_id=video_id, comment_id=comment_id, accion=accion
        )

    async def listar_conversaciones_dm(self, cuenta: str) -> ResultadoDM:
        return await self._atender(
            "listar_conversaciones_dm", lambda: ResultadoDM(no_disponible_aun=True), cuenta=cuenta
        )

    async def enviar_dm_texto(self, cuenta: str, destinatario: str, texto: str) -> ResultadoDM:
        return await self._atender(
            "enviar_dm_texto", lambda: ResultadoDM(no_disponible_aun=True),
            cuenta=cuenta, destinatario=destinatario, texto=texto,
        )


def error_proveedor(clase: str, status: Optional[int], endpoint: str = ENDPOINT_VIDEOS) -> ErrorProveedor:
    return ErrorProveedor(clase, status, endpoint)


# ------------------------------------------------------------ entregas firmadas
def construir_entrega_firmada(
    account_id: str,
    *,
    secreto: str,
    video_id: str = "video-1",
    comment_id: Optional[str] = None,
    texto: str = "hola",
    parent_comment_id: Optional[str] = None,
    create_time: Any = 1797328800,
    open_id: str = "open-autor",
    display_name: str = "Autor",
    event: str = "tiktok.comment.created",
    delivery_id: Optional[str] = None,
    separadores: tuple[str, str] = (",", ":"),
) -> tuple[bytes, dict[str, str]]:
    """
    Cuerpo crudo + cabeceras firmadas como las enviaría NeuroAPI. La firma se
    calcula sobre los bytes exactos devueltos (no sobre un JSON reserializado).
    """
    cuerpo = {
        "event": event,
        "account_id": account_id,
        "timestamp": "2026-12-15T12:00:00Z",
        "data": {
            "video_id": video_id,
            "comment_id": comment_id or f"c-{uuid4().hex[:12]}",
            "parent_comment_id": parent_comment_id,
            "text": texto,
            "create_time": create_time,
            "user": {"open_id": open_id, "display_name": display_name},
        },
    }
    crudo = json.dumps(cuerpo, separators=separadores, ensure_ascii=False).encode("utf-8")
    firma = hmac.new(secreto.encode("utf-8"), crudo, hashlib.sha256).hexdigest()
    cabeceras = {
        "content-type": "application/json",
        "x-neuroapi-signature": firma,
        "x-neuroapi-delivery-id": delivery_id or str(uuid4()),
    }
    return crudo, cabeceras
