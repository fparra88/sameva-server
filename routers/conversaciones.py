"""Panel de conversaciones: listado, detalle, métricas y handoff humano."""

from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Response, UploadFile, status

from deps import (
    ROL_PROVEEDOR,
    ROL_VENDEDOR,
    ROLES_ACOTADOS_CONVERSACIONES,
    ROLES_GERENCIA,
    UsuarioActual,
    gerencia_actual,
    owner_sin_impersonar,
    permitir_a_roles_acotados,
    proveedor_actual,
    requiere_herramienta,
    tenant_actual,
    usuario_actual,
    vendedor_actual,
)
from realtime import avisar_a_usuario, emit_conversacion_estado, emit_mensaje
from session import conexion, fetch_one
from schemas import (
    AdjuntoOut,
    AsignableOut,
    AsignarConversacionIn,
    CotizacionEnviadaOut,
    CotizacionOut,
    CrearCotizacionIn,
    ContactoOut,
    ConversacionDetalleOut,
    ConversacionEstadoOut,
    ConversacionOcultaDetalleOut,
    ConversacionOcultaOut,
    ConversacionOut,
    EnviarMensajeIn,
    EnviarPlantillaIn,
    MensajeOut,
    LimpiarContextoOut,
    MetricasOut,
    PlantillaTenantOut,
)
from config import settings
from services import adjuntos
from services import contexto_conversacion as contexto
from routers.cotizaciones import alcance_cotizaciones
from services import cotizaciones as cotizaciones_svc
from services import conversaciones_ocultas as ocultas
from services.acceso_plan import acceso_plan, exigir_herramienta
from services import asignacion_conversaciones as asig
from services import avisos_conversacion as avisos
from services import conversaciones as svc
from services import meta
from services import perfil_contacto

# lectura_sin_plan: con el plan vencido el negocio sigue viendo su historial;
# lo que se corta es contestar a mano o devolverle el control a la IA.
router = APIRouter(
    prefix="/conversaciones",
    tags=["conversaciones"],
    # Las conversaciones son del negocio entero: el owner, el superadmin y el
    # member las ven todas, con quién las tiene. El vendedor y el proveedor
    # entran solo a estos endpoints, y cada uno los acota a lo suyo: lo que
    # les asignaron, más lo que su ficha les hace propio mientras nadie lo
    # tenga (conversacion_visible). Ni métricas ni editar el contacto.
    dependencies=[
        Depends(
            permitir_a_roles_acotados(
                "listar",
                "detalle",
                "enviar_mensaje",
                "enviar_adjunto",
                "enviar_cotizacion",
                "reenviar_cotizacion",
                "descargar_adjunto",
                "tomar",
                "volver_a_ia",
                "soltar",
            )
        ),
        Depends(requiere_herramienta("agente", lectura_sin_plan=True)),
    ],
)


# Router propio, SIN dependencias a nivel de router (spec 003): las del router de
# arriba (permitir_a_roles_acotados, requiere_herramienta) responderían 402 o
# dejarían pasar roles antes de que `owner_sin_impersonar` dé su 403.
router_contexto = APIRouter(prefix="/conversaciones", tags=["conversaciones"])


async def _alcance(usuario: UsuarioActual) -> svc.Alcance | None:
    """
    Qué ve quien llama: None si es del equipo del negocio (ve todo), o el
    alcance de su ficha si es vendedor / proveedor (ficha activa, o 403).
    """
    if usuario.role == ROL_PROVEEDOR:
        return svc.Alcance(usuario.id, proveedor_id=(await proveedor_actual(usuario)).id)
    if usuario.role == ROL_VENDEDOR:
        return svc.Alcance(usuario.id, vendedor_id=(await vendedor_actual(usuario)).id)
    return None


async def conversacion_visible(
    conversacion_id: UUID,
    usuario: UsuarioActual = Depends(usuario_actual),
    tenant_id: UUID = Depends(tenant_actual),
) -> None:
    """
    Para vendedor / proveedor: 404 si la conversación no existe en el negocio,
    403 si es de otro (es del mismo negocio, no se esconde que existe — mismo
    criterio que con el vendedor y sus leads).
    """
    alcance = await _alcance(usuario)
    if alcance is None:
        return
    suya = await svc.es_visible(tenant_id, conversacion_id, alcance)
    if suya is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversación no encontrada")
    if not suya:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Esta conversación es de otra persona del equipo",
        )


async def puede_operar(
    conversacion_id: UUID,
    usuario: UsuarioActual = Depends(usuario_actual),
    tenant_id: UUID = Depends(tenant_actual),
) -> None:
    """
    Para contestar o devolverla a la IA: si alguien la tiene asignada, solo él
    o la gerencia (owner/superadmin). Sin asignar, cualquiera que la vea (como
    hasta ahora). 403 con el nombre de quien la tiene: es del mismo negocio.
    Además de `conversacion_visible`, no en vez de: este solo mira al asignado.
    """
    fila = await fetch_one(
        f"""
        SELECT c.asignado_a, {svc._ASIGNADO_NOMBRE} AS nombre
        FROM conversations c
        LEFT JOIN portal_users pa ON pa.id = c.asignado_a
        WHERE c.id = $1 AND c.tenant_id = $2
        """,
        conversacion_id,
        tenant_id,
    )
    if fila is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversación no encontrada")
    if (
        fila["asignado_a"] is not None
        and fila["asignado_a"] != usuario.id
        and usuario.role not in ROLES_GERENCIA
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"La conversación la tiene {fila['nombre']}",
        )


def _filtro_asignada(asignada: str | None) -> str | None:
    """'mias' | 'sin_asignar' | uuid de una persona. Otra cosa: 422."""
    if asignada is None or asignada in ("mias", "sin_asignar"):
        return asignada
    try:
        return str(UUID(asignada))
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="'asignada' debe ser 'mias', 'sin_asignar' o el id de una persona",
        )


@router.get("", response_model=list[ConversacionOut])
async def listar(
    tenant_id: UUID = Depends(tenant_actual),
    canal: str | None = Query(None),
    estado: str | None = Query(None),
    buscar: str | None = Query(None, max_length=100),
    asignada: str | None = Query(None, max_length=36),
    numero_id: UUID | None = Query(None),
    necesita_humano: bool = Query(False),
    limite: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    usuario: UsuarioActual = Depends(usuario_actual),
):
    # Spec 005a RF-18: la vista por número es de la gerencia y member; el
    # vendedor y el proveedor conservan sus asignadas en la lista normal.
    if numero_id is not None and usuario.role in ROLES_ACOTADOS_CONVERSACIONES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Esta vista no está disponible para tu rol",
        )
    filas = await svc.listar(
        tenant_id,
        canal,
        estado,
        buscar,
        limite,
        offset,
        alcance=await _alcance(usuario),
        asignada=_filtro_asignada(asignada),
        yo=usuario.id,
        numero_id=numero_id,
        necesita_humano=necesita_humano,
    )
    return [ConversacionOut(**dict(f)) for f in filas]


@router.get("/asignables", response_model=list[AsignableOut])
async def listar_asignables(
    tenant_id: UUID = Depends(tenant_actual),
    _: UsuarioActual = Depends(gerencia_actual),
):
    """Cuentas del negocio a las que se les puede asignar una conversación (solo gerencia)."""
    return [AsignableOut(**dict(f)) for f in await asig.asignables(tenant_id)]


@router.get("/metricas", response_model=MetricasOut)
async def metricas(tenant_id: UUID = Depends(tenant_actual)):
    fila, canales = await svc.metricas(tenant_id)
    return MetricasOut(
        **dict(fila),
        por_canal={c["channel_type"]: c["n"] for c in canales},
    )


@router.get("/ocultas", response_model=list[ConversacionOcultaOut])
async def listar_ocultas(
    tenant_id: UUID = Depends(tenant_actual),
    _: UsuarioActual = Depends(gerencia_actual),
    limite: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    """Conversaciones de números desvinculados, en solo lectura (RF-14)."""
    async with conexion() as conn:
        filas = await ocultas.listar_ocultas(conn, tenant_id, limite=limite, desplazamiento=offset)
    return [ConversacionOcultaOut(**dict(f)) for f in filas]


@router.get("/ocultas/{conversacion_id}", response_model=ConversacionOcultaDetalleOut)
async def detalle_oculta(
    conversacion_id: UUID,
    tenant_id: UUID = Depends(tenant_actual),
    _: UsuarioActual = Depends(gerencia_actual),
):
    async with conexion() as conn:
        encontrada = await ocultas.detalle_oculta(conn, tenant_id, conversacion_id)
    if encontrada is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversación no encontrada",
        )
    return ConversacionOcultaDetalleOut(
        **dict(encontrada["conversacion"]),
        mensajes=[MensajeOut(**dict(m)) for m in encontrada["mensajes"]],
    )


@router.get("/{conversacion_id}", response_model=ConversacionDetalleOut)
async def detalle(
    conversacion_id: UUID,
    usuario: UsuarioActual = Depends(usuario_actual),
    tenant_id: UUID = Depends(tenant_actual),
    _: None = Depends(conversacion_visible),
):
    # El filtro por tenant_id va en el WHERE, no como validación aparte:
    # así es imposible leer la conversación de otro tenant aunque se
    # adivine el UUID.
    cab, mensajes = await svc.detalle(tenant_id, conversacion_id)
    if cab is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversación no encontrada",
        )

    # Plan: `acceso_plan` (no `exigir_herramienta`, que lanza 402): el detalle
    # nunca se corta por plan vencido (CL8), solo apaga el botón. Es la misma
    # lectura que usa el 402 del POST, así que ambos coinciden.
    es_owner_propio = (
        usuario.role == "owner"
        and usuario.impersonado_por is None
        and usuario.impersonado_por_id is None
    )
    plan_incluye_agente = (await acceso_plan(tenant_id)).permite("agente") if es_owner_propio else False
    corte = await contexto.ultimo_corte(tenant_id, conversacion_id)

    return ConversacionDetalleOut(
        **dict(cab),
        contexto_limpiado_en=corte["creado_en"] if corte else None,
        puede_limpiar_contexto=contexto.puede_limpiar_contexto(
            es_owner_propio,
            settings.CONTEXTO_CONVERSACION_N8N_PUBLICADO,
            cab["channel_type"],
            plan_incluye_agente,
        ),
        mensajes=[MensajeOut(**dict(m)) for m in mensajes],
    )


@router.post(
    "/{conversacion_id}/mensajes",
    response_model=MensajeOut,
    status_code=status.HTTP_201_CREATED,
)
async def enviar_mensaje(
    conversacion_id: UUID,
    datos: EnviarMensajeIn,
    usuario: UsuarioActual = Depends(usuario_actual),
    tenant_id: UUID = Depends(tenant_actual),
    _: None = Depends(conversacion_visible),
    __: None = Depends(puede_operar),
):
    """
    Respuesta manual mientras la conversación está transferida a un humano
    (Escenario 2). No requiere `gerencia_actual`: contestarle a un cliente
    es trabajo operativo del día a día, no un cambio de configuración del
    negocio — mismo criterio con el que hoy 'member' ya ve el pipeline.
    """
    fila = await svc.enviar_mensaje_humano(
        tenant_id, conversacion_id, datos.texto, usuario.id
    )
    mensaje = MensajeOut(**dict(fila), enviado_por=usuario.email)
    await emit_mensaje(tenant_id, conversacion_id, mensaje.model_dump(mode="json"))
    return mensaje


@router.post(
    "/{conversacion_id}/adjuntos",
    response_model=MensajeOut,
    status_code=status.HTTP_201_CREATED,
)
async def enviar_adjunto(
    conversacion_id: UUID,
    archivo: UploadFile = File(...),
    leyenda: str | None = Form(None, max_length=1024),
    usuario: UsuarioActual = Depends(usuario_actual),
    tenant_id: UUID = Depends(tenant_actual),
    _: None = Depends(conversacion_visible),
    __: None = Depends(puede_operar),
):
    """
    Imagen (JPG/PNG) o documento (PDF/DOCX) como respuesta manual por
    WhatsApp. Errores de archivo: 413 pesa de más, 415 tipo no permitido o
    extensión que no coincide, 422 vacío.
    """
    contenido = await svc.leer_subida(archivo)
    fila, adjunto = await svc.enviar_adjunto_humano(
        tenant_id, conversacion_id, contenido, archivo.filename, leyenda, usuario.id
    )
    mensaje = MensajeOut(
        **dict(fila),
        enviado_por=usuario.email,
        adjuntos=[AdjuntoOut(**dict(adjunto))],
    )
    await emit_mensaje(tenant_id, conversacion_id, mensaje.model_dump(mode="json"))
    return mensaje


@router.post(
    "/{conversacion_id}/cotizacion",
    response_model=CotizacionEnviadaOut,
    status_code=status.HTTP_201_CREATED,
)
async def enviar_cotizacion(
    conversacion_id: UUID,
    datos: CrearCotizacionIn,
    usuario: UsuarioActual = Depends(usuario_actual),
    tenant_id: UUID = Depends(tenant_actual),
    _: None = Depends(conversacion_visible),
    __: None = Depends(puede_operar),
):
    """
    Genera la cotización en PDF con la plantilla del negocio y la manda por
    WhatsApp como documento. Mismos permisos que mandar un adjunto. Los
    totales los calcula el servidor. Si el cliente está en el embudo, pasa a
    'cotizado' con el total como monto estimado.

    Antes de emitir se valida que se pueda enviar (conversación tomada,
    WhatsApp, credenciales): así no se gasta un folio en algo que no sale. Si
    el proveedor rechaza el envío, la cotización queda emitida (se puede
    descargar) y se devuelve el error del proveedor.
    """
    canal, _dest, _cred = await svc._preparar_envio(tenant_id, conversacion_id)
    if canal != "whatsapp":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Solo se pueden enviar cotizaciones por WhatsApp",
        )
    cot = await cotizaciones_svc.emitir(
        tenant_id=tenant_id,
        partidas_crudas=[p.model_dump() for p in datos.partidas],
        conversacion_id=conversacion_id,
        cliente_nombre=datos.cliente_nombre,
        notas=datos.notas,
        emitida_por=usuario.id,
    )
    pdf = cot.pop("pdf")
    fila, adjunto = await svc.enviar_adjunto_humano(
        tenant_id, conversacion_id, pdf, cotizaciones_svc.nombre_archivo(cot["folio"]),
        cotizaciones_svc.leyenda(cot), usuario.id,
    )
    await cotizaciones_svc.marcar_enviada(tenant_id, cot["id"], fila["id"], enviado_por=usuario.id)
    mensaje = MensajeOut(
        **dict(fila),
        enviado_por=usuario.email,
        adjuntos=[AdjuntoOut(**dict(adjunto))],
    )
    await emit_mensaje(tenant_id, conversacion_id, mensaje.model_dump(mode="json"))
    cot["estado"] = "enviada"
    return CotizacionEnviadaOut(cotizacion=CotizacionOut(**cot), mensaje=mensaje)


@router.post(
    "/{conversacion_id}/cotizaciones/{cotizacion_id}/reenviar",
    response_model=CotizacionEnviadaOut,
    status_code=status.HTTP_201_CREATED,
)
async def reenviar_cotizacion(
    conversacion_id: UUID,
    cotizacion_id: UUID,
    usuario: UsuarioActual = Depends(usuario_actual),
    tenant_id: UUID = Depends(tenant_actual),
    _: None = Depends(conversacion_visible),
    __: None = Depends(puede_operar),
):
    """
    Vuelve a mandar por WhatsApp una cotización ya emitida: el MISMO PDF y el
    mismo folio, sin regenerar (lo enviado no cambia aunque la plantilla sí).
    Mismos permisos que mandar un adjunto. La conversación tiene que ser del
    mismo cliente de la cotización (409 `cliente_distinto`); el vendedor solo
    reenvía las que él emitió. No cambia la etapa del embudo.
    """
    solo_de = alcance_cotizaciones(usuario)
    cot, pdf = await cotizaciones_svc.para_reenviar(tenant_id, cotizacion_id, conversacion_id, solo_de=solo_de)
    canal, _dest, _cred = await svc._preparar_envio(tenant_id, conversacion_id)
    if canal != "whatsapp":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Solo se pueden enviar cotizaciones por WhatsApp",
        )
    fila, adjunto = await svc.enviar_adjunto_humano(
        tenant_id, conversacion_id, pdf, cotizaciones_svc.nombre_archivo(cot["folio"]),
        cotizaciones_svc.leyenda(cot), usuario.id,
    )
    await cotizaciones_svc.marcar_enviada(tenant_id, cot["id"], fila["id"], enviado_por=usuario.id)
    mensaje = MensajeOut(
        **dict(fila),
        enviado_por=usuario.email,
        adjuntos=[AdjuntoOut(**dict(adjunto))],
    )
    await emit_mensaje(tenant_id, conversacion_id, mensaje.model_dump(mode="json"))
    datos = await cotizaciones_svc.detalle(tenant_id, cotizacion_id, solo_de=solo_de)
    return CotizacionEnviadaOut(cotizacion=CotizacionOut(**datos), mensaje=mensaje)


@router.get("/{conversacion_id}/plantillas", response_model=list[PlantillaTenantOut])
async def plantillas_de_conversacion(
    conversacion_id: UUID,
    tenant_id: UUID = Depends(tenant_actual),
    _: None = Depends(conversacion_visible),
):
    """Plantillas aprobadas que se pueden mandar en esta conversación (vacío fuera de WhatsApp)."""
    return [PlantillaTenantOut(**p) for p in await svc.plantillas_para_conversacion(tenant_id, conversacion_id)]


@router.post(
    "/{conversacion_id}/plantilla",
    response_model=MensajeOut,
    status_code=status.HTTP_201_CREATED,
)
async def enviar_plantilla(
    conversacion_id: UUID,
    datos: EnviarPlantillaIn,
    usuario: UsuarioActual = Depends(usuario_actual),
    tenant_id: UUID = Depends(tenant_actual),
    _: None = Depends(conversacion_visible),
    __: None = Depends(puede_operar),
):
    """
    Plantilla APPROVED del negocio como respuesta manual por WhatsApp: lo
    único que se puede mandar con la ventana de 24 h cerrada. Mismo permiso que
    escribir (`puede_operar`). 404 plantilla ajena o inexistente, 409 no
    aprobada / cliente de baja / no transferida, 422 faltan valores.
    """
    fila = await svc.enviar_plantilla_humano(
        tenant_id, conversacion_id, datos.nombre, datos.valores_cuerpo,
        datos.valor_encabezado, usuario.id,
    )
    mensaje = MensajeOut(**dict(fila), enviado_por=usuario.email)
    await emit_mensaje(tenant_id, conversacion_id, mensaje.model_dump(mode="json"))
    return mensaje


@router.get("/{conversacion_id}/adjuntos/{adjunto_id}")
async def descargar_adjunto(
    conversacion_id: UUID,
    adjunto_id: UUID,
    tenant_id: UUID = Depends(tenant_actual),
    _: None = Depends(conversacion_visible),
):
    """Contenido de un adjunto (enviado o recibido) de una conversación del tenant."""
    fila = await svc.obtener_adjunto(tenant_id, conversacion_id, adjunto_id)
    if fila is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Adjunto no encontrado",
        )
    return Response(
        content=bytes(fila["contenido"]),
        media_type=fila["mime"],
        headers=adjuntos.cabeceras_descarga(fila["nombre"], privado=True),
    )


@router.post("/{conversacion_id}/tomar", response_model=ConversacionEstadoOut)
async def tomar(
    conversacion_id: UUID,
    usuario: UsuarioActual = Depends(usuario_actual),
    tenant_id: UUID = Depends(tenant_actual),
    _: None = Depends(conversacion_visible),
):
    """
    Un humano toma el control y la conversación pasa a ser suya: la IA deja de
    contestar (inversa de volver-a-ia). Vale si está sin asignar; si ya la
    tiene otro, 409 — solo el owner se la quita (PUT/DELETE .../asignacion).
    """
    previo = await fetch_one(
        "SELECT asignado_a FROM conversations WHERE id = $1 AND tenant_id = $2",
        conversacion_id,
        tenant_id,
    )
    fila = await asig.tomar(tenant_id, conversacion_id, usuario.id)
    await emit_conversacion_estado(tenant_id, conversacion_id, fila["status"], fila["asignado_a"])
    # Tomarla de nuevo siendo suya es idempotente y no es una novedad.
    if previo is None or previo["asignado_a"] != usuario.id:
        await avisos.tomada(tenant_id, conversacion_id, usuario.email)
    return ConversacionEstadoOut(**dict(fila))


@router.post("/{conversacion_id}/volver-a-ia", response_model=ConversacionEstadoOut)
async def volver_a_ia(
    conversacion_id: UUID,
    usuario: UsuarioActual = Depends(usuario_actual),
    tenant_id: UUID = Depends(tenant_actual),
    _: None = Depends(conversacion_visible),
    __: None = Depends(puede_operar),
):
    """Le devuelve el control a la IA (Escenario 4) y termina la asignación."""
    previo = (await fetch_one(
        "SELECT asignado_a FROM conversations WHERE id = $1 AND tenant_id = $2",
        conversacion_id,
        tenant_id,
    ))
    fila = await svc.volver_a_ia(tenant_id, conversacion_id, usuario.id)
    await emit_conversacion_estado(
        tenant_id, conversacion_id, fila["status"], None,
        extra_usuarios=[previo["asignado_a"]] if previo else (),
    )
    await avisos.devuelta_a_ia(
        tenant_id, conversacion_id, previo["asignado_a"] if previo else None,
        usuario.id, usuario.email,
    )
    return ConversacionEstadoOut(**dict(fila))


@router_contexto.post(
    "/{conversacion_id}/limpiar-contexto", status_code=201, response_model=LimpiarContextoOut
)
async def limpiar_contexto(
    conversacion_id: str,  # str a propósito: el 422 de formato se decide en el paso 5, no antes
    usuario: UsuarioActual = Depends(owner_sin_impersonar),  # paso 1 (403), primera dependencia
    tenant_id: UUID = Depends(tenant_actual),
) -> LimpiarContextoOut:
    """
    Registra un corte de contexto: el agente solo usará los mensajes posteriores.
    No borra ni cambia nada más. Orden: 403 (guarda), 404, 409 (flag), 402 (plan), 422 (id).
    """
    try:
        id_conversacion: UUID | None = UUID(conversacion_id)
    except ValueError:
        id_conversacion = None
    if id_conversacion is not None:
        if await contexto.conversacion_de_cliente(tenant_id, id_conversacion) is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversación no encontrada")
    if not settings.CONTEXTO_CONVERSACION_N8N_PUBLICADO:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Limpiar el contexto del agente todavía no está disponible.",
        )
    await exigir_herramienta(tenant_id, "agente")  # mismo 402 que volver-a-ia
    if id_conversacion is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="conversacion_id no es un identificador válido",
        )
    corte = await contexto.registrar_corte(tenant_id, id_conversacion, usuario.id)
    return LimpiarContextoOut(conversacion_id=id_conversacion, contexto_limpiado_en=corte["creado_en"])


@router.put("/{conversacion_id}/asignacion", response_model=ConversacionEstadoOut)
async def asignar(
    conversacion_id: UUID,
    datos: AsignarConversacionIn,
    usuario: UsuarioActual = Depends(gerencia_actual),
    tenant_id: UUID = Depends(tenant_actual),
):
    """
    El owner (o superadmin) asigna o reasigna la conversación a una cuenta de
    `ROLES_ASIGNABLES`. Apaga la IA. Al asignado le llega una alerta personal;
    al anterior, el aviso de que ya no es suya.
    """
    fila, anterior = await asig.asignar(
        tenant_id, conversacion_id, datos.asignado_a, usuario.id, datos.nota
    )
    await emit_conversacion_estado(
        tenant_id, conversacion_id, fila["status"], fila["asignado_a"], extra_usuarios=[anterior]
    )
    if anterior != datos.asignado_a:
        await avisos.liberada(
            tenant_id, conversacion_id, anterior, usuario.id, usuario.email, reasignada=True
        )
    if datos.asignado_a != usuario.id:
        await avisar_a_usuario(
            tenant_id,
            datos.asignado_a,
            "conversacion_asignada",
            "Te asignaron una conversación",
            "Tienes un cliente esperando atención" + (f" — {datos.nota}" if datos.nota else ""),
            {"conversation_id": str(conversacion_id)},
        )
    return ConversacionEstadoOut(**dict(fila))


@router.delete("/{conversacion_id}/asignacion", response_model=ConversacionEstadoOut)
async def soltar(
    conversacion_id: UUID,
    usuario: UsuarioActual = Depends(usuario_actual),
    tenant_id: UUID = Depends(tenant_actual),
    _: None = Depends(conversacion_visible),
):
    """
    Deja la conversación sin asignar (sigue en modo humano). El owner se la
    quita a quien sea; el asignado puede soltar la suya.
    """
    fila, anterior = await asig.liberar(
        tenant_id, conversacion_id, usuario.id, es_gerencia=usuario.role in ROLES_GERENCIA
    )
    await emit_conversacion_estado(
        tenant_id, conversacion_id, fila["status"], None, extra_usuarios=[anterior]
    )
    await avisos.liberada(tenant_id, conversacion_id, anterior, usuario.id, usuario.email)
    return ConversacionEstadoOut(**dict(fila))


@router.post("/{conversacion_id}/contacto", response_model=ContactoOut)
async def actualizar_contacto(
    conversacion_id: UUID,
    tenant_id: UUID = Depends(tenant_actual),
):
    """
    Le pregunta a Meta el nombre del contacto y lo guarda en `users`.

    El webhook solo trae un id numérico interno de la app (PSID en
    Messenger, IGSID en Instagram), por eso las conversaciones aparecen
    sin nombre hasta que se consulta el perfil. Se hace bajo demanda y no
    al listar: sería una llamada a la Graph API por conversación en cada
    carga de la pantalla.
    """
    fila = await fetch_one(
        """
        SELECT c.channel_type, u.id AS user_id,
               u.instagram_id, u.facebook_id
        FROM conversations c
        JOIN users u ON u.id = c.user_id
        WHERE c.id = $1 AND c.tenant_id = $2
        """,
        conversacion_id,
        tenant_id,
    )
    if fila is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversación no encontrada",
        )

    canal = fila["channel_type"]
    if canal == "whatsapp":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "WhatsApp no tiene API de perfil: el nombre del contacto llega "
                "en el propio mensaje y lo guarda el flujo que lo recibe."
            ),
        )

    contacto_id = fila["instagram_id"] if canal == "instagram" else fila["facebook_id"]
    if not contacto_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"El contacto no tiene un identificador de {canal} guardado",
        )

    try:
        perfil = await perfil_contacto.consultar_y_guardar(
            tenant_id, fila["user_id"], canal, contacto_id
        )
    except perfil_contacto.PerfilNoDisponible as e:
        raise HTTPException(status_code=e.status, detail=e.detail)
    except meta.MetaError as e:
        raise meta.a_http(e)

    nombre = perfil["nombre"]
    username = perfil["username"]

    return ContactoOut(
        usuario_nombre=nombre,
        usuario_username=username,
        actualizado=bool(nombre or username),
    )
