"""
Spec 002 (canal TikTok), T1: migración sql/85_tiktok.sql.

Las pruebas estructurales leen el .sql sin base de datos; las demás aplican el
archivo a la BD de pruebas (dos veces: debe ser idempotente) y comprueban
esquema, cascada por negocio, índices únicos parciales y CHECK.
"""

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest

from session import conexion, execute, fetch_all, fetch_one, fetch_value

DIR_SQL = Path(__file__).resolve().parent.parent / "sql"
ARCHIVO = DIR_SQL / "85_tiktok.sql"

TABLAS_NUEVAS = {
    "tiktok_cuentas", "tiktok_sesiones", "tiktok_videos", "tiktok_comentarios",
    "tiktok_respuestas", "tiktok_decisiones", "tiktok_entregas",
    "tiktok_agente_cambios", "tiktok_borrados", "tiktok_401_eventos",
    "tiktok_plataforma_estado",
}

# Lista vigente de sql/80 (26 tipos), copiada tal cual, + el tipo nuevo.
TIPOS_SQL_80 = [
    "nuevo_lead", "cambio_etapa", "sin_actividad", "cuota_excedida", "cierre",
    "reserva_creada", "reserva_cancelada", "conversacion_transferida",
    "perfil_incompleto", "agenda_reprogramada", "solicitud_escritura",
    "conversacion_asignada", "asignacion_fallida", "mensaje_conversacion_asignada",
    "conversacion_tomada", "conversacion_liberada", "conversacion_devuelta_ia",
    "lead_asignado", "aviso_cita_no_enviado", "numeros_pausados",
    "numeros_recortados", "numero_configuracion_incompleta",
    "avisos_cita_oferta_rechazada", "avisos_cita_plantilla_inutilizable",
    "db_externa_error", "limite_llamadas_ia",
]

FAMILIAS_SQL_82 = [
    "calendario", "sql_lectura", "http", "google_sheets", "google_docs",
    "db_externa", "multimedia", "archivos", "cotizaciones",
]


def _sin_comentarios(sql: str) -> str:
    # Quita comentarios de línea y de bloque.
    sql = re.sub(r"/\*.*?\*/", "", sql, flags=re.S)
    return "\n".join(l.split("--")[0] for l in sql.splitlines())


def _sql() -> str:
    return ARCHIVO.read_text(encoding="utf-8")


def _literales_de_check(sql: str, nombre: str) -> list[str]:
    bloque = _sin_comentarios(sql)
    bloque = bloque[bloque.rindex(f"ADD CONSTRAINT {nombre}"):]
    bloque = bloque[: bloque.index(";")]
    return re.findall(r"'([a-z_]+)'", bloque)


# ------------------------------------------------------------
# (a) texto del SQL
# ------------------------------------------------------------
def test_el_archivo_existe_y_es_el_unico_85() -> None:
    assert ARCHIVO.is_file()
    assert len(list(DIR_SQL.glob("85_*.sql"))) == 1


def test_el_sql_es_idempotente() -> None:
    sql = _sin_comentarios(_sql())
    assert not re.search(r"CREATE\s+TABLE\s+(?!IF NOT EXISTS)", sql, re.I)
    assert not re.search(r"CREATE\s+(UNIQUE\s+)?INDEX\s+(?!IF NOT EXISTS)", sql, re.I)
    assert not re.search(r"DROP\s+CONSTRAINT\s+(?!IF EXISTS)", sql, re.I)
    assert "DROP CONSTRAINT IF EXISTS alertas_tipo_check" in sql
    assert "DROP CONSTRAINT IF EXISTS plan_herramientas_familia_check" in sql
    # No toca datos existentes (ON DELETE CASCADE de las FK no cuenta).
    assert not re.search(r"\b(DELETE\s+FROM|TRUNCATE|UPDATE\s+\w+\s+SET)\b", sql, re.I)


def test_el_sql_crea_exactamente_las_tablas_del_plan() -> None:
    nombres = set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", _sin_comentarios(_sql())))
    assert nombres == TABLAS_NUEVAS


# ------------------------------------------------------------
# (i) aplicar_sql.TABLAS
# ------------------------------------------------------------
def test_cada_tabla_nueva_esta_en_aplicar_sql() -> None:
    import aplicar_sql

    registradas = {t: origen for t, origen in aplicar_sql.TABLAS}
    for tabla in TABLAS_NUEVAS:
        assert registradas.get(tabla) == "portal", tabla


# ------------------------------------------------------------
# (b) aplicar dos veces
# ------------------------------------------------------------
async def _aplicar() -> None:
    async with conexion() as conn:
        async with conn.transaction():
            await conn.execute(_sql())


async def test_se_aplica_dos_veces_sin_error(db) -> None:
    await _aplicar()
    await _aplicar()
    existentes = {
        f["tablename"]
        for f in await fetch_all("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    }
    assert TABLAS_NUEVAS <= existentes
    # La fila única del estado global no se duplica.
    assert await fetch_value("SELECT COUNT(*) FROM tiktok_plataforma_estado") == 1


# ------------------------------------------------------------
# (c) cascada por negocio
# ------------------------------------------------------------
async def test_las_tablas_con_tenant_cuelgan_de_tenants_en_cascada(db) -> None:
    await _aplicar()
    filas = await fetch_all(
        """
        SELECT c.conrelid::regclass::text AS tabla
        FROM pg_constraint c
        JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
        WHERE c.contype = 'f' AND c.confrelid = 'tenants'::regclass
          AND c.confdeltype = 'c' AND a.attname = 'tenant_id'
          AND c.conrelid::regclass::text LIKE 'tiktok\\_%'
        """
    )
    con_cascada = {f["tabla"] for f in filas}
    assert con_cascada == TABLAS_NUEVAS - {"tiktok_plataforma_estado"}


async def test_borrar_un_negocio_no_deja_filas_en_ninguna_tabla(db) -> None:
    await _aplicar()
    ahora = datetime.now(timezone.utc)
    tenant = uuid4()
    cuenta, comentario = uuid4(), uuid4()
    await execute("INSERT INTO tenants (id, name) VALUES ($1, 'Test TikTok')", tenant)
    try:
        await execute(
            "INSERT INTO tiktok_cuentas (id, tenant_id, account_id, vinculada_en) VALUES ($1,$2,$3,$4)",
            cuenta, tenant, f"acc-{uuid4()}", ahora,
        )
        await execute(
            "INSERT INTO tiktok_sesiones (tenant_id, state, creada_en, expira_en) VALUES ($1,$2,$3,$4)",
            tenant, f"st-{uuid4()}", ahora, ahora + timedelta(minutes=15),
        )
        await execute(
            "INSERT INTO tiktok_videos (tenant_id, cuenta_id, video_id, visto_en) VALUES ($1,$2,'v1',$3)",
            tenant, cuenta, ahora,
        )
        await execute(
            """INSERT INTO tiktok_comentarios (id, tenant_id, cuenta_id, video_id, comment_id, creado_tiktok, recibido_en)
               VALUES ($1,$2,$3,'v1','c1',$4,$4)""",
            comentario, tenant, cuenta, ahora,
        )
        await execute(
            """INSERT INTO tiktok_respuestas (tenant_id, cuenta_id, comentario_id, reply_comment_id, texto, origen, creada_en)
               VALUES ($1,$2,$3,'r1','hola','agente',$4)""",
            tenant, cuenta, comentario, ahora,
        )
        await execute(
            """INSERT INTO tiktok_decisiones (tenant_id, cuenta_id, comentario_id, video_id, comment_id, creada_en, actualizada_en)
               VALUES ($1,$2,$3,'v1','c1',$4,$4)""",
            tenant, cuenta, comentario, ahora,
        )
        await execute(
            "INSERT INTO tiktok_entregas (tenant_id, cuenta_id, delivery_id, recibida_en) VALUES ($1,$2,$3,$4)",
            tenant, cuenta, uuid4(), ahora,
        )
        await execute(
            "INSERT INTO tiktok_agente_cambios (tenant_id, cuenta_id, valor, creado_en) VALUES ($1,$2,true,$3)",
            tenant, cuenta, ahora,
        )
        await execute(
            "INSERT INTO tiktok_borrados (tenant_id, conteos, creado_en) VALUES ($1,'{}'::jsonb,$2)",
            tenant, ahora,
        )
        await execute(
            "INSERT INTO tiktok_401_eventos (tenant_id, cuenta_id, creado_en) VALUES ($1,$2,$3)",
            tenant, cuenta, ahora,
        )
    finally:
        await execute("DELETE FROM tenants WHERE id = $1", tenant)
    for tabla in sorted(TABLAS_NUEVAS - {"tiktok_plataforma_estado"}):
        restantes = await fetch_value(f"SELECT COUNT(*) FROM {tabla} WHERE tenant_id = $1", tenant)
        assert restantes == 0, tabla


# ------------------------------------------------------------
# (d) índices únicos parciales de cuenta
# ------------------------------------------------------------
async def test_indices_unicos_de_cuenta_activa(db) -> None:
    await _aplicar()
    ahora = datetime.now(timezone.utc)
    t1, t2 = uuid4(), uuid4()
    acc = f"acc-{uuid4()}"
    await execute("INSERT INTO tenants (id, name) VALUES ($1,'T1'), ($2,'T2')", t1, t2)
    try:
        insertar = (
            "INSERT INTO tiktok_cuentas (tenant_id, account_id, estado, vinculada_en) VALUES ($1,$2,$3,$4)"
        )
        await execute(insertar, t1, acc, "activa", ahora)
        # Mismo account_id activo en otro negocio: rechazado (RF-5 CA4).
        with pytest.raises(asyncpg.UniqueViolationError):
            await execute(insertar, t2, acc, "activa", ahora)
        # Otra cuenta activa en el mismo negocio: rechazado (RF-5 CA5).
        with pytest.raises(asyncpg.UniqueViolationError):
            await execute(insertar, t1, f"acc-{uuid4()}", "activa", ahora)
        # Una desconectada junto a la activa: permitida.
        await execute(insertar, t1, acc, "desconectada", ahora)
        await execute(insertar, t1, f"acc-{uuid4()}", "reemplazada", ahora)
    finally:
        await execute("DELETE FROM tenants WHERE id = ANY($1::uuid[])", [t1, t2])


async def test_motivo_de_atencion_exige_cuenta_activa(db) -> None:
    await _aplicar()
    t = uuid4()
    await execute("INSERT INTO tenants (id, name) VALUES ($1,'T')", t)
    try:
        with pytest.raises(asyncpg.CheckViolationError):
            await execute(
                """INSERT INTO tiktok_cuentas (tenant_id, account_id, estado, atencion_motivo, vinculada_en)
                   VALUES ($1,'x','desconectada','fallas_sostenidas',$2)""",
                t, datetime.now(timezone.utc),
            )
    finally:
        await execute("DELETE FROM tenants WHERE id = $1", t)


# ------------------------------------------------------------
# (e) CHECK de tiktok_decisiones
# ------------------------------------------------------------
async def test_check_de_decisiones(db) -> None:
    await _aplicar()
    ahora = datetime.now(timezone.utc)
    t, cuenta, com = uuid4(), uuid4(), uuid4()
    await execute("INSERT INTO tenants (id, name) VALUES ($1,'T')", t)
    try:
        await execute(
            "INSERT INTO tiktok_cuentas (id, tenant_id, account_id, vinculada_en) VALUES ($1,$2,'a',$3)",
            cuenta, t, ahora,
        )
        await execute(
            """INSERT INTO tiktok_comentarios (id, tenant_id, cuenta_id, video_id, comment_id, creado_tiktok, recibido_en)
               VALUES ($1,$2,$3,'v','c',$4,$4)""",
            com, t, cuenta, ahora,
        )

        async def insertar(comment_id: str, estado: str, motivo: str | None = None, **extra) -> None:
            columnas = ["tenant_id", "cuenta_id", "comentario_id", "video_id", "comment_id",
                        "creada_en", "actualizada_en", "estado", "motivo"]
            valores = [t, cuenta, com, "v", comment_id, ahora, ahora, estado, motivo]
            for k, v in extra.items():
                columnas.append(k)
                valores.append(v)
            marcas = ", ".join(f"${i + 1}" for i in range(len(valores)))
            await execute(
                f"INSERT INTO tiktok_decisiones ({', '.join(columnas)}) VALUES ({marcas})", *valores
            )

        # omitido sin motivo
        with pytest.raises(asyncpg.CheckViolationError):
            await insertar("c1", "omitido", None)
        # omitido con motivo de fallo
        with pytest.raises(asyncpg.CheckViolationError):
            await insertar("c2", "omitido", "error_modelo")
        # fallido con motivo de omisión
        with pytest.raises(asyncpg.CheckViolationError):
            await insertar("c3", "fallido", "sin_creditos")
        # pendiente con motivo
        with pytest.raises(asyncpg.CheckViolationError):
            await insertar("c4", "pendiente", "sin_creditos")
        # cobrada sin texto
        with pytest.raises(asyncpg.CheckViolationError):
            await insertar("c5", "cobrada", None, cobrada_en=ahora)
        # tres intentos de publicación
        with pytest.raises(asyncpg.CheckViolationError):
            await insertar("c6", "pendiente", None, intentos_publicacion=3)
        # los válidos entran
        await insertar("v1", "omitido", "sin_creditos")
        await insertar("v2", "fallido", "error_modelo")
        await insertar("v3", "cobrada", None, texto_generado="hola", cobrada_en=ahora)
        await insertar("v4", "pendiente", None, intentos_publicacion=2)
        # misma (tenant, comment_id): rechazado
        with pytest.raises(asyncpg.UniqueViolationError):
            await insertar("v1", "pendiente", None)
    finally:
        await execute("DELETE FROM tenants WHERE id = $1", t)


async def test_ids_de_tiktok_de_mas_de_64_caracteres_se_rechazan(db) -> None:
    await _aplicar()
    t = uuid4()
    await execute("INSERT INTO tenants (id, name) VALUES ($1,'T')", t)
    try:
        with pytest.raises(asyncpg.CheckViolationError):
            await execute(
                "INSERT INTO tiktok_cuentas (tenant_id, account_id, vinculada_en) VALUES ($1,$2,$3)",
                t, "x" * 65, datetime.now(timezone.utc),
            )
    finally:
        await execute("DELETE FROM tenants WHERE id = $1", t)


# ------------------------------------------------------------
# (f) RF-30 CA3: sin avatar, portada, token ni credencial
# ------------------------------------------------------------
async def test_ninguna_columna_guarda_datos_prohibidos(db) -> None:
    await _aplicar()
    filas = await fetch_all(
        """
        SELECT table_name, column_name FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name LIKE 'tiktok\\_%'
        """
    )
    assert filas
    prohibido = re.compile(r"avatar|portada|cover|token|secret|password|credencial", re.I)
    malas = [(f["table_name"], f["column_name"]) for f in filas if prohibido.search(f["column_name"])]
    assert malas == []


# ------------------------------------------------------------
# (g) alertas_tipo_check
# ------------------------------------------------------------
def test_la_lista_de_alertas_es_la_de_sql_80_mas_el_tipo_nuevo() -> None:
    tipos = _literales_de_check(_sql(), "alertas_tipo_check")
    assert tipos == TIPOS_SQL_80 + ["tiktok_cuenta_atencion"]
    assert len(tipos) == 27 and len(set(tipos)) == 27


async def test_alertas_tipo_check_en_bd_coincide_con_tipoalerta(db) -> None:
    from schemas import TipoAlerta

    await _aplicar()
    definicion = await fetch_value(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'alertas_tipo_check'"
    )
    en_bd = set(re.findall(r"'([a-z_]+)'", definicion))
    assert en_bd == set(TIPOS_SQL_80) | {"tiktok_cuenta_atencion"}
    # sql/85 es la última lista que este test reaplica; los tipos de migraciones posteriores (87) se descuentan.
    assert en_bd == {t.value for t in TipoAlerta} - {"formularios_cupo"}


# ------------------------------------------------------------
# (h) plan_herramientas_familia_check
# ------------------------------------------------------------
def test_la_lista_de_familias_es_la_de_sql_82_mas_tiktok() -> None:
    assert _literales_de_check(_sql(), "plan_herramientas_familia_check") == FAMILIAS_SQL_82 + ["tiktok"]


async def test_familia_check_en_bd(db) -> None:
    await _aplicar()
    definicion = await fetch_value(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'plan_herramientas_familia_check'"
    )
    assert set(re.findall(r"'([a-z_]+)'", definicion)) == set(FAMILIAS_SQL_82) | {"tiktok"}


# ------------------------------------------------------------
# (j) índice de plataforma en gerencia_alertas
# ------------------------------------------------------------
async def test_gerencia_alertas_deduplica_las_de_plataforma(db) -> None:
    await _aplicar()
    tipo = f"test_tiktok_{uuid4().hex[:8]}"
    try:
        insertar = """
            INSERT INTO gerencia_alertas (tipo, tenant_id, titulo) VALUES ($1, NULL, 't')
            ON CONFLICT DO NOTHING
        """
        assert await execute(insertar, tipo) == "INSERT 0 1"
        assert await execute(insertar, tipo) == "INSERT 0 0"
        assert await fetch_value("SELECT COUNT(*) FROM gerencia_alertas WHERE tipo = $1", tipo) == 1
        # Cerrada la abierta, otra puede abrirse.
        await execute("UPDATE gerencia_alertas SET revisada_en = NOW() WHERE tipo = $1", tipo)
        assert await execute(insertar, tipo) == "INSERT 0 1"
    finally:
        await execute("DELETE FROM gerencia_alertas WHERE tipo = $1", tipo)
