"""
Borrado de los datos de TikTok a petición (spec 002, T3: RF-32), con dos negocios.

Cada test siembra solo filas propias y las borra al terminar (los fixtures borran
los negocios; aquí además se limpian los `plan_limit_events`, que no cuelgan del
negocio en cascada).
"""

import json
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from session import execute, fetch_all, fetch_one, fetch_value

pytestmark = pytest.mark.usefixtures("tiktok_habilitado", "cliente_tiktok")

TABLAS_BORRADAS = (
    "tiktok_comentarios",
    "tiktok_respuestas",
    "tiktok_decisiones",
    "tiktok_entregas",
    "tiktok_videos",
    "tiktok_sesiones",
)


async def _sembrar(negocio, *, estado_cuenta="desconectada"):
    """Una cuenta (por defecto inactiva) con datos de todas las tablas que borra RF-32 y de las que no."""
    tenant_id = negocio["tenant_id"]
    ahora = datetime.now(timezone.utc)
    cuenta = await negocio["crear_cuenta"](estado=estado_cuenta)
    cuenta_id = cuenta["id"]
    await execute(
        "INSERT INTO tiktok_videos (tenant_id, cuenta_id, video_id, titulo, visto_en) VALUES ($1,$2,'v1','t',$3)",
        tenant_id, cuenta_id, ahora,
    )
    comentario = await fetch_value(
        """
        INSERT INTO tiktok_comentarios (tenant_id, cuenta_id, video_id, comment_id, texto,
                                        creado_tiktok, recibido_en, oculto_local)
        VALUES ($1,$2,'v1','c1','hola de un tercero',$3,$3,true) RETURNING id
        """,
        tenant_id, cuenta_id, ahora,
    )
    await execute(
        """
        INSERT INTO tiktok_respuestas (tenant_id, cuenta_id, comentario_id, reply_comment_id, texto, origen, creada_en)
        VALUES ($1,$2,$3,'r1','gracias','agente',$4)
        """,
        tenant_id, cuenta_id, comentario, ahora,
    )
    await execute(
        """
        INSERT INTO tiktok_decisiones (tenant_id, cuenta_id, comentario_id, video_id, comment_id,
                                       estado, creada_en, actualizada_en)
        VALUES ($1,$2,$3,'v1','c1','pendiente',$4,$4)
        """,
        tenant_id, cuenta_id, comentario, ahora,
    )
    await execute(
        "INSERT INTO tiktok_entregas (tenant_id, cuenta_id, delivery_id, recibida_en) VALUES ($1,$2,$3,$4)",
        tenant_id, cuenta_id, uuid4(), ahora,
    )
    await execute(
        "INSERT INTO tiktok_sesiones (tenant_id, state, estado, creada_en, expira_en) VALUES ($1,$2,'completada',$3,$3)",
        tenant_id, f"state-{uuid4()}", ahora,
    )
    # Lo que se conserva.
    await execute(
        "INSERT INTO tiktok_agente_cambios (tenant_id, cuenta_id, portal_user_id, valor, creado_en) VALUES ($1,$2,$3,true,$4)",
        tenant_id, cuenta_id, negocio["usuario_id"], ahora,
    )
    await execute(
        """
        INSERT INTO alertas (tenant_id, tipo, titulo, mensaje, datos)
        VALUES ($1, 'tiktok_cuenta_atencion', 'Atención', 'Revisa tu cuenta de TikTok', $2::jsonb)
        """,
        tenant_id, json.dumps({"cuenta_id": str(cuenta_id), "motivo": "fallas_sostenidas"}),
    )
    await execute(
        "INSERT INTO plan_limit_events (tenant_id, canal, mensaje_id) VALUES ($1, 'tiktok', 'c1')", tenant_id
    )
    await execute(
        """
        INSERT INTO credit_transactions (tenant_id, tipo, cantidad, concepto)
        VALUES ($1, 'gasto', -1, 'tiktok_comentario')
        """,
        tenant_id,
    )
    await execute(
        """
        INSERT INTO tenant_token_usage (tenant_id, origen, modelo, tokens_entrada, tokens_salida, idempotency_key)
        VALUES ($1, 'agente', 'modelo-x', 10, 5, $2)
        """,
        tenant_id, f"tiktok:{tenant_id}:c1:agente",
    )
    return cuenta


async def _conteos(tenant_id):
    return {t: await fetch_value(f"SELECT count(*) FROM {t} WHERE tenant_id = $1", tenant_id) for t in TABLAS_BORRADAS}


async def _conservado(tenant_id):
    return {
        "cuentas": await fetch_value("SELECT count(*) FROM tiktok_cuentas WHERE tenant_id = $1", tenant_id),
        "cambios": await fetch_value("SELECT count(*) FROM tiktok_agente_cambios WHERE tenant_id = $1", tenant_id),
        "alertas": await fetch_value(
            "SELECT count(*) FROM alertas WHERE tenant_id = $1 AND tipo = 'tiktok_cuenta_atencion'", tenant_id
        ),
        "limites": await fetch_value(
            "SELECT count(*) FROM plan_limit_events WHERE tenant_id = $1 AND canal = 'tiktok'", tenant_id
        ),
        "creditos": await fetch_value(
            "SELECT count(*) FROM credit_transactions WHERE tenant_id = $1 AND concepto = 'tiktok_comentario'", tenant_id
        ),
        "consumo": await fetch_value("SELECT count(*) FROM tenant_token_usage WHERE tenant_id = $1", tenant_id),
    }


@pytest.fixture(autouse=True)
async def _limpiar_limites(db, negocio_tiktok, segundo_negocio_tiktok):
    yield
    for negocio in (negocio_tiktok, segundo_negocio_tiktok):
        await execute("DELETE FROM plan_limit_events WHERE tenant_id = $1", negocio["tenant_id"])


async def test_borra_lo_de_terceros_y_conserva_la_contabilidad(http_client, negocio_tiktok):
    await _sembrar(negocio_tiktok)
    antes = await _conservado(negocio_tiktok["tenant_id"])
    assert all(v == 1 for v in (await _conteos(negocio_tiktok["tenant_id"])).values())

    r = await http_client.request("DELETE", "/api/tiktok/datos", headers=negocio_tiktok["headers"])
    assert r.status_code == 200, r.text
    assert r.json()["borrado"] is True
    assert all(v == 0 for v in (await _conteos(negocio_tiktok["tenant_id"])).values())
    # Quedan: cuentas inactivas, bitácora del interruptor, alertas, límites, créditos y consumo.
    assert await _conservado(negocio_tiktok["tenant_id"]) == antes
    cuenta = await fetch_one(
        "SELECT estado, account_id, nombre_visible FROM tiktok_cuentas WHERE tenant_id = $1",
        negocio_tiktok["tenant_id"],
    )
    assert cuenta["estado"] == "desconectada" and cuenta["account_id"]


async def test_deja_constancia_solo_con_conteos(http_client, negocio_tiktok):
    await _sembrar(negocio_tiktok)
    antes = datetime.now(timezone.utc)
    await http_client.request("DELETE", "/api/tiktok/datos", headers=negocio_tiktok["headers"])
    filas = await fetch_all("SELECT * FROM tiktok_borrados WHERE tenant_id = $1", negocio_tiktok["tenant_id"])
    assert len(filas) == 1
    fila = filas[0]
    assert fila["portal_user_id"] == negocio_tiktok["usuario_id"]
    assert fila["creado_en"] >= antes.replace(microsecond=0)
    conteos = json.loads(fila["conteos"]) if isinstance(fila["conteos"], str) else dict(fila["conteos"])
    assert conteos == {
        "comentarios": 1, "respuestas": 1, "decisiones": 1, "entregas": 1, "videos": 1, "sesiones": 1,
    }
    assert "hola de un tercero" not in str(dict(fila))


async def test_con_cuenta_activa_es_409_y_no_borra_nada(http_client, negocio_tiktok):
    await _sembrar(negocio_tiktok, estado_cuenta="activa")
    antes = await _conteos(negocio_tiktok["tenant_id"])
    r = await http_client.request("DELETE", "/api/tiktok/datos", headers=negocio_tiktok["headers"])
    assert r.status_code == 409
    assert r.json()["detail"]["codigo"] == "tiktok_cuenta_activa"
    assert await _conteos(negocio_tiktok["tenant_id"]) == antes
    assert await fetch_value("SELECT count(*) FROM tiktok_borrados WHERE tenant_id = $1", negocio_tiktok["tenant_id"]) == 0


async def test_repetir_sin_datos_es_200_sin_efecto_y_sin_nueva_constancia(http_client, negocio_tiktok):
    await _sembrar(negocio_tiktok)
    await http_client.request("DELETE", "/api/tiktok/datos", headers=negocio_tiktok["headers"])
    r = await http_client.request("DELETE", "/api/tiktok/datos", headers=negocio_tiktok["headers"])
    assert r.status_code == 200
    assert r.json()["borrado"] is False
    assert await fetch_value("SELECT count(*) FROM tiktok_borrados WHERE tenant_id = $1", negocio_tiktok["tenant_id"]) == 1


async def test_sin_ninguna_cuenta_ni_datos_tambien_es_200(http_client, negocio_tiktok):
    r = await http_client.request("DELETE", "/api/tiktok/datos", headers=negocio_tiktok["headers"])
    assert r.status_code == 200
    assert r.json()["borrado"] is False


async def test_no_exige_familia_ni_canal(http_client, negocio_tiktok, monkeypatch):
    from config import settings

    await _sembrar(negocio_tiktok)
    await negocio_tiktok["quitar_familia"]()
    monkeypatch.setattr(settings, "TIKTOK_CANAL_HABILITADO", False)
    r = await http_client.request("DELETE", "/api/tiktok/datos", headers=negocio_tiktok["headers"])
    assert r.status_code == 200
    assert all(v == 0 for v in (await _conteos(negocio_tiktok["tenant_id"])).values())


@pytest.mark.parametrize("rol", ["member", "vendedor", "proveedor"])
async def test_solo_owner_o_superadmin(rol, http_client, negocio_tiktok):
    await _sembrar(negocio_tiktok)
    cabeceras, _ = await negocio_tiktok["cabeceras_de"](rol)
    r = await http_client.request("DELETE", "/api/tiktok/datos", headers=cabeceras)
    assert r.status_code == 403
    assert all(v == 1 for v in (await _conteos(negocio_tiktok["tenant_id"])).values())


async def test_superadmin_puede_borrar(http_client, negocio_tiktok):
    await _sembrar(negocio_tiktok)
    cabeceras, _ = await negocio_tiktok["cabeceras_de"]("superadmin")
    r = await http_client.request("DELETE", "/api/tiktok/datos", headers=cabeceras)
    assert r.status_code == 200


async def test_con_dos_negocios_no_toca_los_datos_del_otro(http_client, negocio_tiktok, segundo_negocio_tiktok):
    await _sembrar(negocio_tiktok)
    await _sembrar(segundo_negocio_tiktok)
    otro_antes = (await _conteos(segundo_negocio_tiktok["tenant_id"]), await _conservado(segundo_negocio_tiktok["tenant_id"]))
    r = await http_client.request("DELETE", "/api/tiktok/datos", headers=negocio_tiktok["headers"])
    assert r.status_code == 200
    assert all(v == 0 for v in (await _conteos(negocio_tiktok["tenant_id"])).values())
    otro_despues = (await _conteos(segundo_negocio_tiktok["tenant_id"]), await _conservado(segundo_negocio_tiktok["tenant_id"]))
    assert otro_despues == otro_antes
    assert await fetch_value(
        "SELECT count(*) FROM tiktok_borrados WHERE tenant_id = $1", segundo_negocio_tiktok["tenant_id"]
    ) == 0


async def test_una_cuenta_activa_del_otro_negocio_no_bloquea_el_borrado(
    http_client, negocio_tiktok, segundo_negocio_tiktok
):
    await _sembrar(negocio_tiktok)
    await _sembrar(segundo_negocio_tiktok, estado_cuenta="activa")
    r = await http_client.request("DELETE", "/api/tiktok/datos", headers=negocio_tiktok["headers"])
    assert r.status_code == 200
    assert all(v == 1 for v in (await _conteos(segundo_negocio_tiktok["tenant_id"])).values())


async def test_con_la_familia_perdida_y_la_cuenta_reemplazada_igual_borra(http_client, negocio_tiktok):
    await _sembrar(negocio_tiktok, estado_cuenta="reemplazada")
    await negocio_tiktok["quitar_familia"]()
    r = await http_client.request("DELETE", "/api/tiktok/datos", headers=negocio_tiktok["headers"])
    assert r.status_code == 200
    assert r.json()["borrado"] is True
