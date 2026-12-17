"""
Retención de datos de terceros de TikTok (spec 002, T7): RF-30 CA1, CA2, CA5, CA8.

BD real; `ahora` inyectado. C11 = 180 días (comentarios), C12 = 7 días (entregas).
"""

from datetime import timedelta
from uuid import uuid4

import pytest

from config import settings
from services import tiktok_cuentas, tiktok_datos
from session import execute, fetch_value
from tests.ayuda_tiktok_agente import AHORA, sembrar

pytestmark = pytest.mark.usefixtures("tiktok_habilitado")

DIAS_COMENTARIOS = settings.TIKTOK_RETENCION_COMENTARIOS_DIAS
DIAS_ENTREGAS = settings.TIKTOK_RETENCION_ENTREGAS_DIAS


async def _n(tabla, tenant_id):
    return await fetch_value(f"SELECT count(*) FROM {tabla} WHERE tenant_id = $1", tenant_id)


async def _comentario_con_todo(negocio, cuenta, *, recibido, video="v1"):
    """Comentario con respuesta del equipo y decisión: lo que la cascada debe arrastrar."""
    s = await sembrar(negocio, cuenta=cuenta, video_id=video, creado=recibido, saldo=None)
    await execute("UPDATE tiktok_comentarios SET recibido_en = $2 WHERE id = $1", s["comentario_id"], recibido)
    await execute(
        """
        INSERT INTO tiktok_respuestas (tenant_id, cuenta_id, comentario_id, reply_comment_id, texto, origen, creada_en)
        VALUES ($1, $2, $3, $4, 'respuesta', 'equipo', $5)
        """,
        s["tenant_id"], cuenta["id"], s["comentario_id"], f"r-{uuid4().hex[:10]}", recibido,
    )
    return s


async def test_borra_comentarios_con_mas_de_c11_dias_y_arrastra_respuestas_y_decisiones(negocio_tiktok):
    cuenta = await negocio_tiktok["crear_cuenta"]()
    t = negocio_tiktok["tenant_id"]
    vieja = await _comentario_con_todo(negocio_tiktok, cuenta, recibido=AHORA - timedelta(days=DIAS_COMENTARIOS, seconds=1))
    limite = await _comentario_con_todo(negocio_tiktok, cuenta, recibido=AHORA - timedelta(days=DIAS_COMENTARIOS))
    reciente = await _comentario_con_todo(negocio_tiktok, cuenta, recibido=AHORA - timedelta(days=1))
    resultado = await tiktok_datos.aplicar_retencion(AHORA)
    assert resultado["comentarios"] == 1
    assert await fetch_value("SELECT count(*) FROM tiktok_comentarios WHERE id = $1", vieja["comentario_id"]) == 0
    assert await fetch_value("SELECT count(*) FROM tiktok_respuestas WHERE comentario_id = $1", vieja["comentario_id"]) == 0
    assert await fetch_value("SELECT count(*) FROM tiktok_decisiones WHERE comentario_id = $1", vieja["comentario_id"]) == 0
    # «Más de» C11 días: justo en el límite todavía se conserva.
    for conservado in (limite, reciente):
        assert await fetch_value("SELECT count(*) FROM tiktok_comentarios WHERE id = $1", conservado["comentario_id"]) == 1
        assert await fetch_value("SELECT count(*) FROM tiktok_respuestas WHERE comentario_id = $1", conservado["comentario_id"]) == 1
        assert await fetch_value("SELECT count(*) FROM tiktok_decisiones WHERE comentario_id = $1", conservado["comentario_id"]) == 1
    assert await _n("tiktok_comentarios", t) == 2


async def test_no_borra_los_videos(negocio_tiktok):
    cuenta = await negocio_tiktok["crear_cuenta"]()
    await _comentario_con_todo(negocio_tiktok, cuenta, recibido=AHORA - timedelta(days=DIAS_COMENTARIOS + 30))
    await execute(
        "UPDATE tiktok_videos SET visto_en = $2 WHERE tenant_id = $1",
        negocio_tiktok["tenant_id"], AHORA - timedelta(days=DIAS_COMENTARIOS + 30),
    )
    await tiktok_datos.aplicar_retencion(AHORA)
    assert await _n("tiktok_comentarios", negocio_tiktok["tenant_id"]) == 0
    assert await _n("tiktok_videos", negocio_tiktok["tenant_id"]) == 1


async def test_borra_entregas_con_mas_de_c12_dias(negocio_tiktok):
    cuenta = await negocio_tiktok["crear_cuenta"]()
    t = negocio_tiktok["tenant_id"]
    for recibida in (
        AHORA - timedelta(days=DIAS_ENTREGAS, seconds=1),
        AHORA - timedelta(days=DIAS_ENTREGAS),
        AHORA - timedelta(days=1),
    ):
        await execute(
            "INSERT INTO tiktok_entregas (tenant_id, cuenta_id, delivery_id, recibida_en) VALUES ($1, $2, $3, $4)",
            t, cuenta["id"], uuid4(), recibida,
        )
    resultado = await tiktok_datos.aplicar_retencion(AHORA)
    assert resultado["entregas"] == 1
    assert await _n("tiktok_entregas", t) == 2


async def test_los_eventos_401_se_purgan_a_las_24_horas(negocio_tiktok):
    cuenta = await negocio_tiktok["crear_cuenta"]()
    t = negocio_tiktok["tenant_id"]
    for creado in (AHORA - timedelta(hours=25), AHORA - timedelta(hours=1)):
        await execute(
            "INSERT INTO tiktok_401_eventos (tenant_id, cuenta_id, creado_en) VALUES ($1, $2, $3)", t, cuenta["id"], creado
        )
    resultado = await tiktok_datos.aplicar_retencion(AHORA)
    assert resultado["eventos_401"] >= 1
    assert await _n("tiktok_401_eventos", t) == 1


async def test_es_global_y_conserva_lo_reciente_de_cada_negocio(negocio_tiktok, segundo_negocio_tiktok):
    cuenta_a = await negocio_tiktok["crear_cuenta"]()
    cuenta_b = await segundo_negocio_tiktok["crear_cuenta"]()
    await _comentario_con_todo(negocio_tiktok, cuenta_a, recibido=AHORA - timedelta(days=DIAS_COMENTARIOS + 1))
    await _comentario_con_todo(negocio_tiktok, cuenta_a, recibido=AHORA - timedelta(days=2))
    await _comentario_con_todo(segundo_negocio_tiktok, cuenta_b, recibido=AHORA - timedelta(days=DIAS_COMENTARIOS + 1))
    await _comentario_con_todo(segundo_negocio_tiktok, cuenta_b, recibido=AHORA - timedelta(days=3))
    await tiktok_datos.aplicar_retencion(AHORA)
    for negocio in (negocio_tiktok, segundo_negocio_tiktok):
        assert await _n("tiktok_comentarios", negocio["tenant_id"]) == 1
        assert await _n("tiktok_respuestas", negocio["tenant_id"]) == 1
        assert await _n("tiktok_decisiones", negocio["tenant_id"]) == 1


async def test_la_retencion_no_toca_cuentas_ni_nada_de_lo_negocio(negocio_tiktok):
    cuenta = await negocio_tiktok["crear_cuenta"]()
    await execute(
        "INSERT INTO tiktok_sesiones (tenant_id, state, estado, creada_en, expira_en) VALUES ($1, $2, 'completada', $3, $3)",
        negocio_tiktok["tenant_id"], f"state-{uuid4()}", AHORA - timedelta(days=400),
    )
    await tiktok_datos.aplicar_retencion(AHORA)
    assert await _n("tiktok_cuentas", negocio_tiktok["tenant_id"]) == 1
    assert await _n("tiktok_sesiones", negocio_tiktok["tenant_id"]) == 1
    assert cuenta["id"]


async def test_sin_nada_que_borrar_devuelve_ceros(negocio_tiktok):
    resultado = await tiktok_datos.aplicar_retencion(AHORA)
    assert resultado["comentarios"] == 0 and resultado["entregas"] == 0


async def test_desconectar_no_borra_datos(negocio_tiktok):
    cuenta = await negocio_tiktok["crear_cuenta"]()
    t = negocio_tiktok["tenant_id"]
    await _comentario_con_todo(negocio_tiktok, cuenta, recibido=AHORA - timedelta(days=1))
    await tiktok_cuentas.desconectar(t, AHORA)
    for tabla in ("tiktok_comentarios", "tiktok_respuestas", "tiktok_videos"):
        assert await _n(tabla, t) == 1


async def test_reemplazar_no_borra_datos(negocio_tiktok):
    cuenta = await negocio_tiktok["crear_cuenta"]()
    t = negocio_tiktok["tenant_id"]
    await _comentario_con_todo(negocio_tiktok, cuenta, recibido=AHORA - timedelta(days=1))
    await execute("UPDATE tiktok_cuentas SET estado = 'reemplazada', cerrada_en = $2 WHERE id = $1", cuenta["id"], AHORA)
    await negocio_tiktok["crear_cuenta"]()
    for tabla in ("tiktok_comentarios", "tiktok_respuestas", "tiktok_videos"):
        assert await _n(tabla, t) == 1


TABLAS = (
    "tiktok_cuentas", "tiktok_sesiones", "tiktok_videos", "tiktok_comentarios", "tiktok_respuestas",
    "tiktok_decisiones", "tiktok_entregas", "tiktok_agente_cambios", "tiktok_borrados", "tiktok_401_eventos",
)


async def test_sin_filas_huerfanas_al_eliminar_el_negocio(db):
    from tests.conftest import _equipar_negocio_tiktok, _desmontar_negocio_tiktok
    from security import crear_access_token, hash_password

    tenant_id, usuario_id = uuid4(), uuid4()
    await execute("INSERT INTO tenants (id, name) VALUES ($1, 'Efímero')", tenant_id)
    await execute(
        "INSERT INTO portal_users (id, tenant_id, email, password_hash, role, is_active) VALUES ($1, $2, $3, $4, 'owner', true)",
        usuario_id, tenant_id, f"efimero-{usuario_id}@ejemplo.com", hash_password("x" * 12),
    )
    negocio = await _equipar_negocio_tiktok(tenant_id, usuario_id, crear_access_token(usuario_id, tenant_id, "owner"))
    try:
        cuenta = await negocio["crear_cuenta"]()
        await _comentario_con_todo(negocio, cuenta, recibido=AHORA - timedelta(days=1))
        await execute(
            "INSERT INTO tiktok_entregas (tenant_id, cuenta_id, delivery_id, recibida_en) VALUES ($1, $2, $3, $4)",
            tenant_id, cuenta["id"], uuid4(), AHORA,
        )
        await execute(
            "INSERT INTO tiktok_401_eventos (tenant_id, cuenta_id, creado_en) VALUES ($1, $2, $3)", tenant_id, cuenta["id"], AHORA
        )
        await execute("INSERT INTO tiktok_borrados (tenant_id, conteos, creado_en) VALUES ($1, '{}'::jsonb, $2)", tenant_id, AHORA)
        await execute("INSERT INTO tiktok_agente_cambios (tenant_id, valor, creado_en) VALUES ($1, true, $2)", tenant_id, AHORA)
        await tiktok_datos.aplicar_retencion(AHORA)
    finally:
        await _desmontar_negocio_tiktok(negocio)
    for tabla in TABLAS:
        assert await _n(tabla, tenant_id) == 0, tabla
