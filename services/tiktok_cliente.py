"""
Cliente HTTP hacia NeuroAPI para TikTok (spec 002, T2).

Único destino: `{NEUROAPI_API_BASE_URL}/neuroapi/tiktok` (NF6). La clave es una
sola para toda la plataforma, así que las cinco rutas que actúan sobre una
cuenta llevan el *selector de cuenta* configurable (`TIKTOK_SELECTOR_CUENTA`,
puerta N2): sin selector no sale ninguna petición. Nunca se descarga una URL que
venga del proveedor y los cuerpos de respuesta no se registran jamás (RF-17 CA8):
el log lleva solo el endpoint y el estado HTTP.

Los servicios usan `tiktok_cliente.obtener_cliente()` (por módulo, para que los
tests la sustituyan con `monkeypatch`) y el Protocol `ClienteTikTok`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Literal, Optional, Protocol
from urllib.parse import quote

import httpx

from config import settings
from services import tiktok_reglas as reglas

logger = logging.getLogger(__name__)


# ============================================================ errores


class ErrorProveedor(Exception):
    """
    Fallo de NeuroAPI ya clasificado (`reglas.clasificar_http`). El mensaje
    nunca incluye el cuerpo del proveedor. `clase` es mutable a propósito:
    `tiktok_salud` la escala a `autorizacion` cuando el contador de 403 en
    `/videos` llega a C21, y marca `clave_plataforma` si el 401 se clasificó
    como clave de plataforma inválida.
    """

    def __init__(self, clase: str, status: Optional[int], endpoint: str):
        super().__init__(f"TikTok {endpoint}: {clase} (HTTP {status})")
        self.clase = clase
        self.status = status
        self.endpoint = endpoint
        self.clave_plataforma = False


class SelectorNoConfigurado(Exception):
    """No hay selector de cuenta (N2) ni modo «una cuenta por clave»: no se envía nada."""


class MecanismoNoConfirmado(Exception):
    """N1: NeuroAPI no documenta cómo obtener el `account_id` tras el OAuth."""


# ============================================================ resultados


@dataclass(frozen=True)
class AuthUrl:
    auth_url: str
    state: str


@dataclass(frozen=True)
class Autorizacion:
    autorizada: bool
    account_id: Optional[str] = None
    nombre_visible: Optional[str] = None
    cancelada: bool = False


@dataclass(frozen=True)
class WebhookRegistrado:
    account_id: str
    url: str


@dataclass(frozen=True)
class VideoProv:
    id: str
    title: Optional[str] = None
    share_url: Optional[str] = None
    create_time: Any = None
    # La portada solo viaja al navegador como URL (RF-12 CA3): nunca se descarga ni se guarda (RF-30 CA3).
    portada_url: Optional[str] = None


@dataclass(frozen=True)
class PaginaVideos:
    videos: list[VideoProv]
    cursor: Optional[str]
    has_more: bool


@dataclass(frozen=True)
class ComentarioProv:
    id: str
    video_id: Optional[str]
    text: str
    create_time: Any = None
    like_count: Optional[int] = None
    reply_count: Optional[int] = None
    status: Optional[str] = None
    open_id: Optional[str] = None
    display_name: Optional[str] = None  # sin avatar: no se guarda (RF-30 CA3)
    replies: list["ComentarioProv"] = field(default_factory=list)


@dataclass(frozen=True)
class PaginaComentarios:
    comentarios: list[ComentarioProv]
    cursor: Optional[str]
    has_more: bool


@dataclass(frozen=True)
class RespuestaPublicada:
    comment_id: str
    status: Optional[str] = None


@dataclass(frozen=True)
class ResultadoDM:
    """RF-26: «no disponible aún» es un resultado, no una excepción."""

    no_disponible_aun: bool = False
    datos: Any = None


class ClienteTikTok(Protocol):
    """Lo que usan los servicios. `ClienteHttp` es la implementación real."""

    async def crear_auth_url(self, return_url: str) -> AuthUrl: ...
    async def consultar_autorizacion(self, state: str) -> Autorizacion: ...
    async def listar_webhooks(self) -> list[WebhookRegistrado]: ...
    async def registrar_webhook(self, account_id: str, url: str, secret: str) -> None: ...
    async def listar_videos(
        self, cuenta: str, *, max_count: int, cursor: Optional[str]
    ) -> PaginaVideos: ...
    async def listar_comentarios(
        self, cuenta: str, video_id: str, *, cursor: Optional[str]
    ) -> PaginaComentarios: ...
    async def listar_respuestas(
        self, cuenta: str, video_id: str, comment_id: str
    ) -> list[ComentarioProv]: ...
    async def responder(
        self, cuenta: str, video_id: str, comment_id: str, texto: str
    ) -> RespuestaPublicada: ...
    async def moderar(
        self, cuenta: str, video_id: str, comment_id: str, accion: Literal["HIDE", "UNHIDE"]
    ) -> None: ...
    # RF-26: definidas, sin ningún llamador fuera de este módulo.
    async def listar_conversaciones_dm(self, cuenta: str) -> ResultadoDM: ...
    async def enviar_dm_texto(self, cuenta: str, destinatario: str, texto: str) -> ResultadoDM: ...


# ============================================================ selector (N2)


def aplicar_selector(
    cuenta: str,
    cabeceras: dict[str, str],
    consulta: dict[str, Any],
    cuerpo: dict[str, Any],
) -> None:
    """
    Escribe la cuenta donde diga `TIKTOK_SELECTOR_CUENTA` (`cabecera:<nombre>`,
    `consulta:<parámetro>` o `cuerpo:<campo>`). En modo «una cuenta por clave»
    sin selector no se envía nada. Sin ninguno de los dos lanza
    `SelectorNoConfigurado` ANTES de enviar (NF17 CA1).
    """
    selector = (settings.TIKTOK_SELECTOR_CUENTA or "").strip()
    if not selector:
        if settings.TIKTOK_UNA_CUENTA_POR_CLAVE is True:
            return
        raise SelectorNoConfigurado()
    ubicacion, _, nombre = selector.partition(":")
    ubicacion, nombre = ubicacion.strip().lower(), nombre.strip()
    destino = {"cabecera": cabeceras, "consulta": consulta, "cuerpo": cuerpo}.get(ubicacion)
    if destino is None or not nombre:
        raise SelectorNoConfigurado()
    destino[nombre] = cuenta


# ============================================================ lectura tolerante


def _dict(valor: Any) -> dict:
    return valor if isinstance(valor, dict) else {}


def _texto(valor: Any) -> Optional[str]:
    return valor if isinstance(valor, str) and valor else None


def _entero(valor: Any) -> Optional[int]:
    return valor if isinstance(valor, int) and not isinstance(valor, bool) else None


def _comentario(obj: Any) -> Optional[ComentarioProv]:
    c = _dict(obj)
    identificador = _texto(c.get("id"))
    if not identificador:
        return None
    usuario = _dict(c.get("user"))
    respuestas = [r for r in (_comentario(x) for x in (c.get("replies") or [])) if r]
    texto = c.get("text")
    return ComentarioProv(
        id=identificador,
        video_id=_texto(c.get("video_id")),
        text=texto if isinstance(texto, str) else "",
        create_time=c.get("create_time"),
        like_count=_entero(c.get("like_count")),
        reply_count=_entero(c.get("reply_count")),
        status=_texto(c.get("status")),
        open_id=_texto(usuario.get("open_id")),
        display_name=_texto(usuario.get("display_name")),
        replies=respuestas,
    )


# ============================================================ cliente real


class ClienteHttp:
    """`httpx` sin redirecciones, con espera C2 y la clave de plataforma."""

    def __init__(self, transport: Optional[httpx.AsyncBaseTransport] = None):
        self._transport = transport

    @staticmethod
    def _base() -> str:
        return f"{settings.NEUROAPI_API_BASE_URL.rstrip('/')}/neuroapi/tiktok"

    async def _pedir(
        self,
        metodo: str,
        ruta: str,
        endpoint: str,
        *,
        cuenta: Optional[str] = None,
        consulta: Optional[dict[str, Any]] = None,
        cuerpo: Optional[dict[str, Any]] = None,
    ) -> Any:
        """
        Una petición. Con `cuenta` aplica el selector (y puede lanzar
        `SelectorNoConfigurado` antes de enviar). Devuelve el JSON; todo fallo
        sale como `ErrorProveedor` ya clasificado.
        """
        cabeceras: dict[str, str] = {"x-api-key": settings.NEUROAPI_TIKTOK_KEY}
        consulta = dict(consulta or {})
        cuerpo = dict(cuerpo) if cuerpo is not None else {}
        if cuenta is not None:
            aplicar_selector(cuenta, cabeceras, consulta, cuerpo)
        try:
            async with httpx.AsyncClient(
                timeout=settings.TIKTOK_TIMEOUT_SEGUNDOS,
                follow_redirects=False,
                transport=self._transport,
            ) as http:
                respuesta = await http.request(
                    metodo,
                    self._base() + ruta,
                    headers=cabeceras,
                    params=consulta or None,
                    json=cuerpo or None,
                )
        except httpx.HTTPError as exc:
            logger.warning("TikTok %s sin respuesta (%s)", endpoint, type(exc).__name__)
            raise ErrorProveedor(reglas.clasificar_http(None, endpoint, None), None, endpoint) from None
        status = respuesta.status_code
        logger.debug("TikTok %s -> HTTP %s", endpoint, status)
        if status >= 300:
            codigo = None
            if status == 503:
                try:
                    codigo = _dict(respuesta.json()).get("code")
                except ValueError:
                    codigo = None
                codigo = codigo if isinstance(codigo, str) else None
            clase = reglas.clasificar_http(status, endpoint, codigo)
            logger.warning("TikTok %s fallo HTTP %s (%s)", endpoint, status, clase)
            raise ErrorProveedor(clase, status, endpoint)
        try:
            return respuesta.json()
        except ValueError:
            raise ErrorProveedor("transitorio", status, endpoint) from None

    # ---- vinculación (sin selector)

    async def crear_auth_url(self, return_url: str) -> AuthUrl:
        cuerpo = await self._pedir(
            "GET", "/auth-url", reglas.ENDPOINT_AUTH_URL, consulta={"return_url": return_url}
        )
        datos = _dict(_dict(cuerpo).get("data"))
        return AuthUrl(auth_url=_texto(datos.get("auth_url")) or "", state=_texto(datos.get("state")) or "")

    async def consultar_autorizacion(self, state: str) -> Autorizacion:
        # N1: NeuroAPI no documenta cómo obtiene el servidor el `account_id` tras
        # el OAuth. No se inventa un endpoint: mientras no se confirme, la sesión
        # termina `fallida` / `tiktok_cuenta_no_confirmada` (RF-4 CA10).
        raise MecanismoNoConfirmado()

    async def listar_webhooks(self) -> list[WebhookRegistrado]:
        cuerpo = _dict(await self._pedir("GET", "/webhooks", reglas.ENDPOINT_WEBHOOKS))
        datos = cuerpo.get("data")
        if isinstance(datos, dict):
            datos = datos.get("webhooks")
        resultado = []
        for item in datos if isinstance(datos, list) else []:
            w = _dict(item)
            if _texto(w.get("account_id")) and _texto(w.get("url")):
                resultado.append(WebhookRegistrado(w["account_id"], w["url"]))
        return resultado

    async def registrar_webhook(self, account_id: str, url: str, secret: str) -> None:
        await self._pedir(
            "POST",
            "/webhooks/api",
            reglas.ENDPOINT_WEBHOOKS_API,
            cuerpo={"account_id": account_id, "url": url, "secret": secret},
        )

    # ---- las cinco rutas con selector

    async def listar_videos(
        self, cuenta: str, *, max_count: int, cursor: Optional[str]
    ) -> PaginaVideos:
        consulta: dict[str, Any] = {"max_count": max_count}
        if cursor:
            consulta["cursor"] = cursor
        cuerpo = await self._pedir(
            "GET", "/videos", reglas.ENDPOINT_VIDEOS, cuenta=cuenta, consulta=consulta
        )
        datos = _dict(_dict(cuerpo).get("data"))
        videos = []
        for item in datos.get("videos") or []:
            v = _dict(item)
            if _texto(v.get("id")):
                videos.append(
                    VideoProv(
                        id=v["id"],
                        title=_texto(v.get("title")),
                        share_url=_texto(v.get("share_url")),
                        create_time=v.get("create_time"),
                        portada_url=_texto(v.get("cover_image_url")),
                    )
                )
        return PaginaVideos(videos, _texto(datos.get("cursor")), bool(datos.get("has_more")))

    async def listar_comentarios(
        self, cuenta: str, video_id: str, *, cursor: Optional[str]
    ) -> PaginaComentarios:
        consulta: dict[str, Any] = {"video_id": video_id, "include_replies": "true"}
        if cursor:
            consulta["cursor"] = cursor
        cuerpo = await self._pedir(
            "GET", "/comments", reglas.ENDPOINT_COMENTARIOS, cuenta=cuenta, consulta=consulta
        )
        datos = _dict(_dict(cuerpo).get("data"))
        comentarios = [c for c in (_comentario(x) for x in datos.get("comments") or []) if c]
        return PaginaComentarios(comentarios, _texto(datos.get("cursor")), bool(datos.get("has_more")))

    async def listar_respuestas(
        self, cuenta: str, video_id: str, comment_id: str
    ) -> list[ComentarioProv]:
        cuerpo = await self._pedir(
            "GET",
            f"/comments/{quote(comment_id, safe='')}/replies",
            reglas.ENDPOINT_RESPUESTAS,
            cuenta=cuenta,
            consulta={"video_id": video_id},
        )
        datos = _dict(_dict(cuerpo).get("data"))
        return [c for c in (_comentario(x) for x in datos.get("comments") or []) if c]

    async def responder(
        self, cuenta: str, video_id: str, comment_id: str, texto: str
    ) -> RespuestaPublicada:
        cuerpo = await self._pedir(
            "POST",
            "/comments/reply",
            reglas.ENDPOINT_RESPONDER,
            cuenta=cuenta,
            cuerpo={"video_id": video_id, "comment_id": comment_id, "text": texto},
        )
        datos = _dict(_dict(cuerpo).get("data"))
        identificador = _texto(datos.get("comment_id"))
        if not identificador:
            # 2xx sin id: no se puede registrar la respuesta; se trata como fallo transitorio.
            raise ErrorProveedor("transitorio", 200, reglas.ENDPOINT_RESPONDER)
        return RespuestaPublicada(identificador, _texto(datos.get("status")))

    async def moderar(
        self, cuenta: str, video_id: str, comment_id: str, accion: Literal["HIDE", "UNHIDE"]
    ) -> None:
        if accion not in ("HIDE", "UNHIDE"):
            raise ValueError("accion debe ser HIDE o UNHIDE")
        await self._pedir(
            "POST",
            "/comments/hide",
            reglas.ENDPOINT_MODERAR,
            cuenta=cuenta,
            cuerpo={"video_id": video_id, "comment_id": comment_id, "action": accion},
        )

    # ---- RF-26: DMs. Sin ningún llamador fuera de este módulo.

    async def listar_conversaciones_dm(self, cuenta: str) -> ResultadoDM:
        try:
            cuerpo = await self._pedir(
                "GET", "/conversations", reglas.ENDPOINT_DM_CONVERSACIONES, cuenta=cuenta
            )
        except ErrorProveedor as exc:
            if exc.clase == "dm_pendiente":
                return ResultadoDM(no_disponible_aun=True)
            raise
        return ResultadoDM(datos=_dict(cuerpo).get("data"))

    async def enviar_dm_texto(self, cuenta: str, destinatario: str, texto: str) -> ResultadoDM:
        try:
            cuerpo = await self._pedir(
                "POST",
                "/send",
                reglas.ENDPOINT_DM_ENVIAR,
                cuenta=cuenta,
                cuerpo={"recipient": destinatario, "text": texto},
            )
        except ErrorProveedor as exc:
            if exc.clase == "dm_pendiente":
                return ResultadoDM(no_disponible_aun=True)
            raise
        return ResultadoDM(datos=_dict(cuerpo).get("data"))


# ============================================================ fábrica

_cliente: Optional[ClienteTikTok] = None


def obtener_cliente() -> ClienteTikTok:
    """Una instancia por proceso. Los servicios la llaman por módulo (monkeypatch en tests)."""
    global _cliente
    if _cliente is None:
        _cliente = ClienteHttp()
    return _cliente
