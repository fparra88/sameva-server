"""
Núcleo puro del canal TikTok (spec 002, T2).

Ninguna función de este módulo toca base de datos, red, variables de entorno
ni el reloj: todo lo que depende de la hora recibe `ahora` (con zona horaria,
UTC) como parámetro y todo lo que depende de una constante recibe su valor
(C5, C8, C9...). Los servicios leen el reloj y la configuración en el borde y
los bajan como argumentos; así cada regla se prueba sin simular nada.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import math
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Literal, Mapping, Optional, Sequence
from urllib.parse import urlparse

# ============================================================ endpoints
# Nombres lógicos (no son rutas completas): los comparten el cliente HTTP,
# la clasificación de errores y la salud de la cuenta.
ENDPOINT_VIDEOS = "/videos"
ENDPOINT_COMENTARIOS = "/comments"
ENDPOINT_RESPUESTAS = "/comments/replies"
ENDPOINT_RESPONDER = "/comments/reply"
ENDPOINT_MODERAR = "/comments/hide"
ENDPOINT_AUTH_URL = "/auth-url"
ENDPOINT_WEBHOOKS = "/webhooks"
ENDPOINT_WEBHOOKS_API = "/webhooks/api"
ENDPOINT_DM_CONVERSACIONES = "/conversations"
ENDPOINT_DM_ENVIAR = "/send"

# Los cinco que eligen la cuenta con el selector (NF17 CA1).
ENDPOINTS_CON_SELECTOR = (
    ENDPOINT_VIDEOS,
    ENDPOINT_COMENTARIOS,
    ENDPOINT_RESPUESTAS,
    ENDPOINT_RESPONDER,
    ENDPOINT_MODERAR,
)
# Los que reciben un video o un comentario: un 403 ahí es error por RECURSO.
ENDPOINTS_CON_RECURSO = (
    ENDPOINT_COMENTARIOS,
    ENDPOINT_RESPUESTAS,
    ENDPOINT_RESPONDER,
    ENDPOINT_MODERAR,
)
ENDPOINTS_DM = (ENDPOINT_DM_CONVERSACIONES, ENDPOINT_DM_ENVIAR)

CODIGO_DM_PENDIENTE = "TIKTOK_MESSAGING_PENDING_APPROVAL"
MAX_LARGO_ID = 64

# ============================================================ firma e IP


def firma_valida(cuerpo: bytes, cabecera: Optional[str], secreto: str) -> bool:
    """
    HMAC-SHA256 del cuerpo crudo con el secreto global. Acepta hex (mayúsculas
    o minúsculas) con o sin el prefijo `sha256=`; base64, vacío o basura se
    rechazan (RF-8 CA5-CA7). Comparación en tiempo constante.
    """
    if not secreto or not isinstance(cabecera, str):
        return False
    valor = cabecera.strip()
    if valor.lower().startswith("sha256="):
        valor = valor[7:]
    if len(valor) != 64 or not re.fullmatch(r"[0-9a-fA-F]{64}", valor):
        return False
    esperado = hmac.new(secreto.encode("utf-8"), cuerpo, hashlib.sha256).hexdigest()
    return hmac.compare_digest(esperado, valor.lower())


def ip_cliente(
    socket_ip: Optional[str],
    xff: Optional[str],
    proxies: Sequence[ipaddress.IPv4Network | ipaddress.IPv6Network],
) -> str:
    """
    Primer valor de `X-Forwarded-For` solo si la petición llega de un proxy de
    la lista; si no, la IP del socket (RF-8 CA12).
    """
    if not socket_ip:
        return ""
    try:
        origen = ipaddress.ip_address(socket_ip)
    except ValueError:
        return socket_ip
    if not xff or not any(origen in red for red in proxies if red.version == origen.version):
        return socket_ip
    primero = xff.split(",")[0].strip()
    try:
        ipaddress.ip_address(primero)
    except ValueError:
        return socket_ip
    return primero


# ============================================================ evento entrante


@dataclass(frozen=True)
class EventoComentario:
    account_id: str
    video_id: str
    comment_id: str
    parent_comment_id: Optional[str]
    texto: str
    create_time: Any  # crudo: lo interpreta `parsear_fecha`
    open_id: Optional[str]
    display_name: Optional[str]


@dataclass(frozen=True)
class Ignorado:
    motivo: str


def _id_valido(valor: Any) -> bool:
    return isinstance(valor, str) and 1 <= len(valor) <= MAX_LARGO_ID


def parsear_evento(obj: object) -> EventoComentario | Ignorado:
    """RF-9 CA1-CA3, CA8, CA10: valida el contrato del evento o lo ignora."""
    if not isinstance(obj, dict):
        return Ignorado("no_es_objeto")
    if obj.get("event") != "tiktok.comment.created":
        return Ignorado("evento_distinto")
    data = obj.get("data")
    if not isinstance(data, dict):
        return Ignorado("sin_data")
    account_id = obj.get("account_id")
    video_id = data.get("video_id")
    comment_id = data.get("comment_id")
    if not (_id_valido(account_id) and _id_valido(video_id) and _id_valido(comment_id)):
        return Ignorado("ids_invalidos")
    padre = data.get("parent_comment_id")
    if padre is not None and not _id_valido(padre):
        return Ignorado("padre_invalido")
    texto = data.get("text")
    usuario = data.get("user") if isinstance(data.get("user"), dict) else {}
    open_id = usuario.get("open_id")
    nombre = usuario.get("display_name")
    return EventoComentario(
        account_id=account_id,
        video_id=video_id,
        comment_id=comment_id,
        parent_comment_id=padre,
        texto=texto if isinstance(texto, str) else "",
        create_time=data.get("create_time"),
        open_id=open_id if isinstance(open_id, str) and open_id else None,
        display_name=nombre if isinstance(nombre, str) and nombre else None,
    )


def recortar_texto(texto: Any, maximo: int) -> str:
    """Acota el texto de terceros a C18 caracteres (RF-9 CA7)."""
    if not isinstance(texto, str):
        return ""
    return texto[:maximo]


def parsear_fecha(valor: Any, ahora: datetime) -> datetime:
    """
    ISO 8601, epoch en segundos o en milisegundos. Ilegible => `ahora`
    (RF-9 CA9). Nunca lanza.
    """
    try:
        if isinstance(valor, bool) or valor is None:
            return ahora
        numero: Optional[float] = None
        if isinstance(valor, (int, float)):
            numero = float(valor)
        elif isinstance(valor, str):
            texto = valor.strip()
            if re.fullmatch(r"\d+(\.\d+)?", texto):
                numero = float(texto)
            elif texto:
                iso = texto[:-1] + "+00:00" if texto.endswith(("Z", "z")) else texto
                fecha = datetime.fromisoformat(iso)
                if fecha.tzinfo is None:
                    fecha = fecha.replace(tzinfo=timezone.utc)
                return fecha.astimezone(timezone.utc)
        if numero is None or not math.isfinite(numero) or numero <= 0:
            return ahora
        if numero >= 1e11:  # milisegundos
            numero /= 1000.0
        return datetime.fromtimestamp(numero, tz=timezone.utc)
    except (ValueError, OverflowError, OSError):
        return ahora


def es_uuid(valor: Any) -> bool:
    """`x-neuroapi-delivery-id` debe ser un UUID en forma canónica (RF-10 CA4)."""
    if not isinstance(valor, str) or len(valor) != 36:
        return False
    try:
        uuid.UUID(valor)
    except ValueError:
        return False
    return True


# ============================================================ máquina de estados

ESTADOS_DECISION = ("pendiente", "en_curso", "cobrada", "publicada", "omitido", "fallido")

# Orden de comprobación de RF-18 CA1 (los 12 primeros son puros).
MOTIVOS_PUROS = (
    "modulo_desactivado",
    "cuenta_inactiva",
    "cuenta_requiere_atencion",
    "agente_apagado",
    "rafaga_webhook",
    "agente_no_disponible",
    "sin_acceso",
    "no_es_nivel_superior",
    "comentario_propio",
    "comentario_oculto",
    "sin_texto",
    "demasiado_antiguo",
)
MOTIVOS_OMISION = MOTIVOS_PUROS + (
    "tope_mensual",
    "tope_video_hora",
    "tope_negocio_hora",
    "sin_creditos",
    "texto_no_valido",
)
MOTIVOS_FALLO_EN_CURSO = frozenset({"error_modelo", "reintentos_agotados", "texto_perdido"})
MOTIVOS_FALLO_COBRADA = frozenset({"publicacion_fallida", "cuenta_no_disponible"})

# (origen, destino) -> motivos admitidos; None = sin motivo. Fuente única de
# RF-18 CA14: cualquier pareja que no esté aquí está prohibida.
TRANSICIONES: dict[tuple[str, str], Optional[frozenset[str]]] = {
    ("pendiente", "en_curso"): None,
    ("pendiente", "omitido"): frozenset(MOTIVOS_OMISION),
    ("pendiente", "fallido"): frozenset({"reintentos_agotados"}),
    ("en_curso", "omitido"): frozenset(MOTIVOS_OMISION),
    ("en_curso", "fallido"): MOTIVOS_FALLO_EN_CURSO,
    ("en_curso", "cobrada"): None,
    ("en_curso", "pendiente"): None,
    ("cobrada", "publicada"): None,
    ("cobrada", "fallido"): MOTIVOS_FALLO_COBRADA,
}


def transicion_permitida(origen: str, destino: str, motivo: Optional[str] = None) -> bool:
    if (origen, destino) not in TRANSICIONES:
        return False
    admitidos = TRANSICIONES[(origen, destino)]
    if admitidos is None:
        return motivo is None
    return motivo in admitidos


@dataclass(frozen=True)
class ContextoDecision:
    """Lo que hace falta saber para las comprobaciones puras de RF-18 CA1."""

    familia_activa: bool
    cuenta_activa: bool
    atencion_motivo: Optional[str]
    agente_activo: bool
    en_rafaga: bool
    agente_disponible: bool
    con_acceso: bool
    parent_comment_id: Optional[str]
    autor_open_id: Optional[str]
    cuenta_account_id: str
    open_id_igual_account_id: bool  # N7: mientras sea falso no se evalúa «propio»
    oculto: bool
    texto: str
    creado_tiktok: datetime


def motivo_de_omision(ctx: ContextoDecision, ahora: datetime, c8: int) -> Optional[str]:
    """Primer motivo puro de omisión, en el orden de RF-18 CA1; None = procede."""
    if not ctx.familia_activa:
        return "modulo_desactivado"
    if not ctx.cuenta_activa:
        return "cuenta_inactiva"
    if ctx.atencion_motivo == "autorizacion_revocada":
        return "cuenta_requiere_atencion"
    if not ctx.agente_activo:
        return "agente_apagado"
    if ctx.en_rafaga:
        return "rafaga_webhook"
    if not ctx.agente_disponible:
        return "agente_no_disponible"
    if not ctx.con_acceso:
        return "sin_acceso"
    if ctx.parent_comment_id is not None:
        return "no_es_nivel_superior"
    if (
        ctx.open_id_igual_account_id
        and ctx.autor_open_id
        and ctx.autor_open_id == ctx.cuenta_account_id
    ):
        return "comentario_propio"
    if ctx.oculto:
        return "comentario_oculto"
    if not (ctx.texto or "").strip():
        return "sin_texto"
    if ctx.creado_tiktok < ahora - timedelta(hours=c8):
        return "demasiado_antiguo"
    return None


def topes_por_hora(en_video: int, en_negocio: int, c6: int, c7: int) -> Optional[str]:
    """RF-21 CA5-CA6: el tope por video se evalúa antes que el del negocio."""
    if en_video >= c6:
        return "tope_video_hora"
    if en_negocio >= c7:
        return "tope_negocio_hora"
    return None


# ============================================================ validación de salida

_RE_ENLACE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_RE_MENCION = re.compile(r"[@#]\w+")
_PUNTUACION_FINAL = ".,;:!?)]}\"'»”’"


def validar_salida(texto: Optional[str], prompt_negocio: str, maximo: int) -> Optional[str]:
    """
    None = válida; si no, la razón interna (el motivo de la decisión es siempre
    `texto_no_valido`). No recorta: una salida larga se omite (RF-19 CA13).
    """
    limpio = (texto or "").strip()
    if not limpio:
        return "vacio"
    if len(limpio) > maximo:
        return "demasiado_larga"
    prompt = prompt_negocio or ""
    for coincidencia in _RE_ENLACE.findall(limpio):
        enlace = coincidencia.rstrip(_PUNTUACION_FINAL)
        if enlace not in prompt:
            return "enlace_no_permitido"
    for mencion in _RE_MENCION.findall(limpio):
        if mencion not in prompt:
            return "mencion_no_permitida"
    return None


# ============================================================ errores del proveedor

ClaseError = Literal[
    "solicitud",
    "autorizacion",
    "consulta_prohibida",
    "recurso",
    "limite",
    "transitorio",
    "dm_pendiente",
]


def clasificar_http(status: Optional[int], endpoint: str, cuerpo_codigo: Optional[str]) -> ClaseError:
    """
    RF-17. `status=None` es tiempo agotado o error de conexión. Un 403 en
    `/videos` es `consulta_prohibida` (solo suma al contador de C21; el servicio
    decide si escala); en endpoints con video o comentario es `recurso`.
    """
    if status is None:
        return "transitorio"
    if status == 401:
        return "autorizacion"
    if status == 403:
        if endpoint == ENDPOINT_VIDEOS:
            return "consulta_prohibida"
        if endpoint in ENDPOINTS_CON_RECURSO:
            return "recurso"
        return "solicitud"
    if status == 429:
        return "limite"
    if status >= 500:
        if status == 503 and endpoint in ENDPOINTS_DM and cuerpo_codigo == CODIGO_DM_PENDIENTE:
            return "dm_pendiente"
        return "transitorio"
    return "solicitud"


def siguiente_contador_fallas(
    n: int,
    primero: Optional[datetime],
    ahora: datetime,
    c9: int,
    c10: int,
    *,
    exito: bool = False,
) -> tuple[int, Optional[datetime], bool]:
    """
    RF-24 CA3. Devuelve (fallos, primer_fallo, marcar). La ventana de C10
    minutos arranca en el primer fallo; vencida, la cuenta vuelve a empezar.
    Un éxito reinicia todo.
    """
    if exito:
        return 0, None, False
    if primero is None or ahora - primero > timedelta(minutes=c10):
        n, primero = 0, ahora
    n += 1
    return n, primero, n >= c9


def siguiente_403_videos(n: int, exito: bool, c21: int) -> tuple[int, bool]:
    """RF-17 CA2: solo un éxito en `/videos` reinicia; no hay ventana de días."""
    if exito:
        return 0, False
    n += 1
    return n, n >= c21


def es_clave_plataforma(negocios_distintos_con_401: int, c26: int, modo_una_cuenta: bool) -> bool:
    """RF-24 CA15/CA16: con una sola cuenta por clave no puede haber varios negocios."""
    if modo_una_cuenta:
        return False
    return negocios_distintos_con_401 >= c26


# ============================================================ presentación


def respondido_por(respuestas: Iterable[Mapping[str, Any]]) -> Literal["equipo", "agente", "ninguno"]:
    """RF-13 CA7: origen de la respuesta de la plataforma más reciente."""
    ultima = None
    for respuesta in respuestas:
        if ultima is None or respuesta["creada_en"] >= ultima["creada_en"]:
            ultima = respuesta
    return ultima["origen"] if ultima else "ninguno"


def oculto(oculto_local: Optional[bool], status_proveedor: Optional[str]) -> bool:
    """RF-13 CA6: oculto por el portal o con un `status` distinto de PUBLIC."""
    if oculto_local is True:
        return True
    return bool(status_proveedor) and status_proveedor.strip().upper() != "PUBLIC"


def url_https(valor: Any) -> Optional[str]:
    """Solo se acepta (y devuelve tal cual) una URL con esquema https y host."""
    if not isinstance(valor, str):
        return None
    try:
        partes = urlparse(valor.strip())
    except ValueError:
        return None
    if partes.scheme.lower() != "https" or not partes.netloc:
        return None
    return valor.strip()


# ============================================================ barrido (RF-18 CA9, CA15-CA20)

AccionBarrido = Literal[
    "retomar",
    "agotar",
    "resolver_cobro_existente",
    "publicar_primero",
    "reintentar_publicacion",
    "fallar_publicacion",
    "fallar_por_antiguedad",
    "nada",
]


@dataclass(frozen=True)
class ConfigBarrido:
    c8_horas: int
    c14: int
    c15_minutos: int
    c23_segundos: int


@dataclass(frozen=True)
class FilaDecision:
    estado: str
    actualizada_en: datetime
    reintentos_barrido: int
    cobro_existente: bool  # el libro ya tiene `comentario:{comment_id}`
    texto_generado: Optional[str]
    intentos_publicacion: int
    envio_iniciado_en: Optional[datetime]
    cobrada_en: Optional[datetime]
    creado_tiktok: datetime


def accion_de_barrido(d: FilaDecision, ahora: datetime, cfg: ConfigBarrido) -> AccionBarrido:
    """Tabla de plan §11.6, en ese orden. Los plazos son «más de», nunca «al menos»."""
    plazo_envio = timedelta(seconds=cfg.c23_segundos)
    if d.estado == "en_curso" and d.cobro_existente:
        return "resolver_cobro_existente"
    if d.estado in ("pendiente", "en_curso"):
        if d.actualizada_en < ahora - timedelta(minutes=cfg.c15_minutos):
            return "agotar" if d.reintentos_barrido >= cfg.c14 else "retomar"
        return "nada"
    if d.estado != "cobrada":
        return "nada"

    obsoleto = d.creado_tiktok < ahora - timedelta(hours=cfg.c8_horas)
    if d.intentos_publicacion == 0 and d.envio_iniciado_en is None:
        if d.cobrada_en is not None and d.cobrada_en < ahora - plazo_envio:
            return "fallar_por_antiguedad" if obsoleto else "publicar_primero"
        return "nada"
    if d.envio_iniciado_en is None or d.envio_iniciado_en >= ahora - plazo_envio:
        return "nada"  # envío en vuelo (CA18)
    if d.intentos_publicacion == 1:
        return "fallar_por_antiguedad" if obsoleto else "reintentar_publicacion"
    if d.intentos_publicacion >= 2:
        return "fallar_publicacion"
    return "nada"
