"""Schemas de entrada y salida de la API."""

import re
from datetime import date, datetime, time, timezone
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, EmailStr, Field, StrictBool, field_validator, model_validator

from services.limites_agente import HISTORIAL_MAX, HISTORIAL_MIN, MODELOS_AGENTE, ordenar_modelos
from services.politica_password import MAXIMO as PASSWORD_MAX
from services.politica_password import validar_password_nueva


# ============================================================
# AUTH
# ============================================================
# Contraseña que se elige ahora (registro, invitación, restablecer): 8+
# caracteres con letra, número y un símbolo de @#$%.: (services/politica_password.py).
# El login NO la usa: las contraseñas ya registradas siguen valiendo.
PasswordNueva = Annotated[str, Field(max_length=PASSWORD_MAX), AfterValidator(validar_password_nueva)]


class _ConfirmaPassword(BaseModel):
    """
    `password_confirmacion` es opcional porque hay clientes (app) que todavía
    no lo mandan; el portal siempre lo manda. Si llega y no coincide es un 422
    y no se guarda nada (ni el alta pendiente ni la cuenta).
    """
    password_confirmacion: str | None = Field(default=None, max_length=PASSWORD_MAX)

    @model_validator(mode="after")
    def _coinciden(self):
        if self.password_confirmacion is not None and self.password_confirmacion != self.password:
            raise ValueError("Las contraseñas no coinciden")
        return self


class RegistroIn(_ConfirmaPassword):
    email: EmailStr
    password: PasswordNueva
    full_name: str | None = None
    nombre_negocio: str = Field(min_length=2, max_length=255)
    # Obligatorio y sin valor por defecto: ausente o false es un 422 y no se
    # guarda ni el alta pendiente. strict=True para que "true" o 1 tampoco
    # cuenten como aceptación.
    acepta_terminos: Annotated[bool, Field(strict=True)]

    @field_validator("acepta_terminos")
    @classmethod
    def _debe_aceptar(cls, v: bool) -> bool:
        if v is not True:
            raise ValueError("Debes aceptar los Términos y Condiciones para crear tu cuenta")
        return v


class VerificacionPendienteOut(BaseModel):
    """
    Respuesta de /registro y /reenviar-codigo. No trae tokens: la cuenta
    todavía no existe. El frontend usa esto para pasar al paso del código.
    """
    email: EmailStr
    expira_en_minutos: int
    reenviar_en_segundos: int


class VerificarCodigoIn(BaseModel):
    email: EmailStr
    # Exactamente 6 dígitos. Se valida acá para no gastar un argon2 por
    # cada cadena cualquiera que llegue.
    codigo: str = Field(pattern=r"^\d{6}$")


class ReenviarCodigoIn(BaseModel):
    email: EmailStr


class SolicitarRecuperacionIn(BaseModel):
    """Body de POST /auth/recuperar/solicitar."""
    email: EmailStr


class RecuperacionSolicitadaOut(BaseModel):
    """
    Respuesta de POST /auth/recuperar/solicitar. Siempre la misma, exista o
    no la cuenta: no dice si se mandó un código, solo cómo funciona si sí.
    """
    expira_en_minutos: int
    reenviar_en_segundos: int


class RestablecerPasswordIn(_ConfirmaPassword):
    """Body de POST /auth/recuperar/restablecer."""
    email: EmailStr
    # Exactamente 6 dígitos: se valida acá para no gastar un argon2 por
    # cada cadena cualquiera que llegue.
    codigo: str = Field(pattern=r"^\d{6}$")
    password: PasswordNueva


# ============================================================
# PERFIL DEL USUARIO (routers/perfil.py)
# ============================================================
GeneroPerfil = Literal["femenino", "masculino", "prefiero_no_decirlo"]

# Letras de cualquier alfabeto (con acentos, ñ, ü), separadas por espacio,
# apóstrofo, guion o punto: "María José", "O'Connor", "Pérez-Ruiz", "Ma.".
# Sin dígitos ni símbolos. [^\W\d_] es "una letra" en re con Unicode.
_PATRON_NOMBRE = re.compile(r"^[^\W\d_](?:[^\W\d_]|[ '’\-.])*$")

EDAD_MINIMA = 18
EDAD_MAXIMA = 120

# Obligatorios para que el perfil cuente como completo. apellido_materno,
# empresa y la foto son opcionales.
CAMPOS_PERFIL_OBLIGATORIOS = ("nombres", "apellido_paterno", "fecha_nacimiento", "genero")


def _limpiar_texto(v: str | None) -> str | None:
    """Recorta, colapsa espacios repetidos y convierte '' en None."""
    if v is None:
        return None
    v = " ".join(v.split())
    return v or None


def _edad(nacimiento: date, hoy: date) -> int:
    return hoy.year - nacimiento.year - ((hoy.month, hoy.day) < (nacimiento.month, nacimiento.day))


class PerfilIn(BaseModel):
    """
    PUT /api/perfil: el perfil entero, como lo dejó el formulario. null (o
    vacío) en un campo lo deja vacío.

    Se puede guardar a medias: un obligatorio vacío no es error, solo deja el
    perfil incompleto (y los recordatorios siguen). Lo que sí viene tiene que
    ser válido.
    """

    nombres: str | None = Field(default=None, max_length=100)
    apellido_paterno: str | None = Field(default=None, max_length=100)
    apellido_materno: str | None = Field(default=None, max_length=100)
    fecha_nacimiento: date | None = None
    genero: GeneroPerfil | None = None
    # El nombre del negocio ya no se guarda aquí (era un dato por usuario que
    # nunca tocaba tenants.name): se cambia con PUT /perfil/negocio.

    @field_validator("nombres", "apellido_paterno", "apellido_materno", mode="after")
    @classmethod
    def _nombre_valido(cls, v: str | None) -> str | None:
        v = _limpiar_texto(v)
        if v is not None and not _PATRON_NOMBRE.match(v):
            raise ValueError("Solo letras, espacios, guion, apóstrofo o punto")
        return v


    @field_validator("fecha_nacimiento")
    @classmethod
    def _fecha_valida(cls, v: date | None) -> date | None:
        if v is None:
            return None
        hoy = datetime.now(timezone.utc).date()
        if v > hoy:
            raise ValueError("La fecha de nacimiento no puede ser futura")
        edad = _edad(v, hoy)
        if edad < EDAD_MINIMA:
            raise ValueError(f"Debes tener al menos {EDAD_MINIMA} años")
        if edad > EDAD_MAXIMA:
            raise ValueError("Revisa la fecha de nacimiento")
        return v


class NegocioNombreIn(BaseModel):
    """PUT /api/perfil/negocio: nuevo nombre del negocio (global, solo el dueño)."""

    nombre: str = Field(min_length=2, max_length=255)

    @field_validator("nombre", mode="after")
    @classmethod
    def _nombre(cls, v: str) -> str:
        v = _limpiar_texto(v) or ""
        if len(v) < 2:
            raise ValueError("El nombre del negocio debe tener al menos 2 caracteres")
        return v


class CategoriaCorreoOut(BaseModel):
    id: str
    etiqueta: str
    descripcion: str
    activo: bool


class PreferenciasCorreoOut(BaseModel):
    categorias: list[CategoriaCorreoOut]


class PreferenciasCorreoIn(BaseModel):
    """PUT /api/preferencias/correo: solo las categorías que cambian, {id: activa}."""

    categorias: dict[str, bool] = Field(min_length=1)


class PerfilOut(BaseModel):
    nombres: str | None
    apellido_paterno: str | None
    apellido_materno: str | None
    fecha_nacimiento: date | None
    genero: GeneroPerfil | None
    empresa: str | None
    completo: bool
    # Claves de CAMPOS_PERFIL_OBLIGATORIOS que siguen vacías.
    faltantes: list[str]
    tiene_foto: bool
    foto_version: str | None
    # Días que quedan de recordatorios mientras esté incompleto; None si ya
    # está completo o si la ventana de recordatorios ya pasó.
    recordatorio_dias_restantes: int | None


class LoginIn(BaseModel):
    email: EmailStr
    password: str
    # Solo hace falta la primera vez de una cuenta que todavía no aceptó los
    # términos: sin él el backend responde 428 y el portal pide la aceptación.
    acepta_terminos: bool = False


class GoogleLoginIn(BaseModel):
    """ID token (JWT) que entrega el botón "Sign in with Google" del portal."""
    credential: str
    # Aquí no puede ser obligatorio: el mismo endpoint sirve para entrar
    # (cuenta ya aceptada) y para darse de alta. Una cuenta nueva sin
    # aceptación no se crea (428).
    acepta_terminos: bool = False


class TokenOut(BaseModel):
    """
    `refresh_token` va `None` para el portal web (spec 006): el refresh
    viaja en una cookie HttpOnly que esta respuesta ya dejó puesta
    (`Set-Cookie`), no en el cuerpo. Solo la app móvil, que no puede usar
    cookies de navegador, lo recibe aquí (`X-Cliente: movil`).
    """
    access_token: str
    refresh_token: str | None = None
    token_type: Literal["bearer"] = "bearer"


class RefreshIn(BaseModel):
    """
    Body de /auth/refresh y /auth/logout. Opcional: el portal web no manda
    nada (el refresh va en la cookie); solo la app móvil, o un cliente web
    viejo mientras dure `REFRESH_BODY_LEGACY`, lo rellenan.
    """
    refresh_token: str | None = None


class UsuarioOut(BaseModel):
    id: UUID
    email: str
    full_name: str | None
    role: str
    tenant_id: UUID | None
    nombre_negocio: str | None = None
    es_gerencia_plataforma: bool = False
    # Solo cuando la sesión es un "ver como" de plataforma: correo del
    # gerente que está mirando y cuándo vence. El portal los usa para el
    # aviso permanente de modo solo lectura.
    impersonado_por: str | None = None
    impersonacion_expira: datetime | None = None
    # En "ver como": hasta cuándo el dueño autorizó editar; None = solo lectura.
    impersonacion_escritura_hasta: datetime | None = None
    # Perfil personal (routers/perfil.py). Van acá para que el sidebar pinte
    # nombre, foto e indicador de "faltan datos" sin otra petición.
    nombres: str | None = None
    apellido_paterno: str | None = None
    perfil_completo: bool = False
    # Cambia cada vez que se sube o borra la foto: el portal la usa para no
    # mostrar una foto vieja cacheada. None = sin foto.
    foto_version: str | None = None
    # Cuenta nueva que todavía no contestó ni omitió el cuestionario de
    # bienvenida (services/onboarding.py). Solo para owner/superadmin, y
    # nunca en "ver como". El portal lo manda a /bienvenida al entrar.
    onboarding_pendiente: bool = False
    # Dueño con el calendario activo que aún no decidió la oferta de avisos de cita
    # (spec 007). Solo owner/superadmin y nunca en "ver como".
    oferta_avisos_cita_pendiente: bool = False


# ============================================================
# AGENTE
# ============================================================
class LimitesAgenteOut(BaseModel):
    """Lo que el plan deja elegir al agente (services/limites_agente.py)."""

    plan: str | None
    # Modelos que puede elegir hoy; si el plan no limita, todo el catálogo.
    modelos_permitidos: list[str]
    modelo_por_defecto: str | None
    # Tope efectivo de history_window (HISTORIAL_MAX si el plan no limita).
    historial_maximo: int


class AgenteConfigOut(BaseModel):
    agent_name: str
    system_prompt: str
    model: str | None
    temperature: float
    history_window: int
    is_active: bool
    limites_plan: LimitesAgenteOut | None = None


class AgenteConfigIn(BaseModel):
    agent_name: str = Field(min_length=1, max_length=100)
    system_prompt: str = Field(min_length=10, max_length=20000)
    model: str | None = None
    temperature: float = Field(default=0.7, ge=0.0, le=1.0)
    history_window: int = Field(default=30, ge=HISTORIAL_MIN, le=HISTORIAL_MAX)
    is_active: bool = True


class TurnoPruebaIn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=4000)


class ProbarAgenteIn(BaseModel):
    """
    Modo "Probar agente": el borrador del formulario (aunque no esté guardado)
    más la conversación de prueba, que vive en el navegador. Los rangos se
    validan en el router con los mismos límites del plan que el PUT.
    """

    agent_name: str = Field(min_length=1, max_length=100)
    system_prompt: str = Field(min_length=1, max_length=20000)
    model: str | None = None
    temperature: float = Field(default=0.7, ge=0.0, le=1.0)
    history_window: int = Field(default=30, ge=HISTORIAL_MIN, le=HISTORIAL_MAX)
    mensajes: list[TurnoPruebaIn] = Field(min_length=1, max_length=40)


class HerramientaPruebaOut(BaseModel):
    tool_key: str
    parametros: dict[str, Any] = {}


class ProbarAgenteOut(BaseModel):
    texto: str
    modelo: str
    # El agente habría pasado la conversación a una persona (no se transfirió nada).
    transferida: bool
    herramientas: list[HerramientaPruebaOut]
    tokens_entrada: int
    tokens_salida: int
    restantes_hoy: int


# ============================================================
# CANALES
# ============================================================
class CanalOut(BaseModel):
    channel_type: str
    page_id: str | None
    ig_user_id: str | None
    phone_number_id: str | None
    is_active: bool
    updated_at: datetime | None


class ConectarMetaIn(BaseModel):
    """El code que devuelve el popup de Facebook Login for Business."""
    code: str
    redirect_uri: str | None = None


class PaginaDisponible(BaseModel):
    page_id: str
    nombre: str
    ig_user_id: str | None = None
    ig_username: str | None = None
    ya_conectada: bool = False


class ActivarCanalesIn(BaseModel):
    page_ids: list[str] = Field(min_length=1)


class ConectarWhatsAppIn(BaseModel):
    """
    Alta manual del número de WhatsApp Business de un tenant: lo único que hay
    por tenant es el id de la línea, no existe un secreto por tenant que cifrar.
    """
    phone_number_id: str = Field(min_length=1, max_length=100)


class ConectarWhatsAppMetaIn(BaseModel):
    """waba_id/phone_number_id que entrega el evento WA_EMBEDDED_SIGNUP del SDK de JS."""
    waba_id: str = Field(min_length=1, max_length=100)
    phone_number_id: str = Field(min_length=1, max_length=100)
    # Determina qué featureType mandó el frontend a FB.login: "coexistence" solo
    # funciona si el número ya estaba activo en la app de WhatsApp Business.
    connection_mode: Literal["standard", "coexistence"] = "standard"


ModoConexionWhatsApp = Literal["standard", "coexistence"]


class IniciarNeuroApiConnectIn(BaseModel):
    """
    POST /api/canales/whatsapp/neuroapi/iniciar — cómo se quiere el número:
    `standard` (solo API) o `coexistence` (app de WhatsApp Business + API).
    El cuerpo es opcional: sin él, `standard`.
    """

    connection_mode: ModoConexionWhatsApp = "standard"


class IniciarNeuroApiConnectOut(BaseModel):
    """POST /api/canales/whatsapp/neuroapi/iniciar — a dónde redirigir para el Embedded Signup."""
    connect_url: str


class EstadoNeuroApiConnectOut(BaseModel):
    """GET /api/canales/whatsapp/neuroapi/estado — resultado del alta por NeuroAPI."""

    session_id: str
    estado: str
    connection_mode: ModoConexionWhatsApp = "standard"
    # Resultado de la vinculación: vinculado | propio | ajeno | rechazado.
    resultado: str | None = None
    # Código RF-2 cuando no se vinculó (p. ej. numero_no_encontrado).
    codigo: str | None = None
    phone_number_id: str | None = None


class EstadoInstagramNeuroApiOut(BaseModel):
    """
    GET /api/canales/instagram/neuroapi/estado — la última sesión de Instagram
    del negocio. El portal lo consulta al volver de Meta: la vinculación la
    decide el webhook, no el `?status=success` del retorno.
    """

    session_id: str
    estado: str  # pendiente | completado | fallido
    # vinculado | propio | ajeno | rechazado (None mientras está pendiente).
    resultado: str | None = None
    # cuenta_instagram_ya_vinculada | cuenta_instagram_no_encontrada | demasiados_intentos…
    codigo: str | None = None
    username: str | None = None


# ============================================================
# VARIOS NÚMEROS DE WHATSAPP (spec 005a, T5)
# ============================================================
class NumeroWhatsAppOut(BaseModel):
    """Un número vinculado (activo o pausado) con su configuración de agente."""

    id: UUID
    phone_number_id: str
    telefono_visible: str | None = None
    bsp_provider: str = "neuroapi"
    # standard = solo API · coexistence = también en la app móvil de WhatsApp Business.
    connection_mode: ModoConexionWhatsApp = "standard"
    estado: str
    es_principal: bool = False
    es_linea_avisos: bool = False
    vinculado_en: datetime | None = None
    pausado_en: datetime | None = None
    motivo_pausa: str | None = None
    agent_name: str = ""
    system_prompt: str = ""
    model: str | None = None
    temperature: float = 0.7
    history_window: int = 30
    agente_activo: bool = True
    configuracion_incompleta: bool = False
    herramientas: list[str] = Field(default_factory=list)


class ListaNumerosOut(BaseModel):
    numeros: list[NumeroWhatsAppOut] = Field(default_factory=list)
    # Cupo del plan (None = sin tope) y plazas usadas (P17).
    tope: int | None = None
    plazas_usadas: int = 0
    plazas_libres: int | None = None
    # El plan vigente incluye el modo coexistencia (planes.coexistencia_activa).
    coexistencia_permitida: bool = True
    # Este negocio aloja la línea de avisos de la plataforma: puede elegir cuál de
    # sus números lo es (PUT /api/canales/whatsapp/avisos).
    puede_elegir_avisos: bool = False


class VincularNumeroIn(BaseModel):
    phone_number_id: str = Field(min_length=1, max_length=100)
    telefono_visible: str | None = Field(default=None, max_length=40)


class ElegirPrincipalIn(BaseModel):
    numero_id: UUID


class PausarNumeroOut(BaseModel):
    numero: NumeroWhatsAppOut
    # La pausa dejó al negocio sin números activos (la confirmación advierte
    # que no responderá por WhatsApp, D5; la línea de avisos no cuenta).
    sin_numero_activo: bool = False


class NumeroAgenteOut(BaseModel):
    """Configuración de agente de un número + límites del plan y herramientas."""

    id: UUID
    phone_number_id: str
    estado: str
    es_principal: bool = False
    es_linea_avisos: bool = False
    agent_name: str = ""
    system_prompt: str = ""
    model: str | None = None
    temperature: float = 0.7
    history_window: int = 30
    agente_activo: bool = True
    configuracion_incompleta: bool = False
    limites_plan: LimitesAgenteOut | None = None
    herramientas: list[str] = Field(default_factory=list)


class NumeroAgenteIn(BaseModel):
    """Edición parcial (RF-5). Solo los campos presentes se tocan.

    La temperatura se declara sin rango a propósito: fuera de [0, 1] el
    servicio responde 400 `temperatura_fuera_de_rango`, no el 422 de Pydantic.
    """

    agent_name: str | None = Field(default=None, max_length=100)
    system_prompt: str | None = Field(default=None, max_length=20000)
    model: str | None = None
    temperature: Any = None
    history_window: int | None = None
    agente_activo: bool | None = None


class HerramientaNumeroOut(BaseModel):
    tool_key: str
    tool_type: str | None = None
    display_name: str | None = None
    description: str | None = None
    familia: str | None = None
    activa: bool = False
    permitida_por_plan: bool = False


class HerramientasNumeroIn(BaseModel):
    """Activación por número (RF-6): todo o nada."""

    activar: list[str] = Field(default_factory=list)
    desactivar: list[str] = Field(default_factory=list)


class ConversacionOcultaOut(BaseModel):
    id: UUID
    channel_type: str
    status: str
    started_at: datetime | None = None
    last_message_at: datetime | None = None
    asignado_a: UUID | None = None
    agente_canal_id: UUID | None = None
    desvinculado_en: datetime | None = None
    telefono_visible: str | None = None
    phone_number_id: str | None = None
    usuario_nombre: str | None = None


# ============================================================
# HERRAMIENTAS
# ============================================================
class HerramientaInfoOut(BaseModel):
    correo_servicio: str


# ---- Archivos que el agente envía por WhatsApp (services/archivos_envio.py) ----
class ArchivoEnvioOut(BaseModel):
    id: UUID
    nombre: str
    descripcion: str
    mime: str
    tipo_wa: str
    bytes: int
    created_at: datetime


class ArchivosEnvioOut(BaseModel):
    disponible: bool  # hay bucket configurado
    incluida_en_plan: bool
    maximo: int
    archivos: list[ArchivoEnvioOut]


class EditarArchivoEnvioIn(BaseModel):
    descripcion: str


# ---- Auditoría de consumo de créditos (services/consumo_creditos.py) ----
class ConsumoItemOut(BaseModel):
    id: UUID
    herramienta: str
    creditos: Decimal
    bolsa: Literal["plan", "comprados"] | None
    # ISO con el offset de la zona horaria del tenant.
    creado_en: datetime
    # Número enmascarado; None = N/A (no vino de WhatsApp o ya no hay dato).
    whatsapp: str | None
    canal: str | None


class ConsumoPaginaOut(BaseModel):
    items: list[ConsumoItemOut]
    total: int
    limite: int
    offset: int
    zona_horaria: str


class ConsumoPorHerramientaOut(BaseModel):
    herramienta: str
    creditos: Decimal


class ConsumoPorDiaOut(BaseModel):
    dia: date
    creditos: Decimal


class ConsumoResumenOut(BaseModel):
    total_creditos: Decimal
    por_herramienta: list[ConsumoPorHerramientaOut]
    por_dia: list[ConsumoPorDiaOut]
    zona_horaria: str


class HerramientaOut(BaseModel):
    tool_key: str
    tool_type: str
    display_name: str
    description: str
    is_enabled: bool
    last_verified_at: datetime | None
    nombre_documento: str | None = None
    url_original: str | None = None
    # La crea y la mantiene el sistema (las del calendario, ver
    # services/herramientas_calendario.py): se puede pausar o editar su
    # texto, no borrar ni "verificar" como un documento de Google.
    gestionada: bool = False
    # Solo `db_externa`: nada secreto (la contraseña nunca sale de la API).
    motor: str | None = None
    host: str | None = None
    base: str | None = None
    estado: str | None = None  # "ok" | "requiere_atencion"
    n_objetos: int | None = None


class ConectarGoogleSheetIn(BaseModel):
    url: str = Field(min_length=10)
    display_name: str = Field(min_length=2, max_length=255)
    description: str = Field(
        min_length=5,
        max_length=1000,
        description="Cuándo debe el agente consultar esta hoja (lo lee la IA para decidir).",
    )
    rango: str = Field(default="A:Z", max_length=100)


class ConectarGoogleDocIn(BaseModel):
    url: str = Field(min_length=10)
    display_name: str = Field(min_length=2, max_length=255)
    description: str = Field(min_length=5, max_length=1000)


class DbConexionIn(BaseModel):
    """Datos para conectar una base externa. `password` solo viaja de ida."""

    motor: Literal["postgresql", "mysql"]
    host: str = Field(min_length=3, max_length=253)
    puerto: int | None = Field(default=None, ge=1, le=65535)
    base: str = Field(min_length=1, max_length=128)
    usuario: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=256, repr=False)
    ssl_modo: Literal["require", "verify"] = "require"


class DbProbarIn(BaseModel):
    """Prueba de conexión. Al editar, `tool_key` sin `password` usa la contraseña ya guardada."""

    motor: Literal["postgresql", "mysql"]
    host: str = Field(min_length=3, max_length=253)
    puerto: int | None = Field(default=None, ge=1, le=65535)
    base: str = Field(min_length=1, max_length=128)
    usuario: str = Field(min_length=1, max_length=128)
    password: str | None = Field(default=None, min_length=1, max_length=256, repr=False)
    ssl_modo: Literal["require", "verify"] = "require"
    tool_key: str | None = Field(default=None, max_length=100)


class DbObjetoElegidoIn(BaseModel):
    objeto: str = Field(min_length=1, max_length=200)
    descripcion: str = Field(default="", max_length=300)
    columnas: list[str] = Field(min_length=1, max_length=40)


class ConectarDbExternaIn(DbConexionIn):
    display_name: str = Field(min_length=2, max_length=255)
    description: str = Field(
        min_length=5,
        max_length=1000,
        description="Cuándo debe el agente consultar esta base (lo lee la IA para decidir).",
    )
    objetos: list[DbObjetoElegidoIn] = Field(min_length=1, max_length=20)
    # Constancia: el negocio es responsable de los datos que expone al agente.
    acepta_responsabilidad: bool = False
    # Solo hace falta si el usuario de la base puede escribir: se registra.
    acepta_riesgo_escritura: bool = False


class EditarDbExternaIn(BaseModel):
    """Reconfigura una conexión. Sin `password` se conserva la guardada."""

    motor: Literal["postgresql", "mysql"]
    host: str = Field(min_length=3, max_length=253)
    puerto: int | None = Field(default=None, ge=1, le=65535)
    base: str = Field(min_length=1, max_length=128)
    usuario: str = Field(min_length=1, max_length=128)
    password: str | None = Field(default=None, min_length=1, max_length=256, repr=False)
    ssl_modo: Literal["require", "verify"] = "require"
    objetos: list[DbObjetoElegidoIn] = Field(min_length=1, max_length=20)
    acepta_responsabilidad: bool = False
    acepta_riesgo_escritura: bool = False


class DbExternaInfoOut(BaseModel):
    disponible: bool  # hay clave de cifrado configurada
    incluida_en_plan: bool
    ip_salida: str | None
    conexiones_usadas: int
    conexiones_max: int
    motores: list[str]
    texto_version: str


class ActualizarHerramientaIn(BaseModel):
    display_name: str | None = Field(default=None, min_length=2, max_length=255)
    description: str | None = Field(default=None, min_length=5, max_length=1000)
    is_enabled: bool | None = None


# ============================================================
# CONVERSACIONES
# ============================================================
class AsignacionConversacionOut(BaseModel):
    """
    Quién tiene la conversación (services/asignacion_conversaciones.py).
    Todo None = sin asignar. `asignado_origen`: 'owner' | 'usuario' | 'agente'.
    `asignacion_nota`: por qué cayó donde cayó (p. ej. "No se pudo asignar
    automáticamente: …"), para que el dueño la reasigne.
    """
    asignado_a: UUID | None = None
    asignado_nombre: str | None = None
    asignado_rol: str | None = None
    asignado_en: datetime | None = None
    asignado_origen: str | None = None
    asignacion_nota: str | None = None


class ConversacionOut(AsignacionConversacionOut):
    id: UUID
    # El agente la delegó y nadie del equipo ha escrito desde entonces
    # (conversaciones.NECESITA_HUMANO_SQL). La gerencia no lo arma: False.
    necesita_humano: bool = False
    # El contacto (users.id): llave del lead en el embudo (/pipeline/{user_id}).
    # Opcional: la vista de gerencia arma estos modelos sin él.
    user_id: UUID | None = None
    channel_type: str
    status: str
    started_at: datetime
    last_message_at: datetime
    usuario_nombre: str | None
    usuario_handle: str | None
    # Solo Instagram: Messenger y WhatsApp no exponen un @usuario.
    usuario_username: str | None = None
    total_mensajes: int
    ultimo_mensaje: str | None
    # Ventana de 24h de Meta (WhatsApp/Messenger/Instagram): fuera de ella
    # solo se puede mandar plantillas (WhatsApp) o nada (Messenger/
    # Instagram). Se cuenta desde el último mensaje del CLIENTE, no de
    # cualquiera — uno del asistente no la reinicia. None si el cliente
    # nunca escribió. Negativo si ya se cerró.
    ultimo_mensaje_cliente_at: datetime | None = None
    minutos_restantes_ventana: int | None = None
    # De qué número/agente de WhatsApp es la conversación (spec 005a). None
    # para Instagram/Facebook/widget: un solo agente compartido, sin ambigüedad.
    agente_canal_id: UUID | None = None
    numero_telefono_visible: str | None = None
    numero_phone_number_id: str | None = None
    numero_agent_name: str | None = None
    numero_es_linea_avisos: bool = False
    # Si el negocio tiene más de un número vinculado: le dice al portal si
    # vale la pena mostrar de cuál es cada conversación.
    tiene_varios_numeros: bool = False


class AdjuntoOut(BaseModel):
    """Imagen o documento de un mensaje (sin el contenido binario)."""
    id: UUID
    mime: str
    nombre: str
    bytes: int


class MensajeOut(BaseModel):
    id: UUID
    role: str
    content: str
    created_at: datetime
    # Solo para role='human' (respuesta manual desde el portal): nombre o
    # correo de quien la mandó. None para 'user'/'assistant'.
    enviado_por: str | None = None
    adjuntos: list[AdjuntoOut] = Field(default_factory=list)
    # Nota de voz del cliente transcrita por el agente multimedia (sql/77). El
    # audio no se guarda: esto es todo lo que queda de él.
    transcripcion: str | None = None


class ConversacionOcultaDetalleOut(ConversacionOcultaOut):
    """Detalle de una oculta: la cabecera y sus mensajes (solo lectura)."""

    mensajes: list[MensajeOut] = Field(default_factory=list)


class EnviarMensajeIn(BaseModel):
    """Body de POST .../conversaciones/{id}/mensajes (respuesta manual)."""
    texto: str = Field(min_length=1, max_length=4000)


class ConversacionEstadoOut(BaseModel):
    """Respuesta de POST .../conversaciones/{id}/tomar y .../volver-a-ia."""
    id: UUID
    status: str
    asignado_a: UUID | None = None


class LimpiarContextoOut(BaseModel):
    """Respuesta (201) de POST .../conversaciones/{id}/limpiar-contexto."""
    conversacion_id: UUID
    contexto_limpiado_en: datetime


class AsignarConversacionIn(BaseModel):
    """Body de PUT .../conversaciones/{id}/asignacion."""
    asignado_a: UUID
    nota: str | None = Field(default=None, max_length=500)


class AsignableOut(BaseModel):
    """Una cuenta a la que se le puede asignar una conversación."""
    id: UUID
    nombre: str
    email: str
    role: str


class ConversacionDetalleOut(AsignacionConversacionOut):
    id: UUID
    # El agente la delegó y nadie del equipo ha escrito desde entonces
    # (conversaciones.NECESITA_HUMANO_SQL). La gerencia no lo arma: False.
    necesita_humano: bool = False
    # El contacto (users.id): llave del lead en el embudo (/pipeline/{user_id}).
    # Opcional: la vista de gerencia arma estos modelos sin él.
    user_id: UUID | None = None
    channel_type: str
    status: str
    started_at: datetime
    usuario_nombre: str | None
    usuario_handle: str | None
    usuario_username: str | None = None
    ultimo_mensaje_cliente_at: datetime | None = None
    minutos_restantes_ventana: int | None = None
    # Instagram vinculado por NeuroAPI: una persona del equipo puede contestar
    # hasta 7 días después del último mensaje del cliente (etiqueta HUMAN_AGENT).
    # None en el resto de canales.
    minutos_restantes_ventana_humana: int | None = None
    agente_canal_id: UUID | None = None
    numero_telefono_visible: str | None = None
    numero_phone_number_id: str | None = None
    numero_agent_name: str | None = None
    numero_es_linea_avisos: bool = False
    tiene_varios_numeros: bool = False
    contexto_limpiado_en: datetime | None = None
    puede_limpiar_contexto: bool = False
    mensajes: list[MensajeOut]


class ContactoOut(BaseModel):
    """Resultado de consultarle a Meta el perfil de un contacto."""
    usuario_nombre: str | None
    usuario_username: str | None
    actualizado: bool


class MetricasOut(BaseModel):
    conversaciones_activas: int
    mensajes_hoy: int
    mensajes_7d: int
    conversaciones_7d: int
    por_canal: dict[str, int]


# ============================================================
# SERVICIOS DEL TENANT
# ============================================================
class ServiciosOut(BaseModel):
    tenant_id: UUID
    agente_ia_activo: bool
    gestion_vendedores_activo: bool
    calendario_activo: bool
    zona_horaria: str


class ServiciosIn(BaseModel):
    """Parcial: lo que no venga se deja como está."""
    agente_ia_activo: bool | None = None
    gestion_vendedores_activo: bool | None = None
    calendario_activo: bool | None = None
    zona_horaria: str | None = None


# ============================================================
# VENDEDORES
# ============================================================
class VendedorCrearIn(BaseModel):
    nombre: str = Field(min_length=2, max_length=255)
    telefono: str | None = Field(default=None, max_length=50)
    # Opcional: enlaza al vendedor con una cuenta del portal para que pueda
    # entrar a ver su cartera. Sin esto solo existe como destinatario de leads.
    portal_user_id: UUID | None = None
    # Solo lo usa un superadmin dando de alta en nombre de otro negocio. Un
    # dueño normal lo deja vacío y se toma el tenant de su token.
    tenant_id: UUID | None = None


class VendedorActualizarIn(BaseModel):
    nombre: str | None = Field(default=None, min_length=2, max_length=255)
    telefono: str | None = Field(default=None, max_length=50)
    activo: bool | None = None


class VendedorOut(BaseModel):
    id: UUID
    tenant_id: UUID
    portal_user_id: UUID | None
    nombre: str
    telefono: str | None
    activo: bool
    creado_en: datetime
    # Leads en estados no cerrados. Es la carga que mira la asignación.
    clientes_activos: int = 0


class CupoOut(BaseModel):
    """
    Fichas activas contra el tope del plan: planes.max_vendedores o
    planes.max_proveedores (services/acceso_plan.cupo).
    """
    plan: str | None
    # None = sin tope.
    maximo: int | None
    activos: int



class ReasignacionOut(BaseModel):
    """Resultado de POST /vendedores/{id}/reasignar-pendientes."""
    vendedor_id: UUID
    estrategia: str
    reasignados: int
    # Leads que no se pudieron mover porque no quedaba ningún otro vendedor
    # activo. Siguen con el vendedor original, no se quedan huérfanos.
    sin_destino: int
    destinos: dict[UUID, int] = Field(default_factory=dict)


# ============================================================
# PIPELINE
# ============================================================
class AsignarClienteIn(BaseModel):
    # None = que decida la estrategia del tenant.
    vendedor_id: UUID | None = None
    nota: str | None = Field(default=None, max_length=1000)


class CambiarEstadoIn(BaseModel):
    estado: str = Field(min_length=1, max_length=50)
    nota: str | None = Field(default=None, max_length=1000)
    monto_estimado: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    # Solo tiene sentido al pasar a 'perdido'. Al reabrir el lead se limpia.
    motivo_perdida: str | None = Field(default=None, max_length=1000)


class CrearClienteIn(BaseModel):
    tenant_id: UUID
    nombre: str = Field(min_length=1, max_length=255)
    handle: str | None = Field(default=None, max_length=255)
    canal: str = Field(default="otro", max_length=50)
    monto_estimado: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    nota: str | None = Field(default=None, max_length=1000)


class PipelineOut(BaseModel):
    id: UUID
    user_id: UUID
    cliente_nombre: str | None
    cliente_handle: str | None
    vendedor_id: UUID | None
    vendedor_nombre: str | None
    estado: str
    monto_estimado: Decimal | None
    motivo_perdida: str | None
    actualizado_en: datetime
    # A dónde puede moverse desde acá. El frontend arma el selector con esto
    # en vez de repetir la máquina de estados.
    transiciones_posibles: list[str] = Field(default_factory=list)
    # Próximo seguimiento agendado (sql/39_agenda.sql). Campos nuevos y
    # opcionales: la app de vendedores que ya consume este schema los ignora.
    proximo_seguimiento: datetime | None = None
    seguimiento_nota: str | None = None


class HistorialOut(BaseModel):
    estado_anterior: str | None
    estado_nuevo: str
    vendedor_id: UUID | None
    vendedor_nombre: str | None
    nota: str | None
    creado_en: datetime


class HistorialVendedorOut(BaseModel):
    """Un movimiento de la bitácora del vendedor, con el cliente al que le pasó.

    A diferencia de `HistorialOut` (línea de tiempo de UN cliente), esto
    junta la bitácora de TODOS los clientes que ha tenido un vendedor, así
    que necesita decir de quién es cada fila.
    """

    user_id: UUID
    cliente_nombre: str | None
    cliente_handle: str | None
    estado_anterior: str | None
    estado_nuevo: str
    nota: str | None
    creado_en: datetime


# ============================================================
# CONFIG DE ASIGNACIÓN
# ============================================================
class ConfigAsignacionOut(BaseModel):
    tenant_id: UUID
    estrategia_asignacion: Literal["carga", "round_robin", "manual"]
    ultimo_vendedor_asignado_id: UUID | None


class ConfigAsignacionIn(BaseModel):
    estrategia_asignacion: Literal["carga", "round_robin", "manual"]


# ============================================================
# CONFIGURACIÓN DE ETAPAS DEL EMBUDO
# ============================================================
# Panel del dueño: NO es el motor que valida el embudo real (eso sigue
# siendo services/pipeline_estados.py). Ver comentario en
# sql/08_pipeline_config.sql.
class PipelineEtapaCrearIn(BaseModel):
    tenant_id: UUID
    nombre: str = Field(min_length=1, max_length=50)
    color: str = Field(default="#3987E5", pattern=r"^#[0-9A-Fa-f]{6}$")
    descripcion: str | None = Field(default=None, max_length=500)
    orden: int = 0


class PipelineEtapaActualizarIn(BaseModel):
    nombre: str | None = Field(default=None, min_length=1, max_length=50)
    color: str | None = Field(default=None, pattern=r"^#[0-9A-Fa-f]{6}$")
    descripcion: str | None = Field(default=None, max_length=500)
    orden: int | None = None


class PipelineEtapaOut(BaseModel):
    id: UUID
    tenant_id: UUID
    nombre: str
    color: str
    descripcion: str | None
    orden: int
    creado_en: datetime
    # Leads del embudo real (client_pipeline) cuyo `estado` coincide con
    # este nombre y no está cerrado. Es de solo lectura: avisa antes de
    # borrar una etapa que corresponde a una etapa real en uso, aunque
    # esta tabla no sea la que controla esa etapa real.
    leads_activos: int = 0


class PipelineTransicionIn(BaseModel):
    tenant_id: UUID
    etapa_origen_id: UUID
    etapa_destino_id: UUID
    permitida: bool = True


class PipelineTransicionOut(BaseModel):
    id: UUID
    tenant_id: UUID
    etapa_origen_id: UUID
    etapa_origen_nombre: str
    etapa_destino_id: UUID
    etapa_destino_nombre: str
    permitida: bool


class PipelineConfigOut(BaseModel):
    etapas: list[PipelineEtapaOut]
    transiciones: list[PipelineTransicionOut]


# ============================================================
# MÉTRICAS DEL EMBUDO
# ============================================================
class MetricaEtapaOut(BaseModel):
    estado: str
    total: int
    # Sobre el total de leads del tenant.
    porcentaje: float
    # Cuánto tarda en promedio un lead en salir de esta etapa. None si
    # todavía no hay ninguno que la haya atravesado entera.
    horas_promedio: float | None


class RankingVendedorOut(BaseModel):
    vendedor_id: UUID
    nombre: str
    activo: bool
    abiertos: int
    ganados: int
    perdidos: int
    monto_ganado: Decimal
    # ganados / (ganados + perdidos). None si no cerró nada todavía —
    # distinto de 0.0, que sería "cerró y perdió todo".
    tasa_cierre: float | None


class MetricasPipelineOut(BaseModel):
    total_clientes: int
    etapas: list[MetricaEtapaOut]
    tasa_conversion_global: float | None
    ranking: list[RankingVendedorOut]


class TendenciaMesOut(BaseModel):
    # "YYYY-MM". String y no `date`: es una etiqueta de periodo, no un
    # instante — el día 1 no significa nada por sí solo.
    periodo: str
    # Leads dados de alta en el mes (primer renglón de su bitácora).
    nuevos: int
    ganados: int
    perdidos: int
    monto_ganado: Decimal


class TendenciaPipelineOut(BaseModel):
    meses: list[TendenciaMesOut]


class ConversionEtapaOut(BaseModel):
    estado: str
    # Leads del rango que pasaron por esta etapa alguna vez (no los que
    # están ahí ahora mismo — eso ya lo cubre MetricaEtapaOut).
    alcanzados: int
    # Sobre el total de leads del rango. 'nuevo' es siempre 100.
    porcentaje: float


class ConversionPipelineOut(BaseModel):
    desde: datetime | None
    hasta: datetime | None
    total_leads: int
    etapas: list[ConversionEtapaOut]


# ---------- Tablero del embudo (routers/embudo.py) ----------
class EmbudoLeadOut(PipelineOut):
    """Un lead con lo que se llenó en el CRM más lo que se sabe por su chat."""

    cliente_username: str | None = None
    cliente_desde: datetime | None = None
    # Alta en el embudo y desde cuándo está en la etapa actual (bitácora).
    alta_en: datetime | None = None
    etapa_desde: datetime | None = None
    # Conversación más reciente del contacto. Todo None si se dio de alta a
    # mano y nunca escribió.
    conversation_id: UUID | None = None
    canal: str | None = None
    chat_estado: str | None = None
    chat_asignado_a: UUID | None = None
    chat_asignado_nombre: str | None = None
    ultimo_mensaje_en: datetime | None = None
    ultimo_mensaje: str | None = None
    # 'user' = el cliente escribió al último y nadie le ha contestado.
    ultimo_mensaje_rol: str | None = None
    total_mensajes: int = 0
    mensajes_cliente: int = 0


class EmbudoEtapaResumenOut(BaseModel):
    estado: str
    total: int
    monto: Decimal
    sin_vendedor: int
    seguimientos_vencidos: int


class EmbudoCanalOut(BaseModel):
    # 'sin_chat' = leads dados de alta a mano, sin conversación.
    canal: str
    total: int
    ganados: int
    monto_ganado: Decimal


class EmbudoMotivoOut(BaseModel):
    motivo: str
    total: int


class EmbudoOut(BaseModel):
    leads: list[EmbudoLeadOut]
    # Totales reales por etapa: `leads` viene recortado (ver el router).
    etapas: list[EmbudoEtapaResumenOut]
    por_canal: list[EmbudoCanalOut]
    motivos_perdida: list[EmbudoMotivoOut]


# ============================================================
# CRM DE CAMPO — CLIENTES
# ============================================================
# Marcas de tiempo en español (creado_en / actualizado_en / completado_en),
# igual que las tablas. No hay `created_at` en ningún lado de este módulo.

EstadoCliente = Literal["prospecto", "activo", "inactivo", "perdido"]
PrioridadCliente = Literal["alta", "media", "baja"]

# Rangos geográficos. Se acotan acá para que una coordenada imposible sea
# un 422 de validación y no llegue nunca al cálculo de distancia.
_LAT = Field(ge=-90, le=90)
_LON = Field(ge=-180, le=180)


class ClienteCrearIn(BaseModel):
    nombre_negocio: str = Field(min_length=2, max_length=255)
    latitud: float = _LAT
    longitud: float = _LON
    # Sin vendedor, el cliente queda en la cartera del negocio hasta que
    # gerencia decida a quién le toca.
    vendedor_id: UUID | None = None
    contacto_nombre: str | None = Field(default=None, max_length=255)
    telefono: str | None = Field(default=None, max_length=50)
    direccion: str | None = Field(default=None, max_length=500)
    radio_tolerancia_metros: int = Field(default=120, gt=0, le=5000)
    estado: EstadoCliente = "prospecto"
    prioridad: PrioridadCliente = "media"
    notas: str | None = Field(default=None, max_length=5000)


class ClienteActualizarIn(BaseModel):
    """PUT con semántica parcial: lo que no venga se deja como está."""

    nombre_negocio: str | None = Field(default=None, min_length=2, max_length=255)
    latitud: float | None = Field(default=None, ge=-90, le=90)
    longitud: float | None = Field(default=None, ge=-180, le=180)
    vendedor_id: UUID | None = None
    contacto_nombre: str | None = Field(default=None, max_length=255)
    telefono: str | None = Field(default=None, max_length=50)
    direccion: str | None = Field(default=None, max_length=500)
    radio_tolerancia_metros: int | None = Field(default=None, gt=0, le=5000)
    estado: EstadoCliente | None = None
    prioridad: PrioridadCliente | None = None
    notas: str | None = Field(default=None, max_length=5000)


class ClienteOut(BaseModel):
    id: UUID
    tenant_id: UUID
    vendedor_id: UUID | None
    vendedor_nombre: str | None = None
    nombre_negocio: str
    contacto_nombre: str | None
    telefono: str | None
    direccion: str | None
    latitud: float
    longitud: float
    radio_tolerancia_metros: int
    estado: str
    prioridad: str
    notas: str | None
    # Enlace opcional con el embudo de chat: el `id` de un `users` que ya
    # escribió por WhatsApp/IG/FB. None es lo normal — la mayoría de los
    # clientes de campo nunca escribieron. Ver sql/38_clientes_lead.sql.
    user_id: UUID | None
    # Solo para mostrar algo reconocible del lead vinculado (nombre o
    # whatsapp/ig/fb id); siempre None si user_id es None.
    lead_nombre: str | None = None
    lead_handle: str | None = None
    creado_en: datetime
    actualizado_en: datetime


class ContactoLeadOut(BaseModel):
    """Un candidato para vincular, al buscar en `users` desde la cartera de clientes."""
    user_id: UUID
    nombre: str | None
    handle: str | None
    # Si ya tiene fila en client_pipeline: gerencia lo ve en el embudo apenas
    # se vincule. Si no, puede que nunca haya llegado a asignarse (p. ej. el
    # módulo de vendedores estaba apagado cuando escribió la primera vez).
    tiene_pipeline: bool


class ClienteVincularLeadIn(BaseModel):
    user_id: UUID


# ============================================================
# CRM DE CAMPO — VISITAS
# ============================================================
class CheckinIn(BaseModel):
    """
    Un check-in. El vendedor y el tenant NO vienen acá: salen del JWT.
    """

    cliente_id: UUID
    latitud: float = _LAT
    longitud: float = _LON
    # Precisión que reportó el GPS. Se guarda como dato, no decide nada.
    accuracy_metros: float | None = Field(default=None, ge=0, le=100_000)
    foto_url: str | None = Field(default=None, max_length=1000)
    comentario: str | None = Field(default=None, max_length=2000)
    timestamp_dispositivo: datetime | None = None
    # Lo genera la app. Opcional en línea; obligatorio al sincronizar
    # (ver CheckinSyncIn), que es donde hace de llave de idempotencia.
    cliente_uuid_offline: UUID | None = None


class CheckinSyncIn(CheckinIn):
    """Un check-in dentro de un lote de sincronización."""

    # Sin esto no hay forma de saber si el elemento ya se procesó, y
    # reintentar el lote duplicaría visitas.
    cliente_uuid_offline: UUID


class SyncIn(BaseModel):
    # Tope por lote: un POST gigantesco de una app que estuvo semanas sin
    # señal se corta acá en vez de morir por timeout a media transacción.
    visitas: list[CheckinSyncIn] = Field(min_length=1, max_length=200)


class VisitaOut(BaseModel):
    id: UUID
    tenant_id: UUID
    vendedor_id: UUID
    vendedor_nombre: str | None = None
    cliente_id: UUID
    cliente_nombre_negocio: str | None = None
    latitud: float
    longitud: float
    accuracy_metros: float | None
    distancia_calculada_metros: float
    dentro_de_geocerca: bool
    foto_url: str | None
    comentario: str | None
    timestamp_dispositivo: datetime | None
    timestamp_servidor: datetime
    cliente_uuid_offline: UUID | None
    creado_en: datetime


class CheckinOut(BaseModel):
    """
    Respuesta del check-in: la visita más el veredicto de la geocerca.

    Un check-in fuera de la geocerca se guarda igual y responde 201: no es
    un error del cliente, es un hecho que gerencia necesita ver. Lo que
    cambia es `dentro_de_geocerca`.
    """

    visita: VisitaOut
    dentro_de_geocerca: bool
    distancia_metros: float
    radio_metros: int
    # Cuánto se pasó del radio. 0 si quedó dentro.
    exceso_metros: float
    mensaje: str
    # True si esta visita ya existía y se devolvió la guardada (solo puede
    # pasar cuando se reenvía un cliente_uuid_offline ya procesado).
    duplicada: bool = False


class SyncResultado(BaseModel):
    cliente_uuid_offline: UUID
    # null cuando el elemento se rechazó (`error` explica por qué).
    visita_id: UUID | None = None
    aceptada: bool
    # True si ya se había procesado antes: no se creó nada nuevo.
    duplicada: bool = False
    dentro_de_geocerca: bool | None = None
    distancia_metros: float | None = None
    error: str | None = None


class SyncOut(BaseModel):
    """
    Resumen del lote. Nunca es 4xx aunque haya elementos rechazados: el
    resultado va por elemento para que la app sepa cuáles borrar de su
    cola local y cuáles conservar.
    """

    recibidas: int
    creadas: int
    duplicadas: int
    rechazadas: int
    resultados: list[SyncResultado]


# ============================================================
# CRM DE CAMPO — TAREAS DE SEGUIMIENTO
# ============================================================
EstadoTarea = Literal["pendiente", "completada", "vencida"]


class TareaCrearIn(BaseModel):
    cliente_id: UUID
    titulo: str = Field(min_length=2, max_length=255)
    fecha_programada: datetime
    descripcion: str | None = Field(default=None, max_length=5000)
    # Solo gerencia puede mandarlo para asignar la tarea a otro. Un
    # vendedor lo deja vacío y la tarea es suya.
    vendedor_id: UUID | None = None


class TareaActualizarIn(BaseModel):
    titulo: str | None = Field(default=None, min_length=2, max_length=255)
    descripcion: str | None = Field(default=None, max_length=5000)
    fecha_programada: datetime | None = None
    # 'completada' no se pone por acá: usa POST /tareas/{id}/completar, que
    # es lo que sella completado_en de forma coherente.
    estado: Literal["pendiente", "vencida"] | None = None
    vendedor_id: UUID | None = None


class TareaOut(BaseModel):
    id: UUID
    tenant_id: UUID
    vendedor_id: UUID
    vendedor_nombre: str | None = None
    cliente_id: UUID
    cliente_nombre_negocio: str | None = None
    titulo: str
    descripcion: str | None
    fecha_programada: datetime
    estado: str
    completado_en: datetime | None
    creado_en: datetime


# ============================================================
# AGENDA (tareas de campo + seguimientos del embudo)
# ============================================================
TipoPendiente = Literal["tarea", "seguimiento"]


class SeguimientoIn(BaseModel):
    """
    PUT /agenda/seguimientos/{user_id}. `fecha` None = marcarlo hecho (o
    quitarlo): el lead se queda sin nada agendado.
    """

    fecha: datetime | None
    nota: str | None = Field(default=None, max_length=500)


class AgendaItemOut(BaseModel):
    """
    Un pendiente en el calendario, venga de donde venga.

    `id` es el de su tabla (tareas_seguimiento.id o client_pipeline.id) y
    `cliente_id` el que usa su propio módulo para abrir la ficha:
    clientes.id para una tarea, users.id para un seguimiento. Son UUIDs de
    espacios distintos: `tipo` dice cuál es cuál.
    """

    tipo: TipoPendiente
    id: UUID
    titulo: str
    descripcion: str | None
    fecha: datetime
    # Para un seguimiento se calcula al leer (fecha pasada = vencida): no
    # tiene columna de estado, "hecho" es quitarle la fecha.
    estado: Literal["pendiente", "completada", "vencida"]
    vendedor_id: UUID | None
    vendedor_nombre: str | None
    cliente_id: UUID
    cliente_nombre: str | None
    # Solo seguimientos: la etapa del lead en el embudo.
    etapa: str | None = None


class AgendaOut(BaseModel):
    # Qué módulos entraron en la respuesta. Uno apagado o fuera del plan no
    # es un error de la agenda: simplemente no aporta pendientes.
    tareas_disponibles: bool
    seguimientos_disponibles: bool
    items: list[AgendaItemOut]


class ReprogramacionOut(BaseModel):
    id: UUID
    fecha_anterior: datetime | None
    fecha_nueva: datetime | None
    actor_etiqueta: str
    vendedor_nombre: str | None
    creado_en: datetime


# ============================================================
# CRM DE CAMPO — REPORTES
# ============================================================
class ActividadVendedorOut(BaseModel):
    vendedor_id: UUID
    nombre: str
    activo: bool
    visitas: int
    # Las que cayeron dentro del radio del cliente.
    visitas_validadas: int
    visitas_fuera_geocerca: int
    # Clientes distintos visitados, no visitas totales.
    clientes_visitados: int
    tareas_completadas: int
    tareas_pendientes: int
    # visitas_validadas / visitas, 0-100. None si no hubo visitas —
    # distinto de 0.0, que sería "fue a todas y ninguna contó".
    porcentaje_validadas: float | None


class ReporteActividadOut(BaseModel):
    desde: datetime
    hasta: datetime
    total_visitas: int
    total_tareas_completadas: int
    vendedores: list[ActividadVendedorOut]

# ============================================================
# EVENTOS (los llama n8n, no el frontend)
# ============================================================
class MensajeEntranteIn(BaseModel):
    tenant_id: UUID
    user_id: UUID
    # El mensaje crudo tal como lo tenga n8n. No se valida su forma: este
    # endpoint no lo interpreta, solo lo pasa al aviso del vendedor.
    mensaje: dict = Field(default_factory=dict)


class AdjuntoEntranteIn(BaseModel):
    """
    Archivo que mandó el cliente por WhatsApp. n8n ya guardó el mensaje en
    `messages` (con un texto como "[Imagen]") y descargó el media del
    proveedor; acá solo lo asocia a ese mensaje.
    """
    tenant_id: UUID
    mensaje_id: UUID
    # Con la extensión que corresponda al tipo (el document.filename de
    # WhatsApp). Si falta, se toma del final de `url`.
    nombre: str | None = Field(default=None, max_length=255)
    # Una de dos. `url`: el link HTTPS que NeuroAPI deja en el webhook (el
    # backend lo descarga). `contenido_base64`: el archivo ya descargado; el
    # tope es generoso (16 MB * 4/3), el real lo aplica validar_adjunto.
    url: str | None = Field(default=None, max_length=2048)
    contenido_base64: str | None = Field(default=None, min_length=1, max_length=23_000_000)

    @model_validator(mode="after")
    def _una_fuente(self):
        if (self.url is None) == (self.contenido_base64 is None):
            raise ValueError("Manda url o contenido_base64, una sola")
        return self


class MensajeEntranteOut(BaseModel):
    # Los dos flags que n8n necesita para decidir en su propio workflow si
    # sigue hacia el nodo del agente. La decisión vive allá, no acá.
    gestion_vendedores_activo: bool
    agente_ia_activo: bool
    # Informativos, para depurar desde n8n.
    pipeline_id: UUID | None = None
    vendedor_id: UUID | None = None
    asignado_ahora: bool = False

from enum import Enum
from uuid import UUID
from datetime import datetime
from typing import Optional, Dict, Any

class TipoAlerta(str, Enum):
    nuevo_lead = "nuevo_lead"
    cambio_etapa = "cambio_etapa"
    sin_actividad = "sin_actividad"
    cuota_excedida = "cuota_excedida"
    limite_llamadas_ia = "limite_llamadas_ia"
    cierre = "cierre"
    reserva_creada = "reserva_creada"
    reserva_cancelada = "reserva_cancelada"
    conversacion_transferida = "conversacion_transferida"
    perfil_incompleto = "perfil_incompleto"
    agenda_reprogramada = "agenda_reprogramada"
    solicitud_escritura = "solicitud_escritura"
    conversacion_asignada = "conversacion_asignada"
    asignacion_fallida = "asignacion_fallida"
    mensaje_conversacion_asignada = "mensaje_conversacion_asignada"
    conversacion_tomada = "conversacion_tomada"
    conversacion_liberada = "conversacion_liberada"
    conversacion_devuelta_ia = "conversacion_devuelta_ia"
    lead_asignado = "lead_asignado"
    aviso_cita_no_enviado = "aviso_cita_no_enviado"
    # Spec 005a (RF-20): avisos de varios números de WhatsApp (sql/60).
    numeros_pausados = "numeros_pausados"
    numeros_recortados = "numeros_recortados"
    numero_configuracion_incompleta = "numero_configuracion_incompleta"
    # Spec 007: avisos de cita con plantillas del negocio (sql/65).
    avisos_cita_oferta_rechazada = "avisos_cita_oferta_rechazada"
    avisos_cita_plantilla_inutilizable = "avisos_cita_plantilla_inutilizable"
    # Avisos de bases externas (sql/75, nunca estuvo en el enum) y spec 002: canal TikTok (sql/85).
    db_externa_error = "db_externa_error"
    tiktok_cuenta_atencion = "tiktok_cuenta_atencion"
    # Formularios del negocio (sql/87): cupo mensual de envíos al 80 % y 100 %.
    formularios_cupo = "formularios_cupo"

class AlertaOut(BaseModel):
    id: UUID
    tenant_id: UUID
    tipo: TipoAlerta
    titulo: str
    mensaje: str
    datos: Optional[Dict[str, Any]] = None
    leido: bool
    creado_en: datetime
    # None = alerta del negocio (la ven todos); con valor = personal, solo
    # para ese usuario (p. ej. el recordatorio de perfil incompleto).
    portal_user_id: Optional[UUID] = None

    class Config:
        from_attributes = True


class ConteoAlertasOut(BaseModel):
    """GET /alertas/mias/no-leidas: el número de la campana de la app."""
    no_leidas: int


class MarcarTodasLeidasOut(BaseModel):
    """PATCH /alertas/mias/marcar-todas-leidas."""
    marcadas: int


class DispositivoPushIn(BaseModel):
    """
    Registro de un dispositivo de la app móvil para recibir push.
    `token` es el Expo push token (`ExponentPushToken[...]`) que devuelve
    `getExpoPushTokenAsync` en el teléfono.
    """
    token: str = Field(..., min_length=10, max_length=255)
    plataforma: Literal["ios", "android"]

    @field_validator("token")
    @classmethod
    def _formato_expo(cls, valor: str) -> str:
        valor = valor.strip()
        if not valor.startswith(("ExponentPushToken[", "ExpoPushToken[")) or not valor.endswith("]"):
            raise ValueError("No es un Expo push token")
        return valor

# ============================================================
# PAGOS (Stripe; Mercado Pago inhabilitado, ver PAYMENT_PROVIDER)
# ============================================================
# `monto`, `precio` y `creditos` viajan como Decimal: FastAPI los serializa
# a string en el JSON, igual que monto_ganado del embudo. El front los
# formatea con formatoMonto(), que ya espera string.

TipoPago = Literal["subscription", "credit_purchase"]
EstadoPago = Literal["pendiente", "aprobado", "rechazado", "cancelado", "reembolsado"]
EstadoSuscripcion = Literal["activa", "pausada", "cancelada"]
# De dónde salió la suscripción (26_plan_prueba.sql): un pago aprobado o una
# prueba otorgada por gerencia de plataforma.
OrigenSuscripcion = Literal["pago", "prueba"]
# Texto y no Literal: los planes se dan de alta desde /gerencia/planes, y
# tenant_subscriptions.plan es FK a planes(nombre) (25_planes_herramientas.sql).
# Si el plan existe y está activo lo decide la base (pagos.cotizar), no el
# esquema.
NombrePlan = Annotated[str, Field(min_length=2, max_length=50)]
ProveedorPago = Literal["stripe", "mercadopago"]


class CrearPagoIn(BaseModel):
    tipo: TipoPago
    # Cuál de los dos aplica depende de `tipo`; lo cruza el validador de
    # abajo. No se acepta el monto desde el cliente a propósito: el precio
    # sale siempre de las tablas `planes`/`paquetes_creditos`, porque si no
    # cualquiera podría contratar enterprise por un peso.
    plan: NombrePlan | None = None
    creditos: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=2)

    @model_validator(mode="after")
    def _coherente_con_el_tipo(self) -> "CrearPagoIn":
        if self.tipo == "subscription":
            if self.plan is None:
                raise ValueError("Para una suscripción hace falta 'plan'")
            if self.creditos is not None:
                raise ValueError("'creditos' no aplica a una suscripción")
        else:
            if self.creditos is None:
                raise ValueError("Para comprar créditos hace falta 'creditos'")
            if self.plan is not None:
                raise ValueError("'plan' no aplica a una compra de créditos")
        return self


class CrearPagoOut(BaseModel):
    """
    Lo que necesita el portal para mandar al comprador a pagar.

    Los campos son neutros a propósito: con Stripe `referencia` es la
    Checkout Session (cs_...) y con Mercado Pago la preferencia. El front
    no tiene por qué saber cuál de las dos pasarelas está activa — solo
    redirige a `checkout_url`.
    """

    transaccion_id: UUID
    proveedor: ProveedorPago
    referencia: str
    checkout_url: str
    monto: Decimal
    concepto: str


class PlanOut(BaseModel):
    nombre: str
    descripcion: str | None
    precio_monthly: Decimal
    precio_annual: Decimal | None
    # None = sin tope (enterprise).
    max_vendedores: int | None
    max_proveedores: int | None = None
    max_leads_mensuales: int | None
    creditos_incluidos_mensual: Decimal
    agente_ia_activo: bool
    gestion_vendedores_activo: bool
    herramientas_activo: bool
    crm_campo_activo: bool
    calendario_activo: bool
    # False = plan apagado por gerencia que este negocio todavía tiene
    # contratado: se muestra como "actual", pero ya no se ofrece.
    disponible: bool = True


class PlanPublicoOut(BaseModel):
    """
    Lo que la landing anónima puede ver de un plan. A propósito NO incluye
    stripe_price_id, modelos, historial, cupo de números ni coexistencia.
    """

    nombre: str
    descripcion: str | None
    precio_monthly: Decimal
    max_vendedores: int | None
    max_proveedores: int | None
    max_leads_mensuales: int | None
    creditos_incluidos_mensual: Decimal
    agente_ia_activo: bool
    gestion_vendedores_activo: bool
    herramientas_activo: bool
    crm_campo_activo: bool
    calendario_activo: bool
    destacado: bool


class PlanesPublicosOut(BaseModel):
    planes: list[PlanPublicoOut]


class PaqueteCreditosOut(BaseModel):
    creditos: Decimal
    precio: Decimal


class CatalogoPagosOut(BaseModel):
    """Lo que el portal necesita para pintar la pantalla de suscripción."""

    planes: list[PlanOut]
    paquetes: list[PaqueteCreditosOut]


class TransaccionOut(BaseModel):
    id: UUID
    tipo: str
    concepto: str | None
    monto: Decimal
    estado_pago: EstadoPago
    metodo_pago: str | None
    ultimos_4_digitos: str | None
    creado_en: datetime


class CheckoutEstadoOut(BaseModel):
    """Cómo quedó un checkout concreto; lo consulta la pantalla de retorno."""

    id: UUID
    tipo: str
    monto: Decimal
    estado: EstadoPago
    fecha: datetime


class UsoIAOut(BaseModel):
    """Uso de llamadas de IA del ciclo (spec 001). Sin costes ni datos de otros tenants."""

    usadas: int = 0
    limite: int | None = None
    porcentaje: int | None = None
    agotado: bool = False
    ciclo_inicio: datetime | None = None
    ciclo_fin: datetime | None = None
    plan_siguiente: str | None = None


class SuscripcionOut(BaseModel):
    """
    Estado de cobros del tenant. Todo nullable salvo los créditos: un
    tenant que nunca pagó no tiene fila en tenant_subscriptions, y eso no
    es un error — es el estado inicial.
    """

    plan: NombrePlan | None
    estado_suscripcion: EstadoSuscripcion | None
    fecha_renovacion: datetime | None
    # 'prueba' = prueba gratuita (sin tarjeta); 'pago' = plan contratado.
    origen: OrigenSuscripcion | None = None
    precio_monthly: Decimal | None
    creditos_disponibles: Decimal
    creditos_gastados: Decimal
    # Hay una Subscription de Stripe viva (no dada de baja): se cobra sola
    # cada mes y crear-pago no deja contratar otra encima (409).
    suscripcion_recurrente: bool = False
    # Se pidió cancelar al final del período: sigue vigente hasta
    # fecha_renovacion y después se pausa.
    cancela_al_vencer: bool = False
    # Hay un Customer de Stripe: se puede abrir el Customer Portal para
    # cancelar o gestionar el plan (POST /pagos/portal-cliente).
    portal_disponible: bool = False
    uso_ia: UsoIAOut = UsoIAOut()


class PortalClienteOut(BaseModel):
    """URL de una sesión del Customer Portal de Stripe (vence en minutos)."""
    url: str


Herramienta = Literal["agente", "vendedores", "herramientas", "crm_campo", "calendario"]
EstadoCuenta = Literal["vigente", "vencido", "cancelado", "sin_plan", "prueba", "suspendido"]


class PlanHerramientasOut(BaseModel):
    nombre: str
    herramientas: list[Herramienta]


class AccesoPlanOut(BaseModel):
    """
    Qué puede usar el negocio ahora mismo (services/acceso_plan.py). El
    portal lo lee al entrar para bloquear pantallas y mostrar el candado,
    sin esperar a que un endpoint le responda 402.
    """

    estado: EstadoCuenta
    plan: str | None
    herramientas: list[Herramienta]
    # Planes contratables, cada uno con lo que incluye: con esto la vista
    # de bloqueo dice "está en el plan Pro" y enlaza a ese plan.
    planes: list[PlanHerramientasOut]


# ============================================================
# STRIPE CONNECT — cobros propios de cada negocio
# ============================================================
# Separado de la facturación de la plataforma (arriba): esto es la cuenta
# de Stripe que CADA tenant conecta para cobrarle a SUS clientes.

EstadoCobroConnect = Literal["activo", "pagado", "desactivado"]


class ConnectEstadoOut(BaseModel):
    """
    Estado de la cuenta Connect del tenant. Todo en false/vacío si nunca
    conectó — no es un error, es el estado inicial (igual criterio que
    SuscripcionOut con un tenant que nunca pagó).
    """

    conectado: bool
    charges_habilitado: bool
    payouts_habilitado: bool
    detalles_enviados: bool
    requisitos_pendientes: list[str] = Field(default_factory=list)


class ConnectOnboardingOut(BaseModel):
    """URL del Account Link hospedado por Stripe. De un solo uso."""

    url: str


class CrearCobroConnectIn(BaseModel):
    descripcion: str = Field(min_length=2, max_length=255)
    monto: Decimal = Field(gt=0, max_digits=12, decimal_places=2)


class CobroConnectOut(BaseModel):
    id: UUID
    descripcion: str
    monto: Decimal
    moneda: str
    url_cobro: str | None
    estado: EstadoCobroConnect
    application_fee_monto: Decimal | None
    generado_por_agente: bool
    creado_en: datetime
    pagado_en: datetime | None


class CrearCobroConnectEventoIn(BaseModel):
    """
    Cuerpo de la tool del agente `generar_cobro_connect`
    (routers/eventos.py). A diferencia de `historial_citas_cliente` esta
    tool no necesita deducir QUIÉN es el cliente — solo de qué tenant es
    la conversación — así que `conversation_id` viaja como UUID normal (lo
    arma el propio backend en services/agente/herramientas.py, nunca el
    modelo) y no hace falta el truco de `Any` + interpretar_conversation_id.
    """

    tenant_id: UUID
    conversation_id: UUID
    descripcion: str = Field(min_length=2, max_length=255)
    monto: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    # Determinista, armada por el servidor: sha256(tenant:conversation:mensaje).
    # Un reintento del mismo mensaje entrante devuelve el mismo link.
    idempotency_key: str | None = Field(default=None, max_length=120)


class CrearCobroConnectEventoOut(BaseModel):
    """
    Nunca es un 404/409 por "cuenta no conectada": es un estado de negocio
    real que el agente debe poder explicarle al cliente en texto, no un
    error sin información.
    """

    ok: bool
    razon: Literal["connect_inactivo", "cuenta_no_conectada"] | None = None
    url_cobro: str | None = None
    monto: Decimal | None = None
    moneda: str | None = None
    duplicado: bool = False


# ============================================================
# GERENCIA DE PLATAFORMA
# ============================================================
# Todo lo de acá es del nivel gerencia (tabla gerencia_users), no del rol
# owner/superadmin de un tenant: son dos cosas distintas, ver deps.py.
# Nada de esta sección se filtra por tenant — el punto es ver todos.

EstadoTenantPlataforma = Literal["activo", "prueba", "suspendido", "baja"]
# Espejo de services.banxico.FuenteTipoCambio.
FuenteTipoCambio = Literal["moneda_usd", "banxico", "manual", "ninguno"]
OrigenTokens = Literal["agente", "herramienta", "resumen", "otro"]


class UsoTokensIn(BaseModel):
    """
    Lo que reporta n8n después de cada llamada al modelo.

    `idempotency_key` es opcional pero muy recomendable: con ella, un nodo
    de n8n que se reintenta no cuenta el consumo dos veces. Lo natural es
    mandar el id de la ejecución más el del nodo.
    """

    tenant_id: UUID
    conversation_id: UUID | None = None
    origen: OrigenTokens = "agente"
    modelo: str | None = Field(default=None, max_length=100)
    tokens_entrada: int = Field(default=0, ge=0)
    tokens_salida: int = Field(default=0, ge=0)
    costo_usd: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=6)
    idempotency_key: str | None = Field(default=None, max_length=120)


class UsoTokensOut(BaseModel):
    registrado: bool
    # False cuando la idempotency_key ya estaba: no es un error, es el
    # candado haciendo su trabajo. n8n no tiene que reintentar.
    duplicado: bool = False


class ConsumirCreditoIn(BaseModel):
    """
    n8n pide descontar 1 crédito antes de ejecutar una herramienta
    (services/creditos.py). `idempotency_key` es obligatoria: es el id de la
    ejecución del sub-workflow, y con ella un reintento no cobra dos veces.
    """

    tenant_id: UUID
    herramienta: str = Field(min_length=1, max_length=100)
    conversation_id: UUID | None = None
    idempotency_key: str = Field(min_length=1, max_length=255)


class ConsumirCreditoOut(BaseModel):
    # False = sin saldo: n8n no ejecuta la herramienta. No es un error HTTP
    # para que n8n lo distinga de un token inválido o un backend caído.
    permitido: bool
    motivo: Literal["sin_creditos"] | None = None
    saldo_restante: Decimal
    bolsa: Literal["plan", "comprados"] | None = None
    # True cuando la idempotency_key ya se había cobrado: no se descontó otra vez.
    duplicado: bool = False


class ConsumoTenantOut(BaseModel):
    """Consumo de un tenant dentro del rango consultado."""

    tokens_entrada: int
    tokens_salida: int
    tokens_total: int
    costo_usd: Decimal
    llamadas: int


class TenantGerenciaOut(BaseModel):
    tenant_id: UUID
    nombre: str
    # Owner primero, después superadmin, después el resto por antigüedad —
    # no es exhaustivo (un negocio puede tener varios portal_users), es
    # "con quién hablar de este negocio". None si no tiene ningún usuario
    # activo (alta sin terminar, o todos desactivados).
    email: str | None
    alta: datetime | None

    estado: EstadoTenantPlataforma
    estado_motivo: str | None
    estado_actualizado_en: datetime | None
    estado_actualizado_por: str | None

    agente_ia_activo: bool
    gestion_vendedores_activo: bool
    # El interruptor del módulo (tenant_servicios). Aparte del plan: el plan
    # da el derecho a usar el calendario, esto es que esté encendido.
    calendario_activo: bool
    # El efectivo, ya cruzado con pagos y suspensión: es lo que de verdad
    # responde n8n. Puede diferir de `agente_ia_activo`, y esa diferencia es
    # justo lo que gerencia necesita ver.
    agente_operando: bool

    plan: NombrePlan | None
    estado_suscripcion: EstadoSuscripcion | None
    # 'prueba' = la otorgó gerencia; en ese caso `fecha_renovacion` es el
    # fin de la prueba. None si nunca tuvo suscripción.
    origen_suscripcion: OrigenSuscripcion | None
    fecha_renovacion: datetime | None
    precio_monthly: Decimal | None
    creditos_disponibles: Decimal
    creditos_gastados: Decimal

    usuarios_portal: int
    vendedores_activos: int
    canales_activos: int
    ultimo_mensaje: datetime | None

    consumo: ConsumoTenantOut

    # Margen del período, en la moneda de cobro. `ingreso_periodo` es la
    # suscripción prorrateada más los créditos cobrados en la ventana (ver
    # routers/gerencia._sql_fichas). `costo_moneda` y `margen` son None si
    # no hay tipo de cambio: sin conversión no hay margen honesto.
    ingreso_periodo: Decimal
    costo_moneda: Decimal | None
    margen: Decimal | None
    # De dónde salió el tipo de cambio de esta ficha (ver FuenteTipoCambio
    # más abajo). Repetido en cada ficha —y no solo en TenantsGerenciaOut—
    # para que GET /gerencia/tenants/{id}, que devuelve una sola de estas
    # sin el envoltorio de la lista, también pueda mostrarlo.
    tipo_cambio_fuente: FuenteTipoCambio


class TenantsGerenciaOut(BaseModel):
    total: int
    dias: int
    # Moneda de ingreso_periodo / costo_moneda / margen ('mxn', 'usd'...).
    moneda: str
    tipo_cambio_configurado: bool
    # De dónde salió el tipo de cambio usado en esta respuesta. Ver
    # services/banxico.obtener_tipo_cambio: "banxico" es el FIX oficial del
    # día (con caché), "manual" es TIPO_CAMBIO_USD, "moneda_usd" es cuando
    # la moneda de cobro ya es USD (no hace falta convertir) y "ninguno" es
    # cuando no hay ninguna fuente disponible.
    tipo_cambio_fuente: FuenteTipoCambio
    items: list[TenantGerenciaOut]


class PuntoConsumoOut(BaseModel):
    """Un día de la serie. `dia` en ISO (YYYY-MM-DD), en UTC."""

    dia: date
    tokens_total: int
    costo_usd: Decimal
    llamadas: int


class ConsumoModeloOut(BaseModel):
    modelo: str
    tokens_total: int
    costo_usd: Decimal
    llamadas: int


class ConsumoOut(BaseModel):
    desde: datetime
    hasta: datetime
    total: ConsumoTenantOut
    por_dia: list[PuntoConsumoOut]
    por_modelo: list[ConsumoModeloOut]


class ResumenGerenciaOut(BaseModel):
    """Los números de la portada del panel de plataforma."""

    dias: int

    tenants_total: int
    tenants_activos: int
    tenants_prueba: int
    tenants_suspendidos: int
    tenants_baja: int
    # Alta dentro de la ventana consultada.
    tenants_nuevos: int
    # Con al menos un mensaje en la ventana. "Activos" comercialmente no es
    # lo mismo que activos de verdad, y la brecha entre los dos números es
    # el dato que importa.
    tenants_con_actividad: int
    # Suscripción activa pero cero mensajes en la ventana: pagan y no usan.
    tenants_en_riesgo: int

    suscripciones_activas: int
    mrr: Decimal

    mensajes: int
    consumo: ConsumoTenantOut
    # Ingreso cobrado (transacciones aprobadas) dentro de la ventana.
    ingresos_periodo: Decimal

    # Mismo criterio que la ficha de cada negocio: MRR prorrateado más
    # créditos cobrados, contra el costo de modelos convertido. None sin
    # TIPO_CAMBIO_USD.
    moneda: str
    ingreso_estimado: Decimal
    costo_moneda: Decimal | None
    margen: Decimal | None
    tipo_cambio_fuente: FuenteTipoCambio


class CambiarEstadoTenantIn(BaseModel):
    estado: EstadoTenantPlataforma
    # Obligatorio si el estado no es 'activo': lo valida el router, que es
    # quien puede devolver un 400 con un mensaje decente.
    motivo: str | None = Field(default=None, max_length=1000)
    notas: str | None = Field(default=None, max_length=2000)


class CambiarServiciosTenantIn(BaseModel):
    """
    Los dos interruptores de tenant_servicios. None = no tocar, para poder
    apagar uno sin tener que mandar el estado del otro.
    """

    agente_ia_activo: bool | None = None
    gestion_vendedores_activo: bool | None = None
    calendario_activo: bool | None = None
    motivo: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def al_menos_uno(self):
        if (
            self.agente_ia_activo is None
            and self.gestion_vendedores_activo is None
            and self.calendario_activo is None
        ):
            raise ValueError("Hay que indicar al menos un servicio para cambiar")
        return self


class AjusteCreditosIn(BaseModel):
    """
    Regalo o descuento manual de créditos. Positivo suma, negativo resta —
    mismo criterio de signo que credit_transactions.cantidad.
    """

    cantidad: Decimal = Field(max_digits=12, decimal_places=2)
    motivo: str = Field(min_length=3, max_length=500)

    @model_validator(mode="after")
    def no_cero(self):
        if self.cantidad == 0:
            raise ValueError("Un ajuste de cero créditos no hace nada")
        return self


class AjusteCreditosOut(BaseModel):
    creditos_disponibles: Decimal


UnidadDuracionPrueba = Literal["dias", "semanas", "fecha"]


class OtorgarPruebaIn(BaseModel):
    """
    Plan de prueba otorgado por gerencia (services/pruebas.py).

    La duración llega de una de tres formas, según `unidad`:
      - 'dias' / 'semanas': `cantidad` desde ahora.
      - 'fecha': `fecha_expiracion` explícita, con zona horaria.

    Los topes de acá son de forma (nada de 400 días); el tope real de tres
    meses calendario depende de "ahora" y lo aplica calcular_expiracion.
    """

    plan: NombrePlan
    unidad: UnidadDuracionPrueba
    cantidad: int | None = Field(default=None, ge=1, le=92)
    fecha_expiracion: datetime | None = None
    motivo: str = Field(min_length=3, max_length=500)

    @model_validator(mode="after")
    def duracion_coherente(self):
        if self.unidad == "fecha":
            if self.fecha_expiracion is None:
                raise ValueError("Falta la fecha de expiración")
            if self.cantidad is not None:
                raise ValueError("Con una fecha límite no va `cantidad`")
            # Una fecha sin zona horaria es ambigua (¿hora de quién?): mejor
            # rechazarla que vencer la prueba seis horas antes o después.
            if self.fecha_expiracion.tzinfo is None:
                raise ValueError("La fecha de expiración tiene que incluir zona horaria")
        else:
            if self.cantidad is None:
                raise ValueError("Falta la cantidad de días o semanas")
            if self.fecha_expiracion is not None:
                raise ValueError("Con días o semanas no va `fecha_expiracion`")
            if self.unidad == "semanas" and self.cantidad > 13:
                raise ValueError("La prueba dura como máximo 3 meses")
        return self


class RevocarPruebaIn(BaseModel):
    motivo: str = Field(min_length=3, max_length=500)


# Eliminación definitiva de un negocio (services/eliminacion_tenant.py).
CodigoBloqueoEliminacion = Literal[
    "cuenta_activa",
    "suscripcion_vigente",
    "cuenta_propia",
    # Solo en el borrado por el propio dueño (services/eliminacion_cuenta.py):
    "adeudo_pendiente",
    "adeudo_no_verificable",
]


class BloqueoEliminacionOut(BaseModel):
    codigo: CodigoBloqueoEliminacion
    mensaje: str


class EliminacionTenantOut(BaseModel):
    """
    Si el negocio se puede borrar y, si no, por qué. `bloqueos` vacío =
    eliminable. Lo demás es lo que se pierde: se muestra en la confirmación,
    no bloquea (los créditos sin usar se advierten, no impiden el borrado).
    """
    eliminable: bool
    bloqueos: list[BloqueoEliminacionOut]
    creditos_disponibles: Decimal
    usuarios_portal: int
    conversaciones: int
    transacciones: int


class EliminarTenantIn(BaseModel):
    # El nombre exacto del negocio, escrito a mano en el diálogo. El backend
    # lo vuelve a comparar: una llamada suelta a la API no borra nada por
    # error.
    confirmacion: str = Field(min_length=1, max_length=255)


# ------------------------------------------------------------
# Borrado de cuenta por el propio dueño (routers/cuenta.py)
# ------------------------------------------------------------
class EliminacionCuentaOut(BaseModel):
    """
    Si el dueño puede borrar su cuenta (= su negocio entero) y, si no, por
    qué. Lo demás se muestra en la confirmación y no bloquea.
    """
    eliminable: bool
    bloqueos: list[BloqueoEliminacionOut]
    # Suscripción ya cancelada que todavía tiene días pagados: se pierden al
    # borrar. Advertencia, no bloqueo: se recomienda esperar a esta fecha.
    pagado_hasta: datetime | None = None
    creditos_disponibles: Decimal
    usuarios_portal: int
    conversaciones: int
    # Cómo se re-autentica: con la contraseña o, en cuentas que entran solo
    # con Google, con una credencial de Google recién emitida.
    verificacion: Literal["password", "google"]


class EliminarCuentaIn(BaseModel):
    # Escrito a mano en el diálogo; el backend exige exactamente "ELIMINAR".
    confirmacion: str = Field(min_length=1, max_length=50)
    password: str | None = Field(default=None, max_length=256)
    google_credential: str | None = Field(default=None, max_length=4096)


class EntradaAuditoriaOut(BaseModel):
    id: UUID
    actor_email: str
    accion: str
    tenant_id: UUID | None
    # Se resuelve al vuelo contra tenants: la bitácora guarda solo el UUID
    # para que el registro sobreviva al borrado del negocio.
    tenant_nombre: str | None
    detalle: dict
    creado_en: datetime



# ------------------------------------------------------------
# Salud operativa
# ------------------------------------------------------------
SeveridadSalud = Literal["alta", "media", "baja"]


class ProblemaSaludOut(BaseModel):
    """
    Un problema operativo concreto de un negocio. Forma genérica a
    propósito: cada detector aporta filas del mismo tipo y la pantalla las
    agrupa por `tipo`, así que sumar un detector no toca el frontend.
    """

    tipo: str
    severidad: SeveridadSalud
    tenant_id: UUID | None
    tenant_nombre: str | None
    detalle: str
    fecha: datetime | None
    datos: dict = Field(default_factory=dict)


class AlertaGerenciaOut(BaseModel):
    id: UUID
    tipo: str
    tenant_id: UUID | None
    tenant_nombre: str | None
    titulo: str
    detalle: dict
    creada_en: datetime
    revisada_en: datetime | None
    revisada_por: str | None


class SaludOut(BaseModel):
    generado_en: datetime
    problemas: list[ProblemaSaludOut]
    alertas_abiertas: list[AlertaGerenciaOut]


# ------------------------------------------------------------
# Equipo de plataforma (gerencia_users)
# ------------------------------------------------------------
class GerenciaUsuarioIn(BaseModel):
    email: EmailStr
    full_name: str = Field(min_length=2, max_length=255)
    cargo: str = Field(min_length=2, max_length=100)


class GerenciaUsuarioOut(BaseModel):
    id: UUID
    email: str
    full_name: str
    cargo: str
    creado_en: datetime
    # El nivel se engancha por correo con portal_users: si no hay cuenta
    # con ese correo, el alta existe pero nadie puede usarla todavía.
    tiene_cuenta_portal: bool
    ultimo_acceso: datetime | None
    es_yo: bool
    # Es la persona de GERENCIA_PRINCIPAL_EMAIL (no se puede quitar).
    es_principal: bool = False
    # Lo que puede hacer quien consulta: alta y baja de miembros.
    puede_administrar: bool = False


# ------------------------------------------------------------
# Retención por cohortes
# ------------------------------------------------------------
class CohorteOut(BaseModel):
    """
    Negocios dados de alta en un mismo mes, y qué porcentaje siguió con
    actividad (al menos un mensaje) cada mes después. `retencion[0]` es el
    propio mes de alta; la lista termina en el mes actual, así que las
    cohortes recientes traen menos columnas.
    """

    mes: date
    tamano: int
    activos: list[int]
    retencion: list[float]


class CohortesOut(BaseModel):
    meses: int
    cohortes: list[CohorteOut]


# ------------------------------------------------------------
# Ver como el negocio (impersonación de solo lectura)
# ------------------------------------------------------------
class ImpersonarIn(BaseModel):
    # Obligatorio: entrar a mirar los datos de un cliente sin dejar dicho
    # por qué no tiene que ser posible.
    motivo: str = Field(min_length=5, max_length=500)


class ImpersonarOut(BaseModel):
    access_token: str
    expira_en: datetime
    # A quién se está viendo: el dueño del negocio, que es la cuenta cuyo
    # portal se reproduce.
    email_usuario: str
    tenant_nombre: str


# ------------------------------------------------------------
# Acceso de soporte con escritura, autorizado por el dueño
# (services/acceso_soporte.py, routers/acceso_soporte.py)
# ------------------------------------------------------------
EstadoAccesoSoporte = Literal[
    "pendiente", "aprobada", "rechazada", "revocada", "cancelada", "vencida", "terminada"
]


class SolicitarEscrituraIn(BaseModel):
    # Obligatorio y visible para el dueño: es lo que decide si autoriza.
    motivo: str = Field(min_length=5, max_length=500)


class AprobarEscrituraIn(BaseModel):
    duracion_min: Literal[15, 30, 60]


class SolicitudEscrituraOut(BaseModel):
    id: UUID
    gerente_email: str
    motivo: str
    estado: EstadoAccesoSoporte
    creada_en: datetime
    expira_en: datetime
    resuelta_en: datetime | None = None
    canal: Literal["portal", "correo"] | None = None
    duracion_min: int | None = None
    concede_hasta: datetime | None = None


class InfoEnlaceEscrituraOut(BaseModel):
    tenant_nombre: str
    gerente_email: str
    motivo: str
    estado: EstadoAccesoSoporte
    expira_en: datetime


# ------------------------------------------------------------
# Catálogo de planes (tabla `planes`), administrado desde plataforma
# ------------------------------------------------------------
# `PlanOut` (arriba) es lo que ve un tenant contratando — sin `activo` ni
# `orden`, y filtrado a `WHERE activo` antes de llegar ahí (ver
# routers/pagos.catalogo). Estos son para routers/gerencia_planes.py, que
# necesita ver y tocar también los planes apagados.
# Un Price de Stripe: "price_" + alfanumérico. Validarlo acá evita pegar por
# error un prod_... (el Product), que Stripe rechazaría recién al contratar,
# con el cliente ya en el checkout.
StripePriceId = Annotated[str, Field(pattern=r"^price_[A-Za-z0-9]+$", max_length=255)]
# Igual, pero "" también vale: en PATCH es la forma de borrarlo.
StripePriceIdOVacio = Annotated[str, Field(pattern=r"^(price_[A-Za-z0-9]+)?$", max_length=255)]


class PlanGerenciaOut(BaseModel):
    nombre: str
    descripcion: str | None
    precio_monthly: Decimal
    precio_annual: Decimal | None
    max_vendedores: int | None
    max_proveedores: int | None
    max_leads_mensuales: int | None
    creditos_incluidos_mensual: Decimal
    agente_ia_activo: bool
    gestion_vendedores_activo: bool
    herramientas_activo: bool
    crm_campo_activo: bool
    calendario_activo: bool
    activo: bool
    orden: int
    # Price recurrente de Stripe (price_...). None = todavía no se puede
    # contratar en línea (crear-pago responde 409).
    stripe_price_id: str | None
    # Límites del agente (45_limites_agente_plan.sql). None = sin límite.
    modelos_permitidos: list[str] | None
    historial_maximo: int | None
    # Cupo de números de WhatsApp (57_planes_cupo_herramientas.sql, spec 005a
    # RF-1). None = sin tope. En el panel, 0 lo quita.
    max_numeros_whatsapp: int | None = None
    # El plan permite vincular números en modo coexistencia (app móvil + API).
    coexistencia_activa: bool = False
    # Insignia "Recomendado" en la landing (74_plan_destacado.sql).
    destacado: bool = False
    # Lista de herramientas del agente por familia (plan_herramientas, RF-9).
    # Vacía = ninguna.
    herramientas_plan: list[str] = Field(default_factory=list)
    creado_en: datetime
    actualizado_en: datetime


def _validar_modelos_plan(v: list[str] | None) -> list[str] | None:
    """Solo modelos del catálogo; se guarda sin repetidos y en orden barato → caro."""
    if v is None:
        return None
    desconocidos = [m for m in v if m not in MODELOS_AGENTE]
    if desconocidos:
        raise ValueError(
            f"Modelo desconocido: {', '.join(desconocidos)}. Opciones: {', '.join(MODELOS_AGENTE)}"
        )
    return ordenar_modelos(v)


_FAMILIAS_PLAN = (
    "calendario", "sql_lectura", "http", "google_sheets", "google_docs", "db_externa", "multimedia", "archivos",
    "cotizaciones", "tiktok",
)


def _validar_familias_plan(v: list[str] | None) -> list[str] | None:
    """Solo familias del catálogo base (P5); se guarda sin repetidos y ordenada."""
    if v is None:
        return None
    desconocidas = [f for f in v if f not in _FAMILIAS_PLAN]
    if desconocidas:
        raise ValueError(f"Familia desconocida: {', '.join(desconocidas)}. Opciones: {', '.join(_FAMILIAS_PLAN)}")
    return sorted(set(v))


class PlanCrearIn(BaseModel):
    # Identificador estable: es lo que guarda `tenant_subscriptions.plan`
    # (FK a planes.nombre) y lo que va en la URL de PATCH. 50 y no 100 (el
    # largo de la columna de `planes`) porque tenant_subscriptions.plan es
    # VARCHAR(50) — ver 25_planes_herramientas.sql.
    nombre: NombrePlan
    descripcion: str | None = Field(default=None, max_length=2000)
    precio_monthly: Decimal = Field(ge=0, max_digits=10, decimal_places=2)
    precio_annual: Decimal | None = Field(default=None, ge=0, max_digits=10, decimal_places=2)
    # None = sin tope (plan tipo enterprise).
    max_vendedores: int | None = Field(default=None, ge=0, le=32767)
    # Proveedores activos del calendario (37_proveedor_cuenta.sql). None = sin tope.
    max_proveedores: int | None = Field(default=None, ge=0, le=32767)
    max_leads_mensuales: int | None = Field(default=None, ge=0)
    creditos_incluidos_mensual: Decimal = Field(
        default=Decimal(100), ge=0, max_digits=12, decimal_places=2
    )
    # Qué herramientas del portal incluye (services/acceso_plan.py).
    agente_ia_activo: bool = True
    gestion_vendedores_activo: bool = True
    herramientas_activo: bool = True
    crm_campo_activo: bool = True
    calendario_activo: bool = True
    activo: bool = True
    orden: int = Field(default=0, ge=0, le=32767)
    # Price recurrente mensual creado en el panel de Stripe. Opcional: sin
    # él el plan existe (sirve para pruebas) pero no se contrata en línea.
    stripe_price_id: StripePriceId | None = None
    # Límites del agente. None = sin límite. El primer modelo (en orden del
    # catálogo) es el que se usa por defecto al recortar.
    modelos_permitidos: list[str] | None = None
    historial_maximo: int | None = Field(default=None, ge=HISTORIAL_MIN, le=HISTORIAL_MAX)
    # Cupo de números de WhatsApp (spec 005a RF-1). None = sin tope. Se declara
    # Any para no recibir el 422 automático de Pydantic con un no entero:
    # el router lo valida y responde 400 `cupo_no_valido`.
    max_numeros_whatsapp: Any = None
    coexistencia_activa: bool = False
    destacado: bool = False
    # Lista de herramientas del agente por familia (RF-9). None = se siembra
    # desde los flags; [] = ninguna.
    herramientas_plan: list[str] | None = None

    @field_validator("modelos_permitidos")
    @classmethod
    def _modelos(cls, v):
        v = _validar_modelos_plan(v)
        if v is not None and not v:
            raise ValueError("Elige al menos un modelo, o déjalo en null para no limitar")
        return v

    @field_validator("herramientas_plan")
    @classmethod
    def _herramientas(cls, v):
        return _validar_familias_plan(v)


class PlanActualizarIn(BaseModel):
    """
    Parcial: lo que no venga (o venga en null) se deja como está — mismo
    criterio que CambiarServiciosTenantIn. `nombre` no está acá a propósito
    (ver el comentario en PlanCrearIn); para "renombrar" hay que dar de
    alta un plan nuevo y apagar el viejo con `activo=false`.

    Con este esquema no hay forma de BORRAR un `precio_annual` que ya
    existía (mandar null significa "no tocar", no "poner en null"). Es una
    limitación conocida y aceptada: es un caso raro, y para eso está SQL
    directo.
    """

    descripcion: str | None = Field(default=None, max_length=2000)
    precio_monthly: Decimal | None = Field(default=None, ge=0, max_digits=10, decimal_places=2)
    precio_annual: Decimal | None = Field(default=None, ge=0, max_digits=10, decimal_places=2)
    max_vendedores: int | None = Field(default=None, ge=0, le=32767)
    max_proveedores: int | None = Field(default=None, ge=0, le=32767)
    max_leads_mensuales: int | None = Field(default=None, ge=0)
    creditos_incluidos_mensual: Decimal | None = Field(
        default=None, ge=0, max_digits=12, decimal_places=2
    )
    agente_ia_activo: bool | None = None
    gestion_vendedores_activo: bool | None = None
    herramientas_activo: bool | None = None
    crm_campo_activo: bool | None = None
    calendario_activo: bool | None = None
    activo: bool | None = None
    orden: int | None = Field(default=None, ge=0, le=32767)
    # A diferencia de precio_annual, este sí se puede borrar: "" lo deja en
    # NULL (null sigue siendo "no tocar"). Hace falta para sacar un Price
    # que se archivó en Stripe.
    stripe_price_id: StripePriceIdOVacio | None = None
    # Límites del agente. null = no tocar; [] / 0 = quitar el límite.
    modelos_permitidos: list[str] | None = None
    historial_maximo: int | None = Field(default=None, ge=0, le=HISTORIAL_MAX)
    # Cupo de números (RF-1). null = no tocar; 0 = quitar el tope. Se declara
    # Any para validar a mano con 400 y no con el 422 de Pydantic.
    max_numeros_whatsapp: Any = None
    # null = no tocar.
    coexistencia_activa: bool | None = None
    destacado: bool | None = None
    # Lista de herramientas por familia (RF-9). null = no tocar; [] = ninguna.
    herramientas_plan: list[str] | None = None

    @field_validator("modelos_permitidos")
    @classmethod
    def _modelos(cls, v):
        return _validar_modelos_plan(v)

    @field_validator("herramientas_plan")
    @classmethod
    def _herramientas(cls, v):
        return _validar_familias_plan(v)

    @field_validator("historial_maximo")
    @classmethod
    def _historial(cls, v):
        if v is not None and 0 < v < HISTORIAL_MIN:
            raise ValueError(f"El historial máximo va de {HISTORIAL_MIN} a {HISTORIAL_MAX} (0 = sin límite)")
        return v

    @model_validator(mode="after")
    def al_menos_uno(self):
        if all(v is None for v in self.model_dump().values()):
            raise ValueError("Hay que indicar al menos un campo para actualizar")
        return self


# ============================================================
# CALENDARIOS
# ============================================================
EstadoReserva = Literal["confirmada", "cancelada", "completada", "no_asistio"]


class ProveedorCrearIn(BaseModel):
    nombre: str = Field(min_length=2, max_length=255)
    color: str = Field(default="#6366f1", pattern=r"^#[0-9a-fA-F]{6}$")
    orden: int = Field(default=0, ge=0, le=32767)


class ProveedorActualizarIn(BaseModel):
    nombre: str | None = Field(default=None, min_length=2, max_length=255)
    color: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    activo: bool | None = None
    orden: int | None = Field(default=None, ge=0, le=32767)

    @model_validator(mode="after")
    def al_menos_uno(self):
        if all(v is None for v in self.model_dump().values()):
            raise ValueError("Hay que indicar al menos un campo para actualizar")
        return self


class ProveedorOut(BaseModel):
    id: UUID
    tenant_id: UUID
    nombre: str
    color: str
    activo: bool
    orden: int
    creado_en: datetime
    # Cuenta del portal ligada (37_proveedor_cuenta.sql). None = sin acceso.
    portal_user_id: UUID | None = None


# Antelación mínima (horas) para que el CLIENTE cancele su cita. Entero JSON
# estricto: rechaza 1.5, 24.0, "24" y true (R3). None = sin regla.
AntelacionCancelacionHoras = Annotated[int, Field(strict=True, ge=0, le=720)]


class ServicioCrearIn(BaseModel):
    nombre: str = Field(min_length=2, max_length=255)
    duracion_minutos: int = Field(ge=5, le=480)
    precio: Decimal | None = Field(default=None, ge=0, max_digits=10, decimal_places=2)
    antelacion_cancelacion_horas: AntelacionCancelacionHoras | None = None


class ServicioActualizarIn(BaseModel):
    nombre: str | None = Field(default=None, min_length=2, max_length=255)
    duracion_minutos: int | None = Field(default=None, ge=5, le=480)
    precio: Decimal | None = Field(default=None, ge=0, max_digits=10, decimal_places=2)
    activo: bool | None = None
    # null EXPLÍCITO borra la regla; omitir el campo no la cambia (R4). Por eso
    # quien lo usa mira `model_fields_set`, no solo el valor.
    antelacion_cancelacion_horas: AntelacionCancelacionHoras | None = None

    @model_validator(mode="after")
    def al_menos_uno(self):
        """Cuenta campos presentes: `antelacion_cancelacion_horas: null` es un cambio válido."""
        if "antelacion_cancelacion_horas" in self.model_fields_set:
            return self
        if all(
            getattr(self, campo) is None
            for campo in ("nombre", "duracion_minutos", "precio", "activo")
        ):
            raise ValueError("Hay que indicar al menos un campo para actualizar")
        return self


class ServicioOut(BaseModel):
    id: UUID
    tenant_id: UUID
    nombre: str
    duracion_minutos: int
    precio: Decimal | None
    activo: bool
    creado_en: datetime
    antelacion_cancelacion_horas: int | None = None


class HorarioSemanalIn(BaseModel):
    """0=lunes … 6=domingo, igual que Python date.weekday()."""

    dia_semana: int = Field(ge=0, le=6)
    hora_inicio: time
    hora_fin: time

    @model_validator(mode="after")
    def rango_valido(self):
        if self.hora_fin <= self.hora_inicio:
            raise ValueError("hora_fin debe ser posterior a hora_inicio")
        return self


class ReemplazarHorariosIn(BaseModel):
    """PUT completo: reemplaza toda la semana del proveedor de una vez."""

    bloques: list[HorarioSemanalIn] = Field(default_factory=list)


class HorarioSemanalOut(BaseModel):
    id: UUID
    proveedor_id: UUID
    dia_semana: int
    hora_inicio: time
    hora_fin: time


class ExcepcionCrearIn(BaseModel):
    fecha: date
    disponible: bool = False
    hora_inicio: time | None = None
    hora_fin: time | None = None

    @model_validator(mode="after")
    def horario_coherente(self):
        if self.disponible and (self.hora_inicio is None or self.hora_fin is None):
            raise ValueError("Si el día está disponible hay que dar hora_inicio y hora_fin")
        if not self.disponible and (self.hora_inicio is not None or self.hora_fin is not None):
            raise ValueError("Un día no disponible no lleva horario")
        if self.hora_inicio and self.hora_fin and self.hora_fin <= self.hora_inicio:
            raise ValueError("hora_fin debe ser posterior a hora_inicio")
        return self


class ExcepcionOut(BaseModel):
    id: UUID
    proveedor_id: UUID
    fecha: date
    disponible: bool
    hora_inicio: time | None
    hora_fin: time | None


class DescansoCrearIn(BaseModel):
    """
    Exactamente uno de dia_semana/fecha: recurrente (todos los lunes,
    p.ej.) o puntual (una fecha concreta) — nunca ambos ni ninguno. A
    diferencia de ExcepcionCrearIn, un descanso nunca reemplaza la jornada:
    siempre la recorta.
    """

    dia_semana: int | None = Field(default=None, ge=0, le=6)
    fecha: date | None = None
    hora_inicio: time
    hora_fin: time
    etiqueta: str | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def dia_o_fecha(self):
        if (self.dia_semana is None) == (self.fecha is None):
            raise ValueError("Hay que indicar dia_semana o fecha, pero no ambos ni ninguno")
        if self.hora_fin <= self.hora_inicio:
            raise ValueError("hora_fin debe ser posterior a hora_inicio")
        return self


class DescansoOut(BaseModel):
    id: UUID
    proveedor_id: UUID
    dia_semana: int | None
    fecha: date | None
    hora_inicio: time
    hora_fin: time
    etiqueta: str | None


class ReservaCrearIn(BaseModel):
    """Alta manual desde el portal (walk-in o telefónico)."""

    proveedor_id: UUID
    servicio_id: UUID
    hora_inicio: datetime
    user_id: UUID | None = None
    cliente_nombre: str | None = Field(default=None, max_length=255)
    cliente_telefono: str | None = Field(default=None, max_length=50)
    notas: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def identifica_al_cliente(self):
        if self.user_id is None and not self.cliente_nombre:
            raise ValueError("Falta user_id o cliente_nombre para identificar al cliente")
        return self


class ReprogramarReservaIn(BaseModel):
    hora_inicio: datetime


class CancelarReservaIn(BaseModel):
    motivo: str | None = Field(default=None, max_length=500)


MetodoPago = Literal["efectivo", "tarjeta", "transferencia"]


class CambiarEstadoReservaIn(BaseModel):
    estado: Literal["completada", "no_asistio"]
    # Snapshot del cobro, no el precio de catálogo: obligatorios al
    # completar (el corte de caja diario necesita saber qué se cobró de
    # verdad), prohibidos en 'no_asistio' (no hubo nada que cobrar).
    precio_cobrado: Decimal | None = Field(default=None, ge=0, max_digits=10, decimal_places=2)
    metodo_pago: MetodoPago | None = None

    @model_validator(mode="after")
    def cobro_coherente_con_el_estado(self):
        if self.estado == "completada":
            if self.precio_cobrado is None or self.metodo_pago is None:
                raise ValueError(
                    "Para marcar una cita como completada hay que indicar precio_cobrado y metodo_pago"
                )
        elif self.precio_cobrado is not None or self.metodo_pago is not None:
            raise ValueError("precio_cobrado y metodo_pago solo aplican al completar la cita")
        return self


class ReservaOut(BaseModel):
    id: UUID
    tenant_id: UUID
    proveedor_id: UUID
    proveedor_nombre: str
    proveedor_color: str
    servicio_id: UUID
    servicio_nombre: str
    hora_inicio: datetime
    hora_fin: datetime
    estado: EstadoReserva
    user_id: UUID | None
    cliente_nombre: str | None
    cliente_telefono: str | None
    notas: str | None
    precio_cobrado: Decimal | None
    metodo_pago: MetodoPago | None
    creado_en: datetime
    # Regla de cancelación (spec 001). Solo se añaden; ninguno de los previos cambia.
    cancelacion_tardia: bool = False
    cancelada_por: Literal["cliente", "equipo"] | None = None
    antelacion_aplicada_horas: int | None = None


class CorteDiarioOut(BaseModel):
    """
    Resumen de caja de un día: cuántos servicios se completaron y cuánto se
    cobró en total. Solo lectura — se arma en el momento a partir de
    `reservas`, no hay tabla propia que se pueda desalinear con ella.
    """

    fecha: date
    total_servicios: int
    total_cobrado: Decimal
    servicios: list[ReservaOut]


class ReasignarReservaIn(BaseModel):
    """Cambia el barbero de una cita ya agendada, sin tocar su horario."""

    proveedor_id: UUID


EventoAuditoria = Literal[
    "creada", "reprogramada", "cambio_barbero", "cancelada", "completada", "no_asistio"
]


class ReservaAuditoriaOut(BaseModel):
    """
    Una fila de la bitácora de una reserva. Solo lectura: no hay
    ReservaAuditoriaIn ni endpoint de escritura manual — cada fila la genera
    el propio backend cuando procesa el evento correspondiente.
    """

    id: UUID
    tenant_id: UUID
    reserva_id: UUID
    evento: EventoAuditoria
    estado_anterior: EstadoReserva | None
    estado_nuevo: EstadoReserva
    motivo: str | None
    datos_anteriores: dict | None
    datos_nuevos: dict | None
    origen: Literal["portal", "n8n", "sistema"]
    actor: str
    actor_portal_user_id: UUID | None
    actor_user_id: UUID | None
    proveedor_nombre: str
    servicio_nombre: str
    cliente_nombre: str | None
    creado_en: datetime


class AvisoCitaOut(BaseModel):
    """
    Registro de un aviso de cita por WhatsApp (spec 004, RF-16). Solo lectura,
    solo gerencia. No expone el teléfono de destino ni la ejecución.
    """

    id: UUID
    reserva_id: UUID
    tipo: Literal["cancelacion", "recordatorio"]
    hora_inicio: datetime
    estado: Literal["en_curso", "enviado", "omitido", "fallido"]
    motivo: str | None
    sin_conversacion: bool
    creado_en: datetime
    cerrado_en: datetime | None


class ReemplazarHorariosOut(BaseModel):
    """
    `reservas_en_conflicto` no se cancela ni se toca: son citas futuras que
    quedaron fuera del horario nuevo. Guardar el horario nunca falla por
    esto — se avisa para que gerencia decida (avisar al cliente,
    reprogramar a mano, o revertir el cambio), no se decide por ella.
    """

    horarios: list[HorarioSemanalOut]
    reservas_en_conflicto: list[ReservaOut]


# ---- Calendarios: llamadas de n8n (routers/eventos.py) ----
class ConsultarDisponibilidadIn(BaseModel):
    tenant_id: UUID
    servicio_id: UUID
    proveedor_id: UUID | None = None
    fecha_desde: date
    fecha_hasta: date


class SlotDisponibleOut(BaseModel):
    proveedor_id: UUID
    proveedor_nombre: str
    hora_inicio: datetime
    hora_fin: datetime


class ConsultarDisponibilidadOut(BaseModel):
    calendario_activo: bool
    slots: list[SlotDisponibleOut]


class CrearReservaEventoIn(BaseModel):
    tenant_id: UUID
    proveedor_id: UUID
    servicio_id: UUID
    hora_inicio: datetime
    user_id: UUID | None = None
    cliente_nombre: str | None = Field(default=None, max_length=255)
    cliente_telefono: str | None = Field(default=None, max_length=50)
    notas: str | None = Field(default=None, max_length=1000)
    # Reintentos de n8n no deben crear una segunda reserva: mismo criterio
    # que UsoTokensIn.idempotency_key.
    idempotency_key: str | None = Field(default=None, max_length=120)

    @model_validator(mode="after")
    def identifica_al_cliente(self):
        if self.user_id is None and not self.cliente_nombre:
            raise ValueError("Falta user_id o cliente_nombre para identificar al cliente")
        return self


class CrearReservaEventoOut(BaseModel):
    creado: bool
    duplicado: bool = False
    reserva: ReservaOut | None = None
    # 'horario_ocupado' | 'fuera_de_horario' | 'proveedor_invalido' |
    # 'servicio_invalido' | None
    motivo_rechazo: str | None = None


class CancelarReservaEventoIn(BaseModel):
    tenant_id: UUID
    reserva_id: UUID
    motivo: str | None = Field(default=None, max_length=500)


class ConsultarCancelacionEventoIn(BaseModel):
    """Consulta previa del agente (spec 001 R27): no cancela nada."""

    tenant_id: UUID
    reserva_id: UUID


class ConsultaCancelacionOut(BaseModel):
    reserva_id: UUID
    estado: EstadoReserva
    servicio_id: UUID | None
    servicio_nombre: str | None
    hora_inicio: datetime
    antelacion_minima_horas: int | None
    segundos_restantes: int  # negativo si la cita ya empezó
    puede_cancelar: bool
    motivo_no_cancelable: Literal["reserva_no_confirmada", "cita_ya_iniciada"] | None
    cancelacion_seria_tardia: bool


class HistorialClienteEventoIn(BaseModel):
    """
    Cuerpo de la herramienta `historial_citas_cliente` del agente (spec 002
    R22, R23). `conversation_id` es `Any` a propósito: n8n lo manda como texto,
    pero un nulo, un número o un objeto no deben dar 422 sino el mismo 404 que
    una conversación inexistente (R6); lo interpreta el router. Es obligatorio
    (sin el campo, 422). Cualquier otro campo se ignora (pydantic los descarta):
    el cliente sale solo de la conversación.
    """

    tenant_id: UUID
    conversation_id: Any


class CitaHistorialAgenteOut(BaseModel):
    """
    Cita del historial que ve el agente (spec 002 R11, R24). A propósito NO
    declara identificador de cita, notas, quién canceló ni si fue tardía, ni
    precio, pago, motivo o teléfono: un campo que no existe en el modelo no
    puede filtrarse por error. `fecha_hora_inicio` es texto ISO 8601 con el
    desfase de la zona del negocio (pydantic normalizaría un datetime a UTC).
    """

    fecha_hora_inicio: str
    servicio_nombre: str
    proveedor_nombre: str
    estado: EstadoReserva


class HistorialCitasAgenteOut(BaseModel):
    citas: list[CitaHistorialAgenteOut]
    hay_mas: bool


class CitaProximaAgenteOut(BaseModel):
    """
    Cita futura confirmada del cliente, para que el agente pueda re-agendarla
    (herramienta `consultar_citas_proximas`). A diferencia del historial, SÍ
    lleva `reserva_id`: es lo que `reagendar_reserva` necesita. El backend
    vuelve a comprobar en cada llamada que esa cita es del cliente de la
    conversación, así que conocer un id no basta para mover la de otro.
    """

    reserva_id: UUID
    servicio_id: UUID
    proveedor_id: UUID
    fecha_hora_inicio: str
    servicio_nombre: str
    proveedor_nombre: str
    antelacion_minima_horas: int | None = None
    # Mover la cita ahora quedaría registrado como cancelación tardía.
    cancelacion_seria_tardia: bool = False


class CitasProximasAgenteOut(BaseModel):
    citas: list[CitaProximaAgenteOut]
    hay_mas: bool


class ReagendarReservaEventoIn(BaseModel):
    """
    Cuerpo de la herramienta `reagendar_reserva`. `conversation_id` es `Any`
    por la misma razón que en `HistorialClienteEventoIn`: un valor inválido
    debe dar el 404 uniforme, no un 422. Se mantienen servicio, proveedor y
    datos del cliente de la cita anterior: solo cambia la hora.
    """

    tenant_id: UUID
    conversation_id: Any
    reserva_id: UUID
    hora_inicio: datetime
    idempotency_key: str | None = Field(default=None, max_length=120)


class ReagendarReservaEventoOut(BaseModel):
    reagendada: bool
    duplicado: bool = False
    reserva: ReservaOut | None = None
    # None si fue un reintento duplicado (la anterior ya se había cancelado).
    reserva_anterior_id: UUID | None = None
    # La cita anterior quedó cancelada como tardía (regla de antelación).
    cancelacion_tardia: bool = False
    # 'horario_ocupado' | 'fuera_de_horario' | 'proveedor_invalido' |
    # 'servicio_invalido' | None
    motivo_rechazo: str | None = None


class CitaHistorialPortalOut(CitaHistorialAgenteOut):
    """
    Cita del historial que ve el equipo en el portal: lo del agente más hora de
    fin, notas, quién canceló y si fue tardía. Sin precio, pago, motivo de
    cancelación ni identificador de cita (R11, R13).
    """

    hora_fin: str
    notas: str | None = None
    cancelada_por: Literal["cliente", "equipo"] | None = None
    cancelacion_tardia: bool = False


class HistorialCitasPortalOut(BaseModel):
    citas: list[CitaHistorialPortalOut]
    hay_mas: bool


class CancelacionTardiaFilaOut(BaseModel):
    """Fila del reporte de plataforma (spec 001 R39, R46): sin datos del cliente final."""

    tenant_id: UUID
    tenant_nombre: str
    servicio_id: UUID | None
    servicio_nombre: str
    periodo: str  # AAAA-MM-DD o AAAA-MM, en la zona horaria del tenant
    tardias: int
    total_cliente: int


class ConversacionTransferidaIn(BaseModel):
    """
    n8n llama esto justo después de que la herramienta `escalar_humano`
    marca la conversación como 'transferred' en Postgres. Ese UPDATE por sí
    solo no llega al portal en vivo -- el WebSocket lo dispara este proceso
    (ver realtime.broadcast_alerta) -- así que sin esta llamada gerencia no
    se entera hasta que entra a filtrar conversaciones por estado.
    """

    tenant_id: UUID
    conversation_id: UUID
    canal: str = Field(max_length=20)
    motivo: str | None = Field(default=None, max_length=500)
    cliente_nombre: str | None = Field(default=None, max_length=200)
    cliente_telefono: str | None = Field(default=None, max_length=50)
    # A quién ligar la conversación: lo que el agente SUGIERE ('ventas',
    # 'agenda' u 'otro'). El backend decide quién la recibe; cualquier otro
    # valor (o ninguno) se trata como 'otro' y va al dueño.
    area: str | None = Field(default=None, max_length=20)


class ConversacionTransferidaOut(BaseModel):
    registrado: bool
    # Quién quedó con la conversación (None = no se asignó: ya tenía dueño).
    asignado_a: UUID | None = None
    cayo_en_owner: bool = False


class MensajeConversacionAsignadaIn(BaseModel):
    """
    n8n avisa que el cliente escribió en una conversación transferida, para
    que quien la tiene asignada se entere (el mensaje se guarda en silencio).
    """
    tenant_id: UUID
    conversation_id: UUID
    cliente_nombre: str | None = Field(default=None, max_length=200)
    texto: str | None = Field(default=None, max_length=500)


class MensajeConversacionAsignadaOut(BaseModel):
    avisado: bool


# ============================================================
# REPORTES DE INCIDENCIAS (routers/incidencias.py, gerencia_incidencias.py)
# ============================================================
EstadoReporte = Literal["abierto", "en_revision", "resuelto"]


class ReporteCreadoOut(BaseModel):
    """Respuesta de POST /reportes: solo el acuse, no lo que se guardó."""
    id: UUID


class ReporteGerenciaOut(BaseModel):
    id: UUID
    tenant_id: UUID | None
    nombre_negocio: str | None
    email: str
    resumen: str
    descripcion: str
    contexto: dict
    estado: EstadoReporte
    creado_en: datetime
    atendido_por: str | None
    atendido_en: datetime | None
    tiene_adjunto: bool


class ReporteEstadoIn(BaseModel):
    estado: EstadoReporte


# ============================================================
# EQUIPO: cuentas de member/vendedor por invitación (routers/equipo.py)
# ============================================================
RolInvitable = Literal["member", "vendedor", "proveedor"]


class InvitacionCrearIn(BaseModel):
    email: EmailStr
    role: RolInvitable
    # La cuenta se liga a una ficha: vendedor_id para 'vendedor',
    # proveedor_id (calendario) para 'proveedor'. 'member' no lleva ninguna.
    vendedor_id: UUID | None = None
    proveedor_id: UUID | None = None

    @model_validator(mode="after")
    def _ficha_segun_rol(self) -> "InvitacionCrearIn":
        if (self.role == "vendedor") != (self.vendedor_id is not None):
            raise ValueError("vendedor_id va solo, y siempre, en una invitación de vendedor")
        if (self.role == "proveedor") != (self.proveedor_id is not None):
            raise ValueError("proveedor_id va solo, y siempre, en una invitación de proveedor")
        return self


class InvitacionOut(BaseModel):
    id: UUID
    email: str
    role: RolInvitable
    vendedor_id: UUID | None
    vendedor_nombre: str | None
    proveedor_id: UUID | None = None
    proveedor_nombre: str | None = None
    creada_en: datetime
    expira_en: datetime
    # Sigue listada para que el dueño la reenvíe, pero el enlace ya no sirve.
    vencida: bool


class InvitacionCreadaOut(InvitacionOut):
    """
    Solo al crear o reenviar: el enlace en claro no se guarda, así que esta
    es la única vez que se puede devolver. Sirve para que el dueño lo mande
    por WhatsApp si el correo no llega (`correo_enviado` false).
    """
    enlace: str
    correo_enviado: bool


class UsuarioEquipoOut(BaseModel):
    id: UUID
    email: str
    role: str
    activo: bool
    nombre: str | None
    vendedor_id: UUID | None
    vendedor_nombre: str | None
    proveedor_id: UUID | None = None
    proveedor_nombre: str | None = None
    ultimo_acceso: datetime | None
    # Quien está mirando: el portal no le ofrece desactivarse a sí mismo.
    es_tu_cuenta: bool


class UsuarioEquipoActualizarIn(BaseModel):
    activo: bool


class InvitacionTokenIn(BaseModel):
    # El token es de 43 caracteres (32 bytes en base64url); el margen es
    # solo para no rechazar por largo antes de buscarlo.
    token: str = Field(min_length=20, max_length=200)


class InvitacionInfoOut(BaseModel):
    """Lo que ve el invitado antes de aceptar: a qué negocio y con qué rol."""
    email: str
    role: RolInvitable
    nombre_negocio: str
    vendedor_nombre: str | None
    proveedor_nombre: str | None = None
    expira_en: datetime


class AceptarInvitacionIn(_ConfirmaPassword, InvitacionTokenIn):
    password: PasswordNueva
    # Mismo criterio que RegistroIn: sin aceptación no se crea la cuenta.
    acepta_terminos: Annotated[bool, Field(strict=True)]

    @field_validator("acepta_terminos")
    @classmethod
    def _debe_aceptar(cls, v: bool) -> bool:
        if v is not True:
            raise ValueError("Debes aceptar los Términos y Condiciones para crear tu cuenta")
        return v


# ============================================================
# ONBOARDING: cuestionario de bienvenida (services/onboarding.py)
# ============================================================
# Las claves de GiroNegocio son también las de PLANTILLAS_GIRO en el
# servicio: sumar un giro es agregarlo en los dos lados.
GiroNegocio = Literal[
    "salon_belleza",
    "salud",
    "restaurante",
    "tienda",
    "inmobiliaria",
    "servicios_profesionales",
    "educacion",
    "otro",
]
TonoAgente = Literal["cercano", "formal", "juvenil"]
CanalOnboarding = Literal["whatsapp", "instagram", "facebook"]
EstadoOnboarding = Literal["sin_iniciar", "pendiente", "omitido", "completado"]


class OnboardingRespuestasIn(BaseModel):
    """
    Lo que contesta el dueño. Todo menos el giro tiene default para poder
    guardar a medias y retomar después.

    `descripcion` y `horario` terminan dentro del system prompt: se dejan en
    una sola línea (sin saltos que imiten una sección `# REGLAS` nueva) y con
    tope de largo. El dueño igual puede editar el prompt entero en /agente;
    esto es para que el texto generado quede limpio, no un control de
    seguridad.
    """
    giro: GiroNegocio
    descripcion: str = Field(default="", max_length=300)
    agenda_citas: bool = False
    vende_por_chat: bool = False
    visitas_campo: bool = False
    consulta_sistemas: bool = False
    num_vendedores: int = Field(default=0, ge=0, le=1000)
    num_proveedores: int = Field(default=0, ge=0, le=1000)
    canales: list[CanalOnboarding] = Field(default_factory=list, max_length=3)
    tono: TonoAgente = "cercano"
    horario: str = Field(default="", max_length=200)

    @field_validator("descripcion", "horario")
    @classmethod
    def _una_linea(cls, v: str) -> str:
        return " ".join(v.split())

    @field_validator("canales")
    @classmethod
    def _sin_repetidos(cls, v: list[str]) -> list[str]:
        return list(dict.fromkeys(v))


class PlanRecomendadoOut(BaseModel):
    nombre: str
    precio_monthly: Decimal
    herramientas: list[Herramienta]
    # None = sin tope.
    max_vendedores: int | None
    max_proveedores: int | None
    # False cuando ningún plan activo cubre todo: se recomienda el más
    # completo y `faltantes` dice qué queda afuera (para hablar con ventas).
    cubre_todo: bool
    faltantes: list[str]


class OnboardingRecomendacionOut(BaseModel):
    system_prompt: str
    modulos: list[Herramienta]
    # None solo si no hay ningún plan activo en el catálogo.
    plan: PlanRecomendadoOut | None


class OnboardingOut(BaseModel):
    estado: EstadoOnboarding
    respuestas: OnboardingRespuestasIn | None
    recomendacion: OnboardingRecomendacionOut | None
    # Si al aplicar se le daría el plan recomendado de prueba: solo a quien
    # nunca tuvo suscripción ni prueba del onboarding.
    prueba_disponible: bool
    dias_prueba: int
    # El prompt actual del agente lo escribió el dueño (no es el inicial ni
    # el último del onboarding): aplicar no lo pisa sin `sobrescribir_prompt`.
    prompt_editado: bool


class OnboardingAplicarIn(BaseModel):
    sobrescribir_prompt: bool = False


class PruebaOnboardingOut(BaseModel):
    plan: str
    vence: datetime


class OnboardingAplicadoOut(BaseModel):
    prompt_actualizado: bool
    modulos_encendidos: list[Herramienta]
    # Sugeridos que el plan vigente no incluye: se encienden al contratarlo.
    modulos_pendientes: list[Herramienta]
    prueba: PruebaOnboardingOut | None
    plan_recomendado: str | None


class OnboardingGerenciaOut(BaseModel):
    """Lo que ve gerencia de plataforma en la ficha del negocio."""
    estado: EstadoOnboarding
    respuestas: OnboardingRespuestasIn | None
    plan_recomendado: str | None
    completado_en: datetime | None
    omitido_en: datetime | None
    prueba_otorgada_en: datetime | None
    actualizado_en: datetime | None


# ------------------------------------------------------------
# Plantillas de WhatsApp de la cuenta global (spec 004, T8)
# ------------------------------------------------------------
EstadoPlantillaWhatsapp = Literal[
    "no_solicitada", "pendiente_aprobacion", "aprobada", "rechazada", "pausada"
]


class PlantillaWhatsappOut(BaseModel):
    nombre: str
    estado: EstadoPlantillaWhatsapp
    actualizada_en: datetime
    # Cuenta de gerencia que la cambió; None si fue el sistema (evento de NeuroAPI o error de envío).
    actualizada_por: UUID | None = None
    actualizada_por_email: str | None = None
    nota: str | None = None
    puede_reintentar: bool


class PlantillaWhatsappEstadoIn(BaseModel):
    estado: EstadoPlantillaWhatsapp
    nota: str | None = Field(default=None, max_length=500)


# ------------------------------------------------------------
# Plantillas de WhatsApp de cada negocio (API de plantillas de NeuroAPI)
# ------------------------------------------------------------
CategoriaPlantilla = Literal["UTILITY", "MARKETING", "AUTHENTICATION"]
EstadoPlantillaMeta = Literal["PENDING", "APPROVED", "REJECTED", "PAUSED", "DISABLED"]


class PlantillaBotonIn(BaseModel):
    tipo: Literal["QUICK_REPLY", "URL", "PHONE_NUMBER"]
    texto: str = Field(min_length=1, max_length=25)
    url: str | None = Field(default=None, max_length=2000)
    telefono: str | None = Field(default=None, max_length=20)


class PlantillaCrearIn(BaseModel):
    """Lo que manda el creador visual; el backend arma y valida los `components` de Meta."""

    nombre: str = Field(min_length=1, max_length=512)
    idioma: str = Field(default="es_MX", max_length=10)
    categoria: CategoriaPlantilla
    encabezado: str | None = Field(default=None, max_length=200)
    ejemplo_encabezado: str | None = Field(default=None, max_length=200)
    cuerpo: str = Field(min_length=1, max_length=2000)
    ejemplos_cuerpo: list[str] = Field(default_factory=list, max_length=20)
    pie: str | None = Field(default=None, max_length=200)
    botones: list[PlantillaBotonIn] = Field(default_factory=list, max_length=10)


class PlantillaUsoAviso(BaseModel):
    """Aviso de cita (spec 007) que tiene asignada la plantilla. `activo` = está encendido."""

    tipo: Literal["recordatorio", "cancelacion"]
    activo: bool


class PlantillaTenantOut(BaseModel):
    nombre: str
    idioma: str
    categoria: CategoriaPlantilla
    estado: EstadoPlantillaMeta
    motivo_rechazo: str | None = None
    componentes: list[dict[str, Any]] = Field(default_factory=list)
    # Cuántos valores pide el cuerpo al enviarla (mayor {{n}}); la UI arma el formulario con esto.
    variables_cuerpo: int = 0
    variable_encabezado: bool = False
    actualizada_en: datetime
    sincronizada_en: datetime | None = None
    # Avisos de cita que la usan. Borrarla con uno activo pide `forzar=true` (409 si no).
    en_uso_por: list[PlantillaUsoAviso] = Field(default_factory=list)
    # Cuenta de WhatsApp Business (sql/81): la WABA en Meta directo, "unica" en NeuroAPI.
    cuenta: str = "unica"


class NumeroDeCuentaOut(BaseModel):
    id: UUID | None = None
    telefono_visible: str | None = None
    es_principal: bool = False


class CuentaPlantillasOut(BaseModel):
    """Una WABA del negocio: sus números comparten las mismas plantillas."""

    clave: str
    numeros: list[NumeroDeCuentaOut] = Field(default_factory=list)
    # Es la del número principal: la que usan los avisos de cita.
    de_avisos: bool = False


class CuentasPlantillasOut(BaseModel):
    """GET /plantillas-whatsapp/mis-cuentas. `proveedor` None = sin WhatsApp conectado."""

    proveedor: Literal["meta", "neuroapi"] | None = None
    cuentas: list[CuentaPlantillasOut] = Field(default_factory=list)
    # `varias_cuentas_neuroapi`: se puede mirar, pero crear/borrar/probar da 409.
    bloqueo: str | None = None
    mensaje_bloqueo: str | None = None


class EnviarPlantillaIn(BaseModel):
    """Body de POST .../conversaciones/{id}/plantilla (plantilla aprobada desde la Bandeja)."""

    nombre: str = Field(min_length=1, max_length=512)
    valores_cuerpo: list[str] = Field(default_factory=list, max_length=20)
    valor_encabezado: str | None = Field(default=None, max_length=200)


class PlantillaPruebaIn(BaseModel):
    """Envío de prueba de una plantilla APPROVED a un teléfono."""

    telefono: str = Field(min_length=8, max_length=20)
    valores_cuerpo: list[str] = Field(default_factory=list, max_length=20)
    valor_encabezado: str | None = Field(default=None, max_length=200)

    @field_validator("telefono")
    @classmethod
    def _solo_digitos(cls, v: str) -> str:
        limpio = re.sub(r"[\s\-+()]", "", v)
        if not re.fullmatch(r"\d{8,15}", limpio):
            raise ValueError("Teléfono en formato internacional, ej. 593999999999")
        return limpio


# ============================================================
# AVISOS DE CITA POR NEGOCIO (spec 007, routers/avisos_cita_config.py)
# ============================================================
EstadoPlantillaAviso = Literal["NO_CREADA", "PENDING", "APPROVED", "REJECTED", "PAUSED", "DISABLED"]


class FuncionAvisoOut(BaseModel):
    tipo: Literal["recordatorio", "cancelacion"]
    nombre: str
    texto: str
    activa: bool
    estado_plantilla: EstadoPlantillaAviso
    motivo_rechazo: str | None = None


class ConfigAvisosOut(BaseModel):
    oferta: Literal["pendiente", "aceptada", "rechazada"]
    calendario_activo: bool
    numero_emisor_ok: bool
    # Siempre [recordatorio, cancelación].
    funciones: list[FuncionAvisoOut]
    # Confirmación tras POST /oferta; en GET va None.
    mensaje: str | None = None


class OfertaAvisosIn(BaseModel):
    accion: Literal["aceptar", "rechazar"]


class ConfigAvisosPatchIn(BaseModel):
    recordatorio_activo: bool | None = None
    cancelacion_activo: bool | None = None

    @model_validator(mode="after")
    def _al_menos_uno(self) -> "ConfigAvisosPatchIn":
        if self.recordatorio_activo is None and self.cancelacion_activo is None:
            raise ValueError("Indica recordatorio_activo o cancelacion_activo")
        return self


class NumeroGerenciaOut(BaseModel):
    """Número de WhatsApp cuyas conversaciones abre gerencia (GET /gerencia/numero-conversaciones)."""

    tenant_id: UUID
    tenant_nombre: str
    agente_canal_id: UUID


class VistaGerenciaOut(BaseModel):
    """Estado de la vista de gerencia para el dueño (GET /vista-gerencia)."""

    # False = este negocio no es el del número configurado: el portal no muestra nada.
    aplica: bool
    revocada: bool


# ============================================================
# Cotizaciones en PDF (sql/82, services/cotizaciones.py)
# ============================================================
class PlantillaCotizacionIn(BaseModel):
    """Valores de la plantilla. El servicio valida de nuevo (también la vista previa)."""

    diseno: Literal["clasico", "moderno"] = "clasico"
    color_primario: str = Field("#003883", pattern=r"^#[0-9A-Fa-f]{6}$")
    color_secundario: str = Field("#0891B2", pattern=r"^#[0-9A-Fa-f]{6}$")
    fuente: Literal["sans", "serif", "moderna"] = "sans"
    razon_social: str = Field("", max_length=150)
    rfc: str = Field("", max_length=20)
    direccion: str = Field("", max_length=300)
    telefono: str = Field("", max_length=40)
    correo: str = Field("", max_length=150)
    sitio_web: str = Field("", max_length=150)
    condiciones: str = Field("", max_length=1500)
    pie: str = Field("", max_length=300)
    vigencia_dias: int = Field(15, ge=1, le=365)
    iva_modo: Literal["agregar", "incluido", "sin_iva"] = "agregar"
    tasa_iva: Decimal = Field(Decimal("16"), ge=0, le=100)
    moneda: Literal["MXN", "USD"] = "MXN"
    prefijo_folio: str = Field("COT", pattern=r"^[A-Za-z0-9-]{1,10}$")


class PlantillaCotizacionOut(PlantillaCotizacionIn):
    tiene_logo: bool
    # Cambia cada vez que cambia el logo: el portal la agrega a la URL para no
    # mostrar uno viejo desde caché.
    logo_version: str | None = None
    actualizado_en: datetime | None = None


class PartidaCotizacionIn(BaseModel):
    descripcion: str = Field(..., min_length=1, max_length=300)
    cantidad: Decimal = Field(..., gt=0, le=1_000_000)
    precio_unitario: Decimal = Field(..., ge=0, le=100_000_000)


class CrearCotizacionIn(BaseModel):
    partidas: list[PartidaCotizacionIn] = Field(..., min_length=1, max_length=100)
    cliente_nombre: str | None = Field(None, max_length=150)
    notas: str | None = Field(None, max_length=500)


class CotizacionOut(BaseModel):
    id: UUID
    folio: str
    conversation_id: UUID | None = None
    user_id: UUID | None = None
    cliente_nombre: str
    emitida_por: UUID | None = None
    emitida_por_nombre: str | None = None
    emitida_por_agente: bool
    moneda: str
    subtotal: Decimal
    iva: Decimal
    total: Decimal
    vigencia_hasta: date
    estado: str
    created_at: datetime
    # Calculada con el día de hoy en la zona del negocio (no se guarda).
    vencida: bool = False
    # Cuántas veces se ha enviado al cliente (primer envío + reenvíos).
    envios: int = 0


class PartidaCotizacionOut(BaseModel):
    orden: int
    descripcion: str
    cantidad: Decimal
    precio_unitario: Decimal
    importe: Decimal


class EnvioCotizacionOut(BaseModel):
    id: UUID
    created_at: datetime
    por_agente: bool
    enviado_por_nombre: str | None = None


class CotizacionDetalleOut(CotizacionOut):
    notas: str = ""
    iva_modo: str
    tasa_iva: Decimal
    partidas: list[PartidaCotizacionOut]
    historial_envios: list[EnvioCotizacionOut]


class CotizacionEnviadaOut(BaseModel):
    cotizacion: CotizacionOut
    mensaje: MensajeOut


# ============================================================
# TikTok (spec 002). Entradas con `extra="forbid"`: un `account_id`, `tenant_id`
# o dirección de retorno que mande el cliente da 422 sin efecto (NF17 CA2, RF-3 CA1).
# ============================================================
class TikTokSinCuerpo(BaseModel):
    """Cuerpo opcional de las acciones que no reciben nada: cualquier campo es un 422."""

    model_config = ConfigDict(extra="forbid")


class TikTokAgenteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    activo: StrictBool


class TikTokResponderIn(BaseModel):
    """Respuesta del equipo a un comentario. El texto se valida en el servicio (422 con código propio)."""

    model_config = ConfigDict(extra="forbid")

    video_id: str = Field(min_length=1, max_length=256)
    texto: str


class TikTokModerarIn(BaseModel):
    """Ocultar o mostrar un comentario: cualquier otra acción es 422 (RF-16 CA1)."""

    model_config = ConfigDict(extra="forbid")

    video_id: str = Field(min_length=1, max_length=256)
    accion: Literal["ocultar", "mostrar"]


class TikTokProbarIn(BaseModel):
    """«Probar agente» de TikTok: un comentario de ejemplo de hasta 500 caracteres (RF-23 CA7)."""

    model_config = ConfigDict(extra="forbid")

    texto: str = Field(min_length=1, max_length=500)
    titulo_video: Optional[str] = Field(default=None, max_length=300)

    @field_validator("texto")
    @classmethod
    def _texto_no_vacio(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("El comentario de ejemplo no puede estar vacío")
        return v
