"""Configuración central. Todo se lee de variables de entorno."""

import ipaddress
import logging
import os
import re
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from dotenv import load_dotenv

# uvicorn no carga .env por su cuenta; sin esto, arrancar con
# `uvicorn main:app` nunca ve las variables aunque el archivo exista.
load_dotenv()


def _bool_estricto(nombre: str) -> bool | str:
    """
    Booleana estricta: acepta `true`/`false` (sin importar mayúsculas) y vacío o
    ausente (= falso). Cualquier otro texto se conserva como `str` para que
    `Settings.validate()` lo rechace: un valor raro nunca se lee como falso en silencio.
    """
    crudo = os.getenv(nombre, "").strip()
    texto = crudo.lower()
    if texto in ("", "false"):
        return False
    if texto == "true":
        return True
    return crudo


class Settings:
    # ---- Base de datos ----
    DATABASE_URL: str = os.getenv(
        "DATABASE_URL",
        "postgresql://usuario:password@localhost:5432/agente_db",
    )

    # ---- JWT ----
    JWT_SECRET: str = os.getenv("JWT_SECRET", "")
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_MINUTES: int = int(os.getenv("ACCESS_TOKEN_MINUTES", "60"))
    REFRESH_TOKEN_DAYS: int = int(os.getenv("REFRESH_TOKEN_DAYS", "30"))

    # ---- Refresh token en cookie HttpOnly (spec 006) ----
    # El portal y la API viven en dominios distintos, así que la cookie
    # necesita SameSite=None (y por lo tanto Secure) para viajar en la
    # petición cross-site a /api/auth/refresh. En local sobre HTTP plano no
    # hay forma de poner Secure=true y que el navegador la acepte: ahí se
    # baja COOKIE_SECURE a false (o se usa `npm run dev:https`).
    COOKIE_REFRESH_NOMBRE: str = os.getenv("COOKIE_REFRESH_NOMBRE", "op_refresh")
    COOKIE_SECURE: bool = os.getenv("COOKIE_SECURE", "true").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    COOKIE_SAMESITE: str = os.getenv("COOKIE_SAMESITE", "none").strip().lower()
    # Ventana de migración: con true, /auth/refresh y /auth/logout todavía
    # aceptan el refresh_token en el body aunque la petición no sea de la
    # app móvil (cliente viejo con el token en localStorage). Apagar una vez
    # que el frontend nuevo (sin ese localStorage) esté desplegado.
    REFRESH_BODY_LEGACY: bool = os.getenv("REFRESH_BODY_LEGACY", "true").strip().lower() in (
        "1",
        "true",
        "yes",
    )

    # ---- Endpoint interno para n8n ----
    # /api/eventos/* lo llama n8n, que no tiene sesión de portal y por lo
    # tanto no puede mandar el JWT de portal_users. Se autentica con este
    # secreto compartido en la cabecera X-Internal-Token.
    #
    # Vacío = el endpoint responde 503 y no atiende a nadie. Se prefiere
    # fallar cerrado: un endpoint que crea leads y confirma qué tenant_id
    # existe no puede quedar abierto por olvidar una variable.
    N8N_INTERNAL_TOKEN: str = os.getenv("N8N_INTERNAL_TOKEN", "")
    # Compuerta de la herramienta `historial_citas_cliente` (spec 002): el
    # operador la enciende cuando n8n ya publicó el cambio que envía el
    # conversation_id real a la herramienta. Mientras sea false la herramienta
    # existe pero desactivada y el dueño no puede activarla.
    HISTORIAL_CITAS_N8N_PUBLICADO: bool = os.getenv("HISTORIAL_CITAS_N8N_PUBLICADO", "false").strip().lower() in (
        "1",
        "true",
        "yes",
        "si",
        "sí",
    )
    # Compuerta de "limpiar el contexto del agente" (spec 003): el operador la
    # enciende cuando n8n ya publicó el cambio del nodo "Carga historial" que
    # lee solo los mensajes posteriores al último corte. Con false el botón y
    # el endpoint quedan cerrados; los cortes ya registrados siguen vigentes.
    CONTEXTO_CONVERSACION_N8N_PUBLICADO: bool = os.getenv("CONTEXTO_CONVERSACION_N8N_PUBLICADO", "false").strip().lower() in (
        "1",
        "true",
        "yes",
        "si",
        "sí",
    )

    # ---- Vista de gerencia a las conversaciones de un número ----
    # phone_number_id de Meta (agentes_canal.phone_number_id) cuyas conversaciones
    # abre /gerencia/conversaciones a todo gerencia_users. Vacío = función apagada.
    GERENCIA_NUMERO_PHONE_NUMBER_ID: str = os.getenv("GERENCIA_NUMERO_PHONE_NUMBER_ID", "").strip()

    # ---- Persona principal de gerencia de plataforma ----
    # Se crea en gerencia_users al arrancar si falta (services/gerencia_equipo.py)
    # y es la única que agrega o quita al resto del equipo desde el panel. Vacío =
    # sin principal: cualquier gerencia administra el equipo (comportamiento previo).
    GERENCIA_PRINCIPAL_EMAIL: str = os.getenv("GERENCIA_PRINCIPAL_EMAIL", "").strip().lower()
    GERENCIA_PRINCIPAL_NOMBRE: str = os.getenv("GERENCIA_PRINCIPAL_NOMBRE", "").strip() or "Gerencia principal"
    GERENCIA_PRINCIPAL_CARGO: str = os.getenv("GERENCIA_PRINCIPAL_CARGO", "").strip() or "Gerencia"

    # ---- Avisos de citas por WhatsApp desde la cuenta global (spec 004) ----
    # Se leen en tiempo de petición/pasada (no se copian a constantes de
    # módulo) para que los tests puedan cambiarlas con monkeypatch.
    #
    # Apagada = el job de recordatorios y el aviso de cancelación registran
    # `omitido desactivado_por_configuracion` y no llaman al proveedor.
    AVISOS_CITA_WHATSAPP_ACTIVOS: bool = os.getenv("AVISOS_CITA_WHATSAPP_ACTIVOS", "false").strip().lower() in (
        "1",
        "true",
        "yes",
        "si",
        "sí",
    )
    # Apagada = el webhook de NeuroAPI reenvía todo a n8n como siempre. Encendida
    # = la respuesta de un cliente a un aviso recibe el texto fijo (no llega al agente).
    AVISOS_CUENTA_GLOBAL_RESPUESTA_ACTIVA: bool = os.getenv("AVISOS_CUENTA_GLOBAL_RESPUESTA_ACTIVA", "false").strip().lower() in (
        "1",
        "true",
        "yes",
        "si",
        "sí",
    )
    # Tenant dueño de la línea de WhatsApp (NeuroAPI) que hace de "cuenta
    # global". No es un secreto: la clave y el phone_number_id se leen de su
    # fila de channel_credentials (services/cuenta_global_wa.py).
    AVISOS_CUENTA_GLOBAL_TENANT_ID: str = os.getenv("AVISOS_CUENTA_GLOBAL_TENANT_ID", "").strip()
    # WABA de Meta de la cuenta global (spec 007, T6): el handler global de estado de
    # plantillas solo aplica los eventos de ESTE WABA; los de los negocios van a su caché.
    # Vacío = no se aplica ningún evento al estado global (lo seguro).
    AVISOS_CUENTA_GLOBAL_WABA_ID: str = os.getenv("AVISOS_CUENTA_GLOBAL_WABA_ID", "").strip()
    # Cada cuántos minutos corre el job de recordatorios, y cuánto tiempo sin
    # latido hace que una ejecución se dé por muerta.
    AVISOS_CITA_REVISION_MINUTOS: int = int(os.getenv("AVISOS_CITA_REVISION_MINUTOS", "5"))
    AVISOS_EJECUCION_VIVA_MINUTOS: int = int(os.getenv("AVISOS_EJECUCION_VIVA_MINUTOS", "5"))

    # ---- Agente de IA en código (migración desde n8n) ----
    # Interruptor del traslado. Apagada (default): el webhook propio
    # (/api/canales/entrada) responde 503 y los mensajes de NeuroAPI se
    # siguen reenviando a n8n como hasta ahora. Encendida: los atiende
    # services/agente/ y n8n deja de recibirlos.
    #
    # Nunca deben estar los dos atendiendo el mismo tráfico: el cliente
    # recibiría cada respuesta dos veces. Por eso el default es apagado y el
    # endpoint falla cerrado en vez de abrirse solo.
    AGENTE_EN_CODIGO: bool = os.getenv("AGENTE_EN_CODIGO", "false").strip().lower() in (
        "1",
        "true",
        "yes",
        "si",
        "sí",
    )
    # Clave de la API de Anthropic para el agente. Sin esto el bucle del
    # modelo no arranca (el resto del flujo sí: guardar el mensaje, avisar
    # al vendedor, escalar a humano).
    # .strip(): un espacio o salto de línea pegado en el panel de despliegue
    # hace que Anthropic responda 401 en cada mensaje.
    ANTHROPIC_API_KEY: str = os.getenv("ANTHROPIC_API_KEY", "").strip()
    # Tope de tokens de salida por llamada al modelo. Cuenta el razonamiento
    # además del texto visible: en los modelos actuales el pensamiento viene
    # activado por defecto, así que un tope ajustado a la respuesta corta la
    # contestación a media frase. Una respuesta de chat usa unos cientos.
    AGENTE_MAX_TOKENS: int = int(os.getenv("AGENTE_MAX_TOKENS", "8192"))
    # Dominios a los que puede llamar una herramienta `http_generico` o
    # `http_post_json` del tenant. Vacío = ninguna llamada externa.
    #
    # `url_template` la configura el dueño del negocio y la petición sale de
    # la red del servidor, así que sin lista servía para alcanzar servicios
    # internos (hallazgo 5 de la auditoría). Se aceptan subdominios: con
    # "ejemplo.com" pasa "api.ejemplo.com". Además se rechaza todo host que
    # resuelva a una IP privada, aunque su dominio esté en la lista.
    AGENTE_DOMINIOS_PERMITIDOS: tuple[str, ...] = tuple(
        d.strip().lower()
        for d in os.getenv("AGENTE_DOMINIOS_PERMITIDOS", "").split(",")
        if d.strip()
    )
    # ---- Herramienta «Base de datos externa» (tool_type db_externa) ----
    # Clave Fernet (32 bytes en base64 url-safe) con la que se cifran las
    # contraseñas de las bases de los clientes. Generar con:
    #   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    # Vacía = la herramienta queda apagada (503). DB_SECRETOS_KEY_ANTERIOR sirve
    # para rotar: se descifra con ambas y se escribe siempre con la nueva.
    DB_SECRETOS_KEY: str = os.getenv("DB_SECRETOS_KEY", "").strip()
    DB_SECRETOS_KEY_ANTERIOR: str = os.getenv("DB_SECRETOS_KEY_ANTERIOR", "").strip()
    DB_EXTERNA_TIMEOUT_S: int = int(os.getenv("DB_EXTERNA_TIMEOUT_S", "5"))
    DB_EXTERNA_MAX_FILAS: int = int(os.getenv("DB_EXTERNA_MAX_FILAS", "50"))
    DB_EXTERNA_MAX_CONEXIONES: int = int(os.getenv("DB_EXTERNA_MAX_CONEXIONES", "3"))
    # IP pública desde la que sale el servidor: el cliente la agrega a su firewall.
    DB_EXTERNA_IP_SALIDA: str = os.getenv("DB_EXTERNA_IP_SALIDA", "").strip()

    # ---- Archivos que el agente envía (familia opcional `archivos`, sql/78) ----
    # Bucket S3 privado. Sin bucket = la función queda apagada (503). En AWS se
    # usa el rol IAM de la instancia: no hace falta poner llaves aquí.
    ARCHIVOS_S3_BUCKET: str = os.getenv("ARCHIVOS_S3_BUCKET", "").strip()
    ARCHIVOS_S3_REGION: str = os.getenv("ARCHIVOS_S3_REGION", "us-east-1").strip()
    ARCHIVOS_MAX_POR_NEGOCIO: int = int(os.getenv("ARCHIVOS_MAX_POR_NEGOCIO", "5"))
    # Vida del enlace que descargan Meta/NeuroAPI al enviar un archivo.
    ARCHIVOS_ENLACE_MINUTOS: int = int(os.getenv("ARCHIVOS_ENLACE_MINUTOS", "30"))
    # Tope de envíos de archivo del agente por respuesta.
    ARCHIVOS_MAX_POR_TURNO: int = int(os.getenv("ARCHIVOS_MAX_POR_TURNO", "5"))

    # ---- Canal TikTok (comentarios), spec 002 ----
    # Las claves nunca se devuelven por endpoint ni se escriben en logs. El canal
    # nace apagado: TIKTOK_CANAL_HABILITADO (C22) es la habilitación explícita;
    # las claves solas no lo encienden. No ponerla en true en producción hasta
    # cerrar N1 y N2 de la spec.
    NEUROAPI_TIKTOK_KEY: str = os.getenv("NEUROAPI_TIKTOK_KEY", "").strip()
    NEUROAPI_TIKTOK_WEBHOOK_SECRET: str = os.getenv("NEUROAPI_TIKTOK_WEBHOOK_SECRET", "").strip()
    TIKTOK_CANAL_HABILITADO: bool = _bool_estricto("TIKTOK_CANAL_HABILITADO")  # C22
    TIKTOK_DMS_ACTIVOS: bool = _bool_estricto("TIKTOK_DMS_ACTIVOS")  # C16
    TIKTOK_RESPONDER_A_RESPUESTAS: bool = _bool_estricto("TIKTOK_RESPONDER_A_RESPUESTAS")  # C17
    # Cómo se elige la cuenta en las cinco rutas: cabecera:<nombre>, consulta:<parámetro>
    # o cuerpo:<campo>. Vacío = «no confirmado»: esas llamadas no se envían.
    TIKTOK_SELECTOR_CUENTA: str = os.getenv("TIKTOK_SELECTOR_CUENTA", "").strip()
    # Modo degradado sin selector: una sola cuenta en toda la plataforma.
    TIKTOK_UNA_CUENTA_POR_CLAVE: bool = _bool_estricto("TIKTOK_UNA_CUENTA_POR_CLAVE")
    # IP o CIDR (separados por comas) de los proxies que pueden poner X-Forwarded-For.
    TIKTOK_PROXIES_CONFIANZA: str = os.getenv("TIKTOK_PROXIES_CONFIANZA", "").strip()
    # Mientras sea falso no se evalúa `comentario_propio` (open_id vs account_id, N7).
    TIKTOK_OPEN_ID_IGUAL_ACCOUNT_ID: bool = _bool_estricto("TIKTOK_OPEN_ID_IGUAL_ACCOUNT_ID")
    TIKTOK_SESION_MINUTOS: int = int(os.getenv("TIKTOK_SESION_MINUTOS", "15"))  # C1
    TIKTOK_TIMEOUT_SEGUNDOS: int = int(os.getenv("TIKTOK_TIMEOUT_SEGUNDOS", "15"))  # C2
    TIKTOK_WEBHOOK_MAX_BYTES: int = int(os.getenv("TIKTOK_WEBHOOK_MAX_BYTES", "65536"))  # C3
    TIKTOK_WEBHOOK_MAX_FIRMAS_INVALIDAS_MINUTO_IP: int = int(
        os.getenv("TIKTOK_WEBHOOK_MAX_FIRMAS_INVALIDAS_MINUTO_IP", "120")
    )  # C4
    TIKTOK_RESPUESTA_MAX_CARACTERES: int = int(os.getenv("TIKTOK_RESPUESTA_MAX_CARACTERES", "150"))  # C5
    TIKTOK_AGENTE_MAX_POR_VIDEO_HORA: int = int(os.getenv("TIKTOK_AGENTE_MAX_POR_VIDEO_HORA", "20"))  # C6
    TIKTOK_AGENTE_MAX_POR_NEGOCIO_HORA: int = int(os.getenv("TIKTOK_AGENTE_MAX_POR_NEGOCIO_HORA", "60"))  # C7
    TIKTOK_AGENTE_MAX_ANTIGUEDAD_HORAS: int = int(os.getenv("TIKTOK_AGENTE_MAX_ANTIGUEDAD_HORAS", "24"))  # C8
    TIKTOK_FALLAS_PARA_ATENCION: int = int(os.getenv("TIKTOK_FALLAS_PARA_ATENCION", "5"))  # C9
    TIKTOK_VENTANA_FALLAS_MINUTOS: int = int(os.getenv("TIKTOK_VENTANA_FALLAS_MINUTOS", "30"))  # C10
    TIKTOK_RETENCION_COMENTARIOS_DIAS: int = int(os.getenv("TIKTOK_RETENCION_COMENTARIOS_DIAS", "180"))  # C11
    TIKTOK_RETENCION_ENTREGAS_DIAS: int = int(os.getenv("TIKTOK_RETENCION_ENTREGAS_DIAS", "7"))  # C12
    TIKTOK_VIDEOS_POR_PAGINA: int = int(os.getenv("TIKTOK_VIDEOS_POR_PAGINA", "20"))  # C13
    TIKTOK_AGENTE_REINTENTOS: int = int(os.getenv("TIKTOK_AGENTE_REINTENTOS", "2"))  # C14
    TIKTOK_AGENTE_ESPERA_BARRIDO_MINUTOS: int = int(os.getenv("TIKTOK_AGENTE_ESPERA_BARRIDO_MINUTOS", "3"))  # C15
    TIKTOK_COMENTARIO_MAX_CARACTERES_GUARDADOS: int = int(
        os.getenv("TIKTOK_COMENTARIO_MAX_CARACTERES_GUARDADOS", "2000")
    )  # C18
    TIKTOK_PRUEBAS_POR_MINUTO: int = int(os.getenv("TIKTOK_PRUEBAS_POR_MINUTO", "10"))  # C19
    TIKTOK_WEBHOOK_MAX_POR_MINUTO_CUENTA: int = int(os.getenv("TIKTOK_WEBHOOK_MAX_POR_MINUTO_CUENTA", "600"))  # C20
    TIKTOK_403_VIDEOS_PARA_REVOCADA: int = int(os.getenv("TIKTOK_403_VIDEOS_PARA_REVOCADA", "2"))  # C21
    TIKTOK_PUBLICACION_REINTENTO_SEGUNDOS: int = int(os.getenv("TIKTOK_PUBLICACION_REINTENTO_SEGUNDOS", "120"))  # C23
    TIKTOK_BARRIDO_SEGUNDOS: int = int(os.getenv("TIKTOK_BARRIDO_SEGUNDOS", "60"))  # C24
    TIKTOK_401_VENTANA_MINUTOS: int = int(os.getenv("TIKTOK_401_VENTANA_MINUTOS", "10"))  # C25
    TIKTOK_401_NEGOCIOS_PARA_PLATAFORMA: int = int(os.getenv("TIKTOK_401_NEGOCIOS_PARA_PLATAFORMA", "2"))  # C26

    # ---- Formularios del negocio (services/formularios*.py, sql/87) ----
    # Quién tiene el servicio y cuántos mensajes de WhatsApp al mes se le otorgan
    # desde la línea de la cuenta global: "<uuid>:<cupo>,<uuid>:<cupo>". Vacío =
    # nadie lo tiene. Un tenant fuera de la lista: gestión 403, formulario público 404.
    FORMS_TENANTS: str = os.getenv("FORMS_TENANTS", "").strip()
    # Plantilla aprobada (es_MX) de la cuenta global con 3 variables: {{1}} negocio,
    # {{2}} título del formulario, {{3}} enlace. Interruptor maestro del ENVÍO
    # (crear formularios y recibir respuestas no depende de él); nace apagado.
    FORMS_PLANTILLA_GLOBAL: str = os.getenv("FORMS_PLANTILLA_GLOBAL", "").strip()
    FORMS_ENVIO_ACTIVO: bool = os.getenv("FORMS_ENVIO_ACTIVO", "false").strip().lower() in ("1", "true", "yes", "on")
    FORMS_LIMITE_DESTINATARIOS_ENVIO: int = int(os.getenv("FORMS_LIMITE_DESTINATARIOS_ENVIO", "200"))
    FORMS_LIMITE_ENVIOS_DIA: int = int(os.getenv("FORMS_LIMITE_ENVIOS_DIA", "500"))

    # ---- Agente multimedia (services/agente/multimedia.py, medios.py) ----
    # Se enciende por plan (familia opcional `multimedia`, sql/77); estos son
    # los topes por turno. Una imagen va en base64 (+33 %) y la API admite 5 MB
    # por imagen y 32 MB por petición: de ahí los valores.
    AGENTE_MAX_ADJUNTOS_TURNO: int = int(os.getenv("AGENTE_MAX_ADJUNTOS_TURNO", "5"))
    AGENTE_IMAGEN_MAX_BYTES: int = int(
        os.getenv("AGENTE_IMAGEN_MAX_BYTES", str(3_750_000))
    )
    AGENTE_MEDIA_MAX_BYTES_TURNO: int = int(
        os.getenv("AGENTE_MEDIA_MAX_BYTES_TURNO", str(20 * 1024 * 1024))
    )
    # 100 es el tope de la API para modelos de 200K de contexto (Haiku 4.5).
    AGENTE_PDF_MAX_PAGINAS: int = int(os.getenv("AGENTE_PDF_MAX_PAGINAS", "100"))
    # Texto extraído de un DOCX que se le pasa al modelo, como máximo.
    AGENTE_DOCX_MAX_CARACTERES: int = int(os.getenv("AGENTE_DOCX_MAX_CARACTERES", "60000"))
    # Notas de voz: no se guarda el audio, solo su transcripción. Tope por
    # tamaño (no hay decodificador para medir la duración antes de mandarlo).
    WA_AUDIO_MAX_BYTES: int = int(os.getenv("WA_AUDIO_MAX_BYTES", str(16 * 1024 * 1024)))
    # Transcripción. Solo "groq" por ahora; vacío o sin clave = no se
    # transcribe y el agente ve "[Audio]" como siempre.
    TRANSCRIPCION_PROVIDER: str = os.getenv("TRANSCRIPCION_PROVIDER", "groq").strip().lower()
    GROQ_API_KEY: str = os.getenv("GROQ_API_KEY", "").strip()
    GROQ_API_BASE_URL: str = os.getenv(
        "GROQ_API_BASE_URL", "https://api.groq.com/openai/v1"
    ).rstrip("/")
    TRANSCRIPCION_MODELO: str = os.getenv("TRANSCRIPCION_MODELO", "whisper-large-v3-turbo").strip()
    # Pista de idioma para el reconocedor; vacío = que lo detecte solo.
    TRANSCRIPCION_IDIOMA: str = os.getenv("TRANSCRIPCION_IDIOMA", "es").strip()
    TRANSCRIPCION_TIMEOUT_S: float = float(os.getenv("TRANSCRIPCION_TIMEOUT_S", "30"))
    # Precio del proveedor, para anotar el costo en tenant_token_usage.
    TRANSCRIPCION_USD_POR_HORA: float = float(os.getenv("TRANSCRIPCION_USD_POR_HORA", "0.04"))
    # Ruta de NeuroAPI que devuelve un media de WhatsApp por su id (el webhook
    # lo manda igual que Meta: solo `id`). NeuroAPI no la documenta todavía:
    # vacía = los adjuntos de WhatsApp por NeuroAPI no se descargan. Lleva
    # `{media_id}`, p. ej. /neuroapi/whatsapp/media/{media_id}.
    NEUROAPI_WA_MEDIA_PATH: str = os.getenv("NEUROAPI_WA_MEDIA_PATH", "").strip()

    # Cuánto se espera antes de contestar, para juntar los mensajes sueltos
    # de una ráfaga ("hola" / "una pregunta" / "sobre un corte") en una sola
    # respuesta. Mismo valor que tenía el nodo Wait de n8n.
    AGENTE_ANTIFLOOD_SEGUNDOS: float = float(os.getenv("AGENTE_ANTIFLOOD_SEGUNDOS", "5"))
    # Acepta `dominio_permitido = '*'` en el widget. Es una puerta abierta a
    # cualquier sitio y venía de una prueba de desarrollo (hallazgo 9 de la
    # auditoría del 15/10/2026): en producción se deja apagada y cada tenant
    # registra su dominio real.
    WIDGET_COMODIN_PERMITIDO: bool = os.getenv(
        "WIDGET_COMODIN_PERMITIDO", "false"
    ).strip().lower() in ("1", "true", "yes", "si", "sí")

    # ---- Meta ----
    META_APP_ID: str = os.getenv("META_APP_ID", "")
    META_APP_SECRET: str = os.getenv("META_APP_SECRET", "")
    META_API_VERSION: str = os.getenv("META_API_VERSION", "v26.0")
    META_REDIRECT_URI: str = os.getenv("META_REDIRECT_URI", "")
    # Token del handshake de suscripción del webhook (`hub.verify_token`).
    # Sin valor, el handshake se rechaza: en n8n había uno de respaldo
    # escrito en el propio workflow (hallazgo 6 de la auditoría).
    META_VERIFY_TOKEN: str = os.getenv("META_VERIFY_TOKEN", "")

    # ---- WhatsApp (envío de mensajes, ver services/whatsapp.py) ----
    # Proveedor activo detrás de ProveedorWhatsApp: "neuroapi" | "meta".
    # Hoy "neuroapi" (BSP); el día que la app de Meta tenga Acceso Avanzado
    # aprobado, pasar esto a "meta" no debería tocar ningún router.
    WHATSAPP_PROVIDER: str = os.getenv("WHATSAPP_PROVIDER", "neuroapi")

    # ---- NeuroAPI (NeuroChat) ----
    # API key generada en https://neurochat.com.ec/neuroapi/api-keys con el
    # scope "whatsapp_cloud_api" activo. Va en la cabecera x-api-key de cada
    # request server-to-server.
    NEUROAPI_API_KEY: str = os.getenv("NEUROAPI_API_KEY", "")
    NEUROAPI_API_BASE_URL: str = os.getenv(
        "NEUROAPI_API_BASE_URL", "https://api.neurochat.com.ec/api/v1"
    ).rstrip("/")
    # Secreto para validar la firma HMAC-SHA256 de los webhooks entrantes
    # (cabecera X-Hub-Signature-256: "sha256=..."). Vacío = verificar_webhook()
    # rechaza todo.
    NEUROAPI_WEBHOOK_SECRET: str = os.getenv("NEUROAPI_WEBHOOK_SECRET", "")
    # phone_number_id de Meta a usar como remitente en cuentas multi-número.
    # Opcional: si queda vacío, NeuroAPI usa el primer número activo de la
    # cuenta.
    NEUROAPI_PHONE_NUMBER_ID: str = os.getenv("NEUROAPI_PHONE_NUMBER_ID", "")

    # Secreto del webhook de NeuroAPI Connect Sessions. Se manda como
    # webhook_secret al crear la sesión y NeuroAPI lo usa para firmar todo lo
    # que llega a esa webhook_url: el alta de la cuenta (Embedded Signup) y,
    # ya vinculada, los mensajes entrantes que el backend reenvía a n8n. Es
    # el único secreto que valida ese endpoint. NEUROAPI_WEBHOOK_SECRET queda
    # para NeuroApiProvider.verificar_webhook (services/whatsapp.py), que hoy
    # no usa ningún router. Vacío = ese webhook rechaza todo.
    NEUROAPI_CONNECT_WEBHOOK_SECRET: str = os.getenv("NEUROAPI_CONNECT_WEBHOOK_SECRET", "")

    # API key de NeuroAPI con el scope "instagram_api": la Connect Session de
    # Instagram Direct, el envío (/neuroapi/instagram/send) y la descarga de
    # media (/neuroapi/instagram/media/:id). Es otra key que la de WhatsApp,
    # pero el webhook es el mismo y lo firma el mismo
    # NEUROAPI_CONNECT_WEBHOOK_SECRET. Vacío = no se puede vincular Instagram
    # por NeuroAPI (503) y las cuentas ya vinculadas no pueden descargar media.
    NEUROAPI_INSTA_KEY: str = os.getenv("NEUROAPI_INSTA_KEY", "")

    # ---- Google (cuenta de servicio compartida, para Sheets/Docs) ----
    GOOGLE_SERVICE_ACCOUNT_JSON: str = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "")

    # ---- Login con Google (OAuth de portal_users, opcional) ----
    # Client ID/secret del proyecto de Google Cloud para "Sign in with
    # Google". El frontend usa el client_id para el botón de Google
    # Identity Services; el backend valida el ID token resultante contra
    # el mismo client_id como audiencia (ver services/google_login.py).
    # GOOGLE_CLIENT_SECRET no hace falta para ese flujo (no es un
    # Authorization Code exchange), se deja cargado por si hiciera falta
    # más adelante. .strip() porque el .env trae un espacio colgando al
    # final del client_id.
    GOOGLE_CLIENT_ID: str = os.getenv("GOOGLE_CLIENT_ID", "").strip()
    GOOGLE_CLIENT_SECRET: str = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()

    # ---- SMTP (código de verificación del alta) ----
    SMTP_HOST: str = os.getenv("SMTP_HOST", "")
    # 587 = STARTTLS (lo normal). 465 = TLS directo, se detecta por el número.
    SMTP_PORT: int = int(os.getenv("SMTP_PORT", "587"))
    SMTP_USER: str = os.getenv("SMTP_USER", "")
    SMTP_PASSWORD: str = os.getenv("SMTP_PASSWORD", "")
    SMTP_FROM: str = os.getenv("SMTP_FROM", "")
    SMTP_FROM_NAME: str = os.getenv("SMTP_FROM_NAME", "OperativAI")
    SMTP_STARTTLS: bool = os.getenv("SMTP_STARTTLS", "true").lower() != "false"

    # ---- Términos y condiciones ----
    # Versión del texto de /condiciones y /privacidad que se guarda junto a
    # la aceptación (portal_users.terminos_version). Es la fecha de "Última
    # actualización" de esas páginas: si se cambian los términos, se sube
    # acá y queda registrado quién aceptó cuál texto.
    TERMINOS_VERSION: str = os.getenv("TERMINOS_VERSION", "2026-11-18")

    # ---- Perfil del usuario (routers/perfil.py) ----
    # Foto: tope de peso y de lado. El portal redimensiona en el navegador
    # antes de subir; el backend solo rechaza (no hay Pillow).
    PERFIL_FOTO_MAX_BYTES: int = int(os.getenv("PERFIL_FOTO_MAX_BYTES", str(2 * 1024 * 1024)))
    PERFIL_FOTO_MAX_PX: int = int(os.getenv("PERFIL_FOTO_MAX_PX", "642"))
    # ---- Adjuntos de WhatsApp (services/adjuntos.py) ----
    # Topes de WhatsApp Cloud API para imágenes (5 MB); para documentos el
    # límite de Meta es 100 MB, pero se guardan en Postgres, así que se
    # acota más.
    WA_IMAGEN_MAX_BYTES: int = int(os.getenv("WA_IMAGEN_MAX_BYTES", str(5 * 1024 * 1024)))
    WA_DOCUMENTO_MAX_BYTES: int = int(os.getenv("WA_DOCUMENTO_MAX_BYTES", str(16 * 1024 * 1024)))
    # Recordatorios de perfil incompleto (jobs/perfil_background.py): uno
    # cada 24 h durante los primeros PERFIL_RECORDATORIO_DIAS días naturales
    # desde la creación de la cuenta. El job corre cada
    # PERFIL_RECORDATORIO_INTERVALO_HORAS y manda solo a quien le toca.
    PERFIL_RECORDATORIO_DIAS: int = int(os.getenv("PERFIL_RECORDATORIO_DIAS", "20"))
    PERFIL_RECORDATORIO_INTERVALO_HORAS: int = int(
        os.getenv("PERFIL_RECORDATORIO_INTERVALO_HORAS", "1")
    )

    # Citas vencidas (jobs/reservas_background.py): una cita 'confirmada'
    # cuya hora de fin ya pasó (más la gracia) se da por 'no_asistio'. Se
    # puede corregir a 'completada' después, desde el portal.
    RESERVAS_VENCIDAS_INTERVALO_MINUTOS: int = int(
        os.getenv("RESERVAS_VENCIDAS_INTERVALO_MINUTOS", "15")
    )
    RESERVAS_VENCIDAS_GRACIA_MINUTOS: int = int(
        os.getenv("RESERVAS_VENCIDAS_GRACIA_MINUTOS", "0")
    )

    # Tareas de seguimiento vencidas (jobs/tareas_background.py): una
    # 'pendiente' cuya fecha ya pasó se marca 'vencida'.
    TAREAS_VENCIDAS_INTERVALO_MINUTOS: int = int(
        os.getenv("TAREAS_VENCIDAS_INTERVALO_MINUTOS", "15")
    )

    # Varios números de WhatsApp (spec 005a, jobs/numeros_background.py): cada
    # cuántos minutos se drena la cola de reevaluación del cupo y se revisan las
    # suscripciones vencidas; hora UTC de la retención de 12 meses de las
    # conversaciones ocultas. La limpieza de intentos de alta ajena es horaria.
    NUMEROS_REEVALUACION_INTERVALO_MINUTOS: int = int(
        os.getenv("NUMEROS_REEVALUACION_INTERVALO_MINUTOS", "1")
    )
    NUMEROS_RETENCION_HORA_UTC: int = int(os.getenv("NUMEROS_RETENCION_HORA_UTC", "3"))

    # ---- Reportes de incidencias (services/reportes.py) ----
    # Tope por usuario y hora: un formulario abierto a todos los roles no
    # debe servir para inundar el buzón del equipo.
    REPORTES_MAX_POR_HORA: int = int(os.getenv("REPORTES_MAX_POR_HORA", "3"))
    REPORTE_ADJUNTO_MAX_BYTES: int = int(
        os.getenv("REPORTE_ADJUNTO_MAX_BYTES", str(5 * 1024 * 1024))
    )
    # Una captura de pantalla completa es mucho más grande que una foto de
    # perfil (642 px); 8192 cubre un monitor 8K sin aceptar basura.
    REPORTE_ADJUNTO_MAX_PX: int = int(os.getenv("REPORTE_ADJUNTO_MAX_PX", "8192"))

    # ---- Verificación de correo ----
    CODIGO_VIGENCIA_MINUTOS: int = int(os.getenv("CODIGO_VIGENCIA_MINUTOS", "10"))
    # Tope de intentos fallidos antes de descartar el alta. Con 6 dígitos hay
    # un millón de combinaciones: 5 tiros dejan la probabilidad de acertar a
    # ciegas en 1 entre 200.000.
    CODIGO_MAX_INTENTOS: int = int(os.getenv("CODIGO_MAX_INTENTOS", "5"))
    # Espera mínima entre reenvíos, para que /reenviar-codigo no sirva de
    # ametralladora de correos contra una casilla ajena.
    CODIGO_REENVIO_SEGUNDOS: int = int(os.getenv("CODIGO_REENVIO_SEGUNDOS", "60"))

    # ---- Alertas de background ----
    # Cuánto tiempo sin actualizarse hace que un lead cuente como "sin
    # actividad", y cada cuánto se revisa. Correrlo seguido no insiste con
    # el mismo lead: el propio job no repite una alerta antes de 24h.
    ALERTA_SIN_ACTIVIDAD_DIAS: int = int(os.getenv("ALERTA_SIN_ACTIVIDAD_DIAS", "7"))
    ALERTA_SIN_ACTIVIDAD_INTERVALO_HORAS: int = int(
        os.getenv("ALERTA_SIN_ACTIVIDAD_INTERVALO_HORAS", "1")
    )

    # Hora (0-23, UTC) del resumen diario de alertas sin leer por correo.
    # En UTC y no por tenant a propósito: no hay huso horario guardado por
    # negocio todavía, y una hora fija es mejor que ninguna hasta que haga
    # falta ese nivel de detalle.
    RESUMEN_ALERTAS_HORA_UTC: int = int(os.getenv("RESUMEN_ALERTAS_HORA_UTC", "21"))

    # Cada cuánto se revisan suscripciones vencidas para pausarlas (ver
    # jobs/pagos_background.py). El ciclo es de 30 días; revisarlo cada hora
    # es barato (un solo UPDATE) y deja como mucho una hora de margen entre
    # que vence y que el bloqueo de acceso_pagos.py surte efecto.
    SUSCRIPCION_REVISION_INTERVALO_HORAS: int = int(
        os.getenv("SUSCRIPCION_REVISION_INTERVALO_HORAS", "1")
    )

    # ---- Pasarela de cobro activa ----
    # "stripe" | "mercadopago". Mismo patrón que WHATSAPP_PROVIDER: el
    # módulo de Mercado Pago sigue entero en el código, pero mientras esto
    # diga "stripe" sus endpoints responden 503 y el portal cobra por
    # Stripe. Volver a MP es cambiar esta variable, sin tocar código.
    #
    # El historial de cobros NO depende de esto: las transacciones viejas
    # de Mercado Pago se siguen leyendo igual.
    PAYMENT_PROVIDER: str = os.getenv("PAYMENT_PROVIDER", "stripe").strip().lower()

    # ---- Stripe ----
    # sk_test_... en pruebas, sk_live_... en producción. Sin esto,
    # /api/pagos/crear-pago responde 503 en vez de un 500 al llamar a la API.
    STRIPE_SECRET_KEY: str = os.getenv("STRIPE_SECRET_KEY", "")
    # Pública a propósito: es la que usaría el navegador si algún día se
    # monta Stripe Elements en vez de redirigir al Checkout hospedado.
    STRIPE_PUBLIC_KEY: str = os.getenv("STRIPE_PUBLIC_KEY", "")
    # Secreto de firma del webhook (whsec_...). Lo da el panel de Stripe al
    # crear el endpoint, o `stripe listen` en local. No es la secret key:
    # sirve solo para validar el HMAC de la cabecera Stripe-Signature.
    #
    # Vacío = /api/pagos/stripe/webhook responde 503 y no procesa nada.
    # Mismo criterio de fallar cerrado que MERCADOPAGO_WEBHOOK_SECRET: un
    # webhook de cobros sin validar es alguien regalándose créditos.
    STRIPE_WEBHOOK_SECRET: str = os.getenv("STRIPE_WEBHOOK_SECRET", "")
    # Stripe espera el código de moneda en minúsculas (iso 4217).
    STRIPE_CURRENCY: str = os.getenv("STRIPE_CURRENCY", "mxn").strip().lower()

    # ---- Stripe Connect ----
    # Cobros que cada tenant hace a SUS propios clientes (no a OperativAI).
    # Separado del bloque "Stripe" de arriba a propósito: ese es la
    # facturación de la plataforma a los tenants; esto es la cuenta de
    # Stripe que CADA tenant conecta para cobrarle a los suyos. Usa la
    # misma STRIPE_SECRET_KEY: es la misma cuenta de plataforma la que crea
    # las cuentas Express conectadas.
    #
    # Apagador maestro: en false, /api/pagos/connect/* responde 503 (los
    # links ya generados siguen cobrables en Stripe, esto solo cierra la
    # puerta a generar nuevos y a que el agente los ofrezca).
    STRIPE_CONNECT_ACTIVO: bool = os.getenv("STRIPE_CONNECT_ACTIVO", "false").strip().lower() in (
        "1", "true", "yes",
    )

    # Comisión de la plataforma sobre cada cobro de Connect, como
    # application_fee_amount. Apagado por default: sin esto en true, no se
    # manda application_fee_amount y el 100% del cobro es para el tenant
    # (menos las comisiones de procesamiento propias de Stripe, que paga la
    # cuenta conectada como siempre en un cargo directo).
    STRIPE_CONNECT_APPLICATION_FEE_ACTIVO: bool = os.getenv(
        "STRIPE_CONNECT_APPLICATION_FEE_ACTIVO", "false"
    ).strip().lower() in ("1", "true", "yes")

    # Porcentaje (admite decimales, ej. "2.5") que se queda la plataforma
    # cuando el toggle de arriba está activo. Solo se lee si
    # STRIPE_CONNECT_APPLICATION_FEE_ACTIVO es true; ver la propiedad
    # stripe_connect_fee_bps más abajo para el valor ya validado.
    STRIPE_CONNECT_APPLICATION_FEE_PERCENT: str = os.getenv(
        "STRIPE_CONNECT_APPLICATION_FEE_PERCENT", "0"
    ).strip()

    # Secreto de firma del webhook de Connect (whsec_...). Es OTRO endpoint
    # en el panel de Stripe, no una casilla sobre el de arriba: el parámetro
    # `connect` de un webhook endpoint se fija al crearlo y no se le puede
    # agregar después a uno que ya existe (confirmado en docs.stripe.com),
    # así que apunta a la MISMA URL pero Stripe le da un secreto propio.
    # routers/pagos_stripe.py prueba STRIPE_WEBHOOK_SECRET y, si no valida,
    # este, antes de rechazar el evento con 401.
    STRIPE_CONNECT_WEBHOOK_SECRET: str = os.getenv("STRIPE_CONNECT_WEBHOOK_SECRET", "")

    # ---- Mercado Pago (deshabilitado; ver PAYMENT_PROVIDER) ----
    MERCADOPAGO_ACCESS_TOKEN: str = os.getenv("MERCADOPAGO_ACCESS_TOKEN", "")
    # Pública a propósito: es la que el navegador usa si algún día se monta
    # el Brick de checkout en vez de redirigir al init_point.
    MERCADOPAGO_PUBLIC_KEY: str = os.getenv("MERCADOPAGO_PUBLIC_KEY", "")
    # Secreto de firma del webhook (panel de MP > Webhooks > "Clave secreta").
    # No es el access token: sirve solo para validar el HMAC de x-signature.
    #
    # Vacío = /api/pagos/webhook responde 503 y no procesa nada. Mismo
    # criterio de fallar cerrado que N8N_INTERNAL_TOKEN: un webhook de
    # cobros sin validar es alguien regalándose créditos.
    MERCADOPAGO_WEBHOOK_SECRET: str = os.getenv("MERCADOPAGO_WEBHOOK_SECRET", "")
    # Moneda de los cobros. El portal formatea montos en MXN (ver
    # lib/formato.ts), así que el default acompaña.
    MERCADOPAGO_CURRENCY: str = os.getenv("MERCADOPAGO_CURRENCY", "MXN")
    # A dónde vuelve el comprador al terminar el checkout. Sin esto, las
    # back_urls apuntarían a localhost en producción.
    BASE_URL_FRONTEND: str = os.getenv("BASE_URL_FRONTEND", "http://localhost:3000").rstrip("/")
    # URL pública del backend, para la notification_url del webhook. En
    # local no sirve localhost: Mercado Pago tiene que poder alcanzarla
    # (ngrok o similar).
    BASE_URL_BACKEND: str = os.getenv("BASE_URL_BACKEND", "http://localhost:8000").rstrip("/")

    # ---- Panel de plataforma (nivel gerencia) ----
    # Cuántas unidades de la moneda de cobro vale un dólar. El costo de los
    # modelos llega en USD (tenant_token_usage.costo_usd) y los planes se
    # cobran en STRIPE_CURRENCY / MERCADOPAGO_CURRENCY, así que el margen
    # por negocio necesita esta conversión.
    #
    # Es el respaldo manual: si BANXICO_TOKEN está configurado y la moneda
    # de cobro es MXN, services/banxico.py usa el FIX oficial y este valor
    # solo entra si Banxico falla y nunca hubo un valor en caché (ver
    # services/banxico.obtener_tipo_cambio, que decide la fuente final).
    #
    # Sin default a propósito: un tipo de cambio inventado da márgenes que
    # parecen datos. Vacío = el panel muestra el costo en USD y deja el
    # margen en null en vez de calcularlo mal. Si la moneda de cobro ya es
    # USD, se asume 1 (esa regla vive en obtener_tipo_cambio, no acá).
    TIPO_CAMBIO_USD: str = os.getenv("TIPO_CAMBIO_USD", "").strip()

    # Token del SIE API de Banxico (se pide gratis en
    # https://www.banxico.org.mx/SieAPIRest/service/v1/token). Con esto
    # configurado, el margen usa el tipo de cambio FIX del día en vez del
    # valor manual de arriba. Solo aplica si la moneda de cobro es MXN: el
    # FIX es pesos por dólar y no significa nada para otra moneda.
    BANXICO_TOKEN: str = os.getenv("BANXICO_TOKEN", "").strip()

    # Consumo anómalo: un tenant cuyo consumo de las últimas 24 h supera
    # FACTOR veces su promedio diario de los 7 días previos. El PISO es el
    # promedio mínimo que se asume, para que un negocio nuevo (promedio 0)
    # no dispare una alerta con sus primeras diez respuestas: con 5 y
    # 20 000, hacen falta 100 000 tokens en un día para que suene.
    CONSUMO_ANOMALO_FACTOR: float = float(os.getenv("CONSUMO_ANOMALO_FACTOR", "5"))
    CONSUMO_ANOMALO_PISO_TOKENS: int = int(os.getenv("CONSUMO_ANOMALO_PISO_TOKENS", "20000"))
    CONSUMO_ANOMALO_INTERVALO_HORAS: int = int(
        os.getenv("CONSUMO_ANOMALO_INTERVALO_HORAS", "1")
    )

    # Vida del token de "ver como el negocio". Corto a propósito: no hay
    # refresh, así que al vencer el gerente vuelve a su propia sesión y
    # tiene que pedir otro (con otro motivo, que queda en la bitácora).
    IMPERSONACION_MINUTOS: int = int(os.getenv("IMPERSONACION_MINUTOS", "30"))

    # "Ver como" con escritura (sql/40_acceso_soporte_escritura.sql): cuánto
    # tiene el dueño para responder una solicitud, y qué cargos de
    # gerencia_users pueden pedirla (comparados sin mayúsculas, exactos).
    ACCESO_SOPORTE_VIGENCIA_MINUTOS: int = int(os.getenv("ACCESO_SOPORTE_VIGENCIA_MINUTOS", "30"))
    ACCESO_SOPORTE_CARGOS: frozenset[str] = frozenset(
        c.strip().lower()
        for c in os.getenv("ACCESO_SOPORTE_CARGOS", "gerencia,developer,ti").split(",")
        if c.strip()
    )

    # ---- Push a la app móvil (Expo Push Service) ----
    # Opcional: solo hace falta si en el proyecto de EAS se activó "Enhanced
    # Security for Push Notifications". Sin él, Expo acepta el envío igual.
    EXPO_ACCESS_TOKEN: str = os.getenv("EXPO_ACCESS_TOKEN", "")
    # Apagar los push sin tocar código (pruebas, entorno local sin red).
    PUSH_ACTIVO: bool = os.getenv("PUSH_ACTIVO", "true").strip().lower() in ("1", "true", "yes")

    # ---- CORS ----
    FRONTEND_ORIGINS: list[str] = [
        o.strip()
        for o in os.getenv("FRONTEND_ORIGINS", "http://localhost:3000").split(",")
        if o.strip()
    ]

    @property
    def graph_url(self) -> str:
        return f"https://graph.facebook.com/{self.META_API_VERSION}"

    @property
    def smtp_configurado(self) -> bool:
        """Sin host ni remitente no hay a dónde ni de parte de quién mandar."""
        return bool(self.SMTP_HOST and self.SMTP_FROM)

    @property
    def mercadopago_configurado(self) -> bool:
        """Sin access token no se puede crear una preferencia ni consultar un pago."""
        return bool(self.MERCADOPAGO_ACCESS_TOKEN)

    @property
    def stripe_activo(self) -> bool:
        return self.PAYMENT_PROVIDER == "stripe"

    @property
    def mercadopago_activo(self) -> bool:
        return self.PAYMENT_PROVIDER == "mercadopago"

    @property
    def stripe_configurado(self) -> bool:
        """Sin secret key no se puede crear un Checkout ni consultar un pago."""
        return bool(self.STRIPE_SECRET_KEY)

    @property
    def stripe_connect_configurado(self) -> bool:
        """Sin secret key no se puede crear una cuenta Express ni un Account Link."""
        return bool(self.STRIPE_SECRET_KEY)

    @property
    def stripe_connect_fee_bps(self) -> int:
        """
        STRIPE_CONNECT_APPLICATION_FEE_PERCENT parseado a basis points
        (2.5% -> 250), o 0 si el toggle está apagado o el valor no es un
        número válido. Basis points y no el Decimal del porcentaje: así el
        cálculo del application_fee_amount es una multiplicación entera
        sobre centavos, sin arrastrar más Decimal del necesario.
        """
        if not self.STRIPE_CONNECT_APPLICATION_FEE_ACTIVO:
            return 0
        try:
            porcentaje = Decimal(self.STRIPE_CONNECT_APPLICATION_FEE_PERCENT)
        except InvalidOperation:
            return 0
        if porcentaje <= 0:
            return 0
        return int((porcentaje * 100).to_integral_value())

    @property
    def neuroapi_configurado(self) -> bool:
        """Sin API key no se puede autenticar ninguna llamada a NeuroAPI."""
        return bool(self.NEUROAPI_API_KEY)

    @property
    def neuroapi_connect_configurado(self) -> bool:
        """
        Misma API key que el envío de mensajes (services/whatsapp.py): es la
        misma cuenta de NeuroAPI, solo que Connect Sessions es otro endpoint
        de esa cuenta.
        """
        return bool(self.NEUROAPI_API_KEY)

    @property
    def instagram_neuroapi_configurado(self) -> bool:
        """Vincular Instagram Direct por NeuroAPI: su key propia y el secreto del webhook."""
        return bool(self.NEUROAPI_INSTA_KEY and self.NEUROAPI_CONNECT_WEBHOOK_SECRET)

    @property
    def moneda_cobro(self) -> str:
        """Moneda en la que se cobran los planes, según la pasarela activa."""
        if self.mercadopago_activo:
            return self.MERCADOPAGO_CURRENCY.lower()
        return self.STRIPE_CURRENCY

    @property
    def tipo_cambio_usd_manual(self) -> Decimal | None:
        """
        TIPO_CAMBIO_USD ya parseado, o None si está vacío o no es un número
        válido. Un valor mal escrito cuenta como no configurado: mejor sin
        margen que con uno calculado sobre un número que no es.

        Es el respaldo, no la fuente preferida — ver
        services/banxico.obtener_tipo_cambio, que decide entre esto y el
        FIX de Banxico. El atajo de "moneda de cobro ya es USD" también
        vive allá, no acá: esta propiedad es solo el parseo del valor manual.
        """
        try:
            valor = Decimal(self.TIPO_CAMBIO_USD)
        except (InvalidOperation, ValueError):
            return None
        return valor if valor > 0 else None

    @property
    def banxico_configurado(self) -> bool:
        """Sin token no hay llamada; con moneda distinta de MXN, el FIX no aplica."""
        return bool(self.BANXICO_TOKEN) and self.moneda_cobro == "mxn"

    @property
    def google_login_configurado(self) -> bool:
        """Sin client_id no se puede validar la audiencia del ID token."""
        return bool(self.GOOGLE_CLIENT_ID)

    @property
    def tiktok_configurado(self) -> bool:
        """Hay clave del proveedor y secreto del webhook (no dice si el canal está encendido)."""
        return bool(self.NEUROAPI_TIKTOK_KEY and self.NEUROAPI_TIKTOK_WEBHOOK_SECRET)

    @property
    def tiktok_selector_ok(self) -> bool:
        """Hay selector de cuenta confirmado o se usa el modo de una cuenta por clave."""
        return bool(self.TIKTOK_SELECTOR_CUENTA) or self.TIKTOK_UNA_CUENTA_POR_CLAVE is True

    @property
    def tiktok_disponible(self) -> bool:
        """Todo lo que usa el proveedor y el webhook de TikTok se decide con esto (RF-2 CA6, RF-31)."""
        return (
            self.tiktok_configurado
            and self.TIKTOK_CANAL_HABILITADO is True
            and self.tiktok_selector_ok
        )

    def _validar_tiktok(self) -> None:
        """Reglas de arranque del canal TikTok (spec 002). Nunca incluye valores de secretos."""
        enteros = (
            "TIKTOK_SESION_MINUTOS", "TIKTOK_TIMEOUT_SEGUNDOS", "TIKTOK_WEBHOOK_MAX_BYTES",
            "TIKTOK_WEBHOOK_MAX_FIRMAS_INVALIDAS_MINUTO_IP", "TIKTOK_RESPUESTA_MAX_CARACTERES",
            "TIKTOK_AGENTE_MAX_POR_VIDEO_HORA", "TIKTOK_AGENTE_MAX_POR_NEGOCIO_HORA",
            "TIKTOK_AGENTE_MAX_ANTIGUEDAD_HORAS", "TIKTOK_FALLAS_PARA_ATENCION",
            "TIKTOK_VENTANA_FALLAS_MINUTOS", "TIKTOK_RETENCION_COMENTARIOS_DIAS",
            "TIKTOK_RETENCION_ENTREGAS_DIAS", "TIKTOK_VIDEOS_POR_PAGINA", "TIKTOK_AGENTE_REINTENTOS",
            "TIKTOK_AGENTE_ESPERA_BARRIDO_MINUTOS", "TIKTOK_COMENTARIO_MAX_CARACTERES_GUARDADOS",
            "TIKTOK_PRUEBAS_POR_MINUTO", "TIKTOK_WEBHOOK_MAX_POR_MINUTO_CUENTA",
            "TIKTOK_403_VIDEOS_PARA_REVOCADA", "TIKTOK_PUBLICACION_REINTENTO_SEGUNDOS",
            "TIKTOK_BARRIDO_SEGUNDOS", "TIKTOK_401_VENTANA_MINUTOS", "TIKTOK_401_NEGOCIOS_PARA_PLATAFORMA",
        )
        for nombre in enteros:
            if getattr(self, nombre) < 1:
                raise RuntimeError(f"{nombre} debe ser un entero mayor o igual que 1")
        if self.TIKTOK_PUBLICACION_REINTENTO_SEGUNDOS <= self.TIKTOK_TIMEOUT_SEGUNDOS:
            raise RuntimeError(
                "TIKTOK_PUBLICACION_REINTENTO_SEGUNDOS debe ser mayor que TIKTOK_TIMEOUT_SEGUNDOS"
            )
        for nombre in (
            "TIKTOK_CANAL_HABILITADO", "TIKTOK_DMS_ACTIVOS", "TIKTOK_RESPONDER_A_RESPUESTAS",
            "TIKTOK_UNA_CUENTA_POR_CLAVE", "TIKTOK_OPEN_ID_IGUAL_ACCOUNT_ID",
        ):
            if not isinstance(getattr(self, nombre), bool):
                raise RuntimeError(f"{nombre} debe ser true o false")
        for item in self.TIKTOK_PROXIES_CONFIANZA.split(","):
            item = item.strip()
            if not item:
                continue
            try:
                ipaddress.ip_network(item, strict=False)
            except ValueError:
                raise RuntimeError(
                    "TIKTOK_PROXIES_CONFIANZA tiene una entrada que no es IP ni CIDR"
                ) from None
        if self.TIKTOK_CANAL_HABILITADO and not (self.tiktok_configurado and self.tiktok_selector_ok):
            raise RuntimeError(
                "TIKTOK_CANAL_HABILITADO está encendida pero falta NEUROAPI_TIKTOK_KEY, "
                "NEUROAPI_TIKTOK_WEBHOOK_SECRET o el selector de cuenta "
                "(TIKTOK_SELECTOR_CUENTA o TIKTOK_UNA_CUENTA_POR_CLAVE)"
            )
        log_tiktok = logging.getLogger("operativai.config")
        if not self.NEUROAPI_TIKTOK_KEY:
            log_tiktok.warning(
                "NEUROAPI_TIKTOK_KEY sin configurar: el canal de TikTok queda apagado (503)."
            )
        if not self.NEUROAPI_TIKTOK_WEBHOOK_SECRET:
            log_tiktok.warning(
                "NEUROAPI_TIKTOK_WEBHOOK_SECRET sin configurar: el webhook de TikTok "
                "va a responder 503 y el canal queda apagado."
            )

    def validate(self) -> None:
        """Falla temprano si falta algo crítico, en vez de a media petición."""
        faltantes = []
        if not self.JWT_SECRET:
            faltantes.append("JWT_SECRET")
        if not self.META_APP_ID:
            faltantes.append("META_APP_ID")
        if not self.META_APP_SECRET:
            faltantes.append("META_APP_SECRET")
        if faltantes:
            raise RuntimeError(
                f"Faltan variables de entorno: {', '.join(faltantes)}"
            )
        principal = self.GERENCIA_PRINCIPAL_EMAIL
        if principal and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", principal):
            raise RuntimeError("GERENCIA_PRINCIPAL_EMAIL no es un correo válido")
        self._validar_tiktok()
        from services.formularios_reglas import parsear_tenants_formularios

        parsear_tenants_formularios(self.FORMS_TENANTS)  # lanza ValueError si está mal

        # El SMTP no se exige: sin él la app arranca igual y los códigos van
        # al log, que es lo cómodo en local. Pero avisa fuerte, porque en un
        # servidor de verdad eso significa que nadie recibe su código.
        if not self.smtp_configurado:
            logging.getLogger("operativai.config").warning(
                "SMTP sin configurar (falta SMTP_HOST o SMTP_FROM). Los códigos "
                "de verificación se van a escribir en el log en vez de enviarse."
            )

        # Los avisos de cita salen del número principal de cada negocio (spec 007):
        # AVISOS_CITA_WHATSAPP_ACTIVOS ya no necesita la cuenta global. Solo la
        # respuesta fija a un aviso (AVISOS_CUENTA_GLOBAL_RESPUESTA_ACTIVA) la sigue usando.
        if self.AVISOS_CUENTA_GLOBAL_RESPUESTA_ACTIVA and not self.AVISOS_CUENTA_GLOBAL_TENANT_ID:
            logging.getLogger("operativai.config").warning(
                "AVISOS_CUENTA_GLOBAL_RESPUESTA_ACTIVA está activa pero "
                "AVISOS_CUENTA_GLOBAL_TENANT_ID está vacío: la respuesta fija a los "
                "avisos no va a poder enviarse."
            )

        # Tampoco se exige: un tenant que solo usa el portal no necesita el
        # endpoint de eventos. Pero si n8n va a llamarlo y esto falta, todas
        # las llamadas se van a rechazar con 503 y conviene verlo al arrancar
        # y no cuando se pierda el primer lead.
        if not self.N8N_INTERNAL_TOKEN:
            logging.getLogger("operativai.config").warning(
                "N8N_INTERNAL_TOKEN sin configurar: /api/eventos/* va a "
                "responder 503. Llénalo si n8n tiene que reportar mensajes "
                "entrantes al módulo de vendedores."
            )

        # Los cobros no se exigen: un despliegue sin pasarela arranca igual.
        # Pero se avisa por separado de la llave y del secreto del webhook,
        # porque rompen cosas distintas (crear el pago vs. acreditarlo).
        log_config = logging.getLogger("operativai.config")

        if self.PAYMENT_PROVIDER not in ("stripe", "mercadopago"):
            raise RuntimeError(
                f"PAYMENT_PROVIDER inválido: {self.PAYMENT_PROVIDER!r}. "
                "Usa 'stripe' o 'mercadopago'."
            )

        if self.stripe_activo:
            if not self.stripe_configurado:
                log_config.warning(
                    "STRIPE_SECRET_KEY sin configurar: /api/pagos/crear-pago "
                    "va a responder 503."
                )
            elif not self.STRIPE_WEBHOOK_SECRET:
                log_config.warning(
                    "STRIPE_WEBHOOK_SECRET sin configurar: se pueden crear "
                    "pagos pero /api/pagos/stripe/webhook los va a rechazar, "
                    "así que ningún cobro se acreditará."
                )
        else:
            if not self.mercadopago_configurado:
                log_config.warning(
                    "MERCADOPAGO_ACCESS_TOKEN sin configurar: "
                    "/api/pagos/crear-pago va a responder 503."
                )
            elif not self.MERCADOPAGO_WEBHOOK_SECRET:
                log_config.warning(
                    "MERCADOPAGO_WEBHOOK_SECRET sin configurar: se pueden crear "
                    "pagos pero /api/pagos/webhook los va a rechazar, así que "
                    "ningún cobro se acreditará."
                )

        # Igual criterio: un despliegue puede no mandar WhatsApp todavía.
        # Pero si WHATSAPP_PROVIDER=neuroapi y falta la API key, todo envío
        # va a fallar en el primer request y conviene verlo al arrancar.
        if self.WHATSAPP_PROVIDER == "neuroapi" and not self.neuroapi_configurado:
            logging.getLogger("operativai.config").warning(
                "NEUROAPI_API_KEY sin configurar: los envíos de WhatsApp vía "
                "NeuroAPI van a fallar."
            )
            if not self.NEUROAPI_WEBHOOK_SECRET:
                logging.getLogger("operativai.config").warning(
                    "NEUROAPI_WEBHOOK_SECRET sin configurar: "
                    "verificar_webhook() va a rechazar todos los webhooks "
                    "entrantes de NeuroAPI."
                )

        # Independiente de WHATSAPP_PROVIDER: Connect Sessions es el alta de
        # la cuenta (Embedded Signup), no el envío de mensajes, así que un
        # tenant puede usarlo aunque el proveedor activo de envío sea otro.
        if not self.NEUROAPI_CONNECT_WEBHOOK_SECRET:
            logging.getLogger("operativai.config").warning(
                "NEUROAPI_CONNECT_WEBHOOK_SECRET sin configurar: "
                "/api/canales/whatsapp/neuroapi/webhook va a rechazar todo, "
                "así que ninguna vinculación automática de WhatsApp ni de "
                "Instagram se completará."
            )
        if not self.NEUROAPI_INSTA_KEY:
            logging.getLogger("operativai.config").warning(
                "NEUROAPI_INSTA_KEY sin configurar: no se puede vincular "
                "Instagram Direct por NeuroAPI (503) ni descargar su media."
            )
        elif not self.AGENTE_EN_CODIGO:
            # n8n envía Instagram por Graph con page_id; una cuenta vinculada
            # por NeuroAPI no tiene page_id, así que solo la contesta el agente
            # en código.
            logging.getLogger("operativai.config").warning(
                "AGENTE_EN_CODIGO apagada: las cuentas de Instagram vinculadas "
                "por NeuroAPI reciben mensajes, pero n8n no puede contestarlas."
            )

        # El agente en código atiende el mismo tráfico que n8n: si está
        # encendido a medias, los clientes se quedan sin respuesta (o la
        # reciben dos veces si además n8n sigue suscrito al webhook).
        if self.AGENTE_EN_CODIGO:
            log_agente = logging.getLogger("operativai.config")
            if not self.ANTHROPIC_API_KEY:
                log_agente.warning(
                    "AGENTE_EN_CODIGO está encendida pero falta ANTHROPIC_API_KEY: "
                    "el agente no va a poder responder."
                )
            if not self.META_VERIFY_TOKEN:
                log_agente.warning(
                    "AGENTE_EN_CODIGO está encendida pero falta META_VERIFY_TOKEN: "
                    "no se podrá (re)suscribir el webhook en Meta."
                )
            if not self.N8N_INTERNAL_TOKEN:
                log_agente.warning(
                    "AGENTE_EN_CODIGO está encendida pero falta N8N_INTERNAL_TOKEN: "
                    "WhatsApp por NeuroAPI no llegará al agente (el proxy interno "
                    "de services/entrada_mensajes.py no puede autenticarse contra "
                    "/api/canales/entrada) y esos mensajes se rechazarán con 403. "
                    "Meta directo, Instagram, Facebook y el widget no dependen de "
                    "esto."
                )
            if self.TRANSCRIPCION_PROVIDER == "groq" and not self.GROQ_API_KEY:
                log_agente.info(
                    "GROQ_API_KEY sin configurar: las notas de voz no se transcriben "
                    "y el agente las sigue viendo como [Audio]."
                )
            if not self.NEUROAPI_WA_MEDIA_PATH:
                log_agente.info(
                    "NEUROAPI_WA_MEDIA_PATH sin configurar: las imágenes, documentos "
                    "y audios de WhatsApp por NeuroAPI no se descargan."
                )
            if self.WIDGET_COMODIN_PERMITIDO:
                log_agente.warning(
                    "WIDGET_COMODIN_PERMITIDO está encendida: un tenant con "
                    "dominio_permitido='*' acepta su widget desde cualquier sitio. "
                    "Apágala en producción."
                )

        # Tampoco se exige: el alta y el login con correo siguen funcionando
        # sin esto. Pero si falta, POST /auth/google responde 503 y el botón
        # de Google del portal no sirve para nada.
        if not self.google_login_configurado:
            logging.getLogger("operativai.config").warning(
                "GOOGLE_CLIENT_ID sin configurar: POST /api/auth/google va a "
                "responder 503 y el botón de Google no va a funcionar."
            )


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
