"""
Videos, comentarios, responder, ocultar y mostrar de TikTok (spec 002, T5):
RF-12 a RF-16, RF-17 (CA6, CA7), RF-30 CA9, NF1, NF2, NF6, NF7, NF17 CA2 y CA5.

HTTP real contra `app` y BD real; el proveedor es `ClienteTikTokFalso` (sin red).
Un parche global hace fallar cualquier descarga HTTP saliente: nada de lo que
devuelve el proveedor (portada, enlace, avatar) se descarga jamás (NF6).
"""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

import realtime
from config import settings
from services.tiktok_cliente import (
    ComentarioProv,
    PaginaComentarios,
    PaginaVideos,
    RespuestaPublicada,
    VideoProv,
)
from services.tiktok_reglas import (
    ENDPOINT_COMENTARIOS,
    ENDPOINT_MODERAR,
    ENDPOINT_RESPONDER,
    ENDPOINT_RESPUESTAS,
    ENDPOINT_VIDEOS,
)
from session import execute, fetch_all, fetch_one, fetch_value

pytestmark = pytest.mark.usefixtures("tiktok_habilitado")

BASE = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
RAIZ = Path(__file__).resolve().parent.parent


def _t(minutos: int) -> datetime:
    return BASE + timedelta(minutes=minutos)


def _epoch(minutos: int) -> int:
    return int(_t(minutos).timestamp())


# ------------------------------------------------------------ fixtures
@pytest.fixture(autouse=True)
def _sin_descargas(monkeypatch):
    """NF6: ninguna petición HTTP saliente (el doble del proveedor no usa la red)."""

    async def prohibido(self, *a, **k):
        raise AssertionError("El servidor no debe descargar ninguna URL")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", prohibido)


@pytest.fixture(autouse=True)
def _sin_alertas(monkeypatch):
    async def nada(*a, **k):
        return None

    monkeypatch.setattr(realtime, "broadcast_alerta", nada)


@pytest.fixture
async def n(negocio_tiktok, cliente_tiktok):
    """Negocio con familia, cuenta activa y el doble instalado."""
    cuenta = await negocio_tiktok["crear_cuenta"]()
    return SimpleNamespace(
        tenant_id=negocio_tiktok["tenant_id"],
        usuario_id=negocio_tiktok["usuario_id"],
        headers=negocio_tiktok["headers"],
        cuenta=cuenta,
        cuenta_id=cuenta["id"],
        account_id=cuenta["account_id"],
        cliente=cliente_tiktok,
        neg=negocio_tiktok,
    )


@pytest.fixture
async def otro(segundo_negocio_tiktok):
    cuenta = await segundo_negocio_tiktok["crear_cuenta"]()
    return SimpleNamespace(
        tenant_id=segundo_negocio_tiktok["tenant_id"],
        usuario_id=segundo_negocio_tiktok["usuario_id"],
        headers=segundo_negocio_tiktok["headers"],
        cuenta=cuenta,
        cuenta_id=cuenta["id"],
        account_id=cuenta["account_id"],
    )


async def _video(x, video_id="v1", titulo="Mi video"):
    await execute(
        "INSERT INTO tiktok_videos (tenant_id, cuenta_id, video_id, titulo, visto_en) VALUES ($1,$2,$3,$4,$5) "
        "ON CONFLICT DO NOTHING",
        x.tenant_id, x.cuenta_id, video_id, titulo, BASE,
    )


async def _comentario(
    x, comment_id, *, video_id="v1", parent=None, texto="hola", min=0, like=None, reply=None,
    status=None, oculto_local=None, autor="Original",
):
    await _video(x, video_id)
    fila = await fetch_one(
        """
        INSERT INTO tiktok_comentarios (tenant_id, cuenta_id, video_id, comment_id, parent_comment_id,
            texto, creado_tiktok, recibido_en, autor_nombre, like_count, reply_count, status_proveedor,
            oculto_local, moderado_por, moderado_en)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$7,$8,$9,$10,$11,$12,$13,$14)
        RETURNING id
        """,
        x.tenant_id, x.cuenta_id, video_id, comment_id, parent, texto, _t(min), autor, like, reply,
        status, oculto_local,
        x.usuario_id if oculto_local is not None else None,
        BASE if oculto_local is not None else None,
    )
    return fila["id"]


async def _respuesta(x, comentario_id, reply_id, origen="equipo", min=100):
    await execute(
        """
        INSERT INTO tiktok_respuestas (tenant_id, cuenta_id, comentario_id, reply_comment_id, texto,
            origen, portal_user_id, creada_en)
        VALUES ($1,$2,$3,$4,'gracias',$5,$6,$7)
        """,
        x.tenant_id, x.cuenta_id, comentario_id, reply_id, origen,
        x.usuario_id if origen == "equipo" else None, _t(min),
    )


async def _decision(x, comentario_id, comment_id, video_id="v1"):
    await execute(
        """
        INSERT INTO tiktok_decisiones (tenant_id, cuenta_id, comentario_id, video_id, comment_id,
            estado, motivo, creada_en, actualizada_en)
        VALUES ($1,$2,$3,$4,$5,'omitido','agente_apagado',$6,$6)
        """,
        x.tenant_id, x.cuenta_id, comentario_id, video_id, comment_id, BASE,
    )


def _prov(id, *, texto="t", min=0, like=None, reply=None, status="PUBLIC", nombre="Ana", replies=()):
    return ComentarioProv(
        id=id, video_id="v1", text=texto, create_time=_epoch(min), like_count=like,
        reply_count=reply, status=status, open_id="o-" + id, display_name=nombre, replies=list(replies),
    )


def _pagina(comentarios, cursor=None, has_more=False):
    return PaginaComentarios(list(comentarios), cursor, has_more)


async def _hilo(http_client, x, video_id="v1", cursor=None):
    ruta = f"/api/tiktok/videos/{video_id}/comentarios"
    if cursor:
        ruta += f"?cursor={cursor}"
    return await http_client.get(ruta, headers=x.headers)


def _ids(respuesta):
    return [c["comment_id"] for c in respuesta.json()["comentarios"]]


# ============================================================ 1. videos
async def test_videos_sin_cuenta_409(http_client, negocio_tiktok, cliente_tiktok):
    r = await http_client.get("/api/tiktok/videos", headers=negocio_tiktok["headers"])
    assert r.status_code == 409
    assert r.json()["detail"]["codigo"] == "tiktok_sin_cuenta"
    assert cliente_tiktok.llamadas == []


async def test_videos_una_pagina_con_cursor_de_c13(http_client, n):
    n.cliente.programar(
        "listar_videos",
        PaginaVideos([VideoProv("v1", "Uno", "https://t.tt/1", _epoch(5))], "sig", True),
    )
    r = await http_client.get("/api/tiktok/videos?cursor=ini", headers=n.headers)
    assert r.status_code == 200, r.text
    cuerpo = r.json()
    assert cuerpo["cursor"] == "sig" and cuerpo["has_more"] is True and cuerpo["desactualizado"] is False
    assert [v["video_id"] for v in cuerpo["videos"]] == ["v1"]
    (llamada,) = n.cliente.llamadas_de("listar_videos")
    assert llamada == {
        "cuenta": n.account_id, "max_count": settings.TIKTOK_VIDEOS_POR_PAGINA, "cursor": "ini",
    }


async def test_videos_portada_y_enlace_solo_https_y_nada_se_descarga(http_client, n):
    n.cliente.programar(
        "listar_videos",
        PaginaVideos(
            [
                VideoProv("v1", "Seguro", "https://t.tt/1", _epoch(1), "https://cdn.tt/c.jpg"),
                VideoProv("v2", "Inseguro", "http://t.tt/2", _epoch(2), "javascript:alert(1)"),
                VideoProv("v3", "Sin nada", None, None, None),
            ],
            None, False,
        ),
    )
    r = await http_client.get("/api/tiktok/videos", headers=n.headers)
    por_id = {v["video_id"]: v for v in r.json()["videos"]}
    assert por_id["v1"]["enlace_https"] == "https://t.tt/1"
    assert por_id["v1"]["portada_url"] == "https://cdn.tt/c.jpg"
    assert por_id["v2"]["enlace_https"] is None and por_id["v2"]["portada_url"] is None
    assert por_id["v3"]["enlace_https"] is None and por_id["v3"]["portada_url"] is None
    assert {m for m, _ in n.cliente.llamadas} == {"listar_videos"}  # el doble prohíbe lo demás


async def test_videos_cache_minima_sin_portada(http_client, n):
    n.cliente.programar(
        "listar_videos",
        PaginaVideos(
            [VideoProv("v1", "Titulo", "https://t.tt/1", _epoch(7), "https://cdn.tt/c.jpg"),
             VideoProv("v2", "Otro", "http://t.tt/2", None)],
            None, False,
        ),
    )
    await http_client.get("/api/tiktok/videos", headers=n.headers)
    filas = {f["video_id"]: f for f in await fetch_all("SELECT * FROM tiktok_videos WHERE cuenta_id = $1", n.cuenta_id)}
    assert filas["v1"]["titulo"] == "Titulo" and filas["v1"]["enlace"] == "https://t.tt/1"
    assert filas["v1"]["creado_tiktok"] == _t(7)
    assert filas["v2"]["enlace"] is None  # solo https
    assert not any("cover" in k or "portada" in k for k in filas["v1"].keys())
    # una segunda lectura actualiza, no duplica
    await http_client.get("/api/tiktok/videos", headers=n.headers)
    assert await fetch_value("SELECT count(*) FROM tiktok_videos WHERE cuenta_id = $1", n.cuenta_id) == 2


async def test_videos_contadores_recibidos_y_sin_responder(http_client, n):
    c1 = await _comentario(n, "c1", min=1)
    await _comentario(n, "c2", min=2)
    await _comentario(n, "c3", min=3)
    await _comentario(n, "r1", parent="c1", min=4)  # una respuesta no es un comentario por responder
    await _respuesta(n, c1, "mia-1")
    await _comentario(n, "d1", video_id="v2", min=5)
    n.cliente.programar(
        "listar_videos",
        PaginaVideos([VideoProv("v1", "A", None, None), VideoProv("v2", "B", None, None),
                      VideoProv("v3", "C", None, None)], None, False),
    )
    r = await http_client.get("/api/tiktok/videos", headers=n.headers)
    por_id = {v["video_id"]: v for v in r.json()["videos"]}
    assert (por_id["v1"]["total_recibidos"], por_id["v1"]["sin_responder"]) == (3, 2)
    assert (por_id["v2"]["total_recibidos"], por_id["v2"]["sin_responder"]) == (1, 1)
    assert (por_id["v3"]["total_recibidos"], por_id["v3"]["sin_responder"]) == (0, 0)


async def test_videos_contadores_no_mezclan_negocios(http_client, n, otro):
    await _comentario(otro, "x1", video_id="v1")
    n.cliente.programar("listar_videos", PaginaVideos([VideoProv("v1", "A", None, None)], None, False))
    r = await http_client.get("/api/tiktok/videos", headers=n.headers)
    assert r.json()["videos"][0]["total_recibidos"] == 0


async def test_videos_error_con_datos_guardados_es_200_desactualizado(http_client, n):
    await _video(n, "v1", "Guardado")
    n.cliente.fallar_con("listar_videos", "transitorio", 502, ENDPOINT_VIDEOS)
    r = await http_client.get("/api/tiktok/videos", headers=n.headers)
    assert r.status_code == 200, r.text
    cuerpo = r.json()
    assert cuerpo["desactualizado"] is True
    assert [v["video_id"] for v in cuerpo["videos"]] == ["v1"]
    assert cuerpo["videos"][0]["titulo"] == "Guardado"
    assert cuerpo["videos"][0]["portada_url"] is None


async def test_videos_error_sin_datos_es_error_en_espanol_nunca_500(http_client, n):
    n.cliente.fallar_con("listar_videos", "transitorio", 502, ENDPOINT_VIDEOS)
    r = await http_client.get("/api/tiktok/videos", headers=n.headers)
    assert r.status_code == 502
    assert r.json()["detail"]["mensaje"] == "TikTok no responde por ahora"


async def test_videos_cursor_rechazado_mensaje_generico(http_client, n):
    await _video(n, "v1")
    n.cliente.fallar_con("listar_videos", "solicitud", 400, ENDPOINT_VIDEOS)
    r = await http_client.get("/api/tiktok/videos?cursor=malo", headers=n.headers)
    assert r.status_code == 502
    assert r.json()["detail"]["mensaje"] == "TikTok no aceptó la solicitud"


# ============================================================ 2. hilo
async def test_hilo_video_desconocido_404_igual_que_inexistente(http_client, n, otro):
    await _video(otro, "v-ajeno")
    await _comentario(otro, "c-ajeno", video_id="v-ajeno")
    ajeno = await _hilo(http_client, n, "v-ajeno")
    inexistente = await _hilo(http_client, n, "v-no-existe")
    assert ajeno.status_code == inexistente.status_code == 404
    assert ajeno.json() == inexistente.json()
    assert n.cliente.llamadas == []


async def test_hilo_una_pagina_por_peticion_con_el_cursor_del_proveedor(http_client, n):
    await _video(n)
    n.cliente.programar("listar_comentarios", _pagina([_prov("c1", min=5)], "sig", True))
    r = await _hilo(http_client, n, cursor="pag2")
    assert r.status_code == 200, r.text
    assert r.json()["cursor"] == "sig" and r.json()["has_more"] is True
    assert n.cliente.llamadas_de("listar_comentarios") == [
        {"cuenta": n.account_id, "video_id": "v1", "cursor": "pag2"}
    ]
    assert r.json()["video_id"] == "v1"


async def test_hilo_fusion_inserta_y_actualiza_solo_los_campos_del_proveedor(http_client, n):
    cid = await _comentario(
        n, "c1", texto="viejo", min=1, like=1, reply=0, status=None, oculto_local=True, autor="Original",
    )
    await _respuesta(n, cid, "mia-1")
    await _decision(n, cid, "c1")
    n.cliente.programar(
        "listar_comentarios",
        _pagina([_prov("c1", texto="nuevo", min=99, like=9, reply=2, status="PUBLIC", nombre="Otro"),
                 _prov("c2", texto="recien", min=3, like=0, reply=0)]),
    )
    r = await _hilo(http_client, n)
    assert r.status_code == 200, r.text
    fila = await fetch_one("SELECT * FROM tiktok_comentarios WHERE id = $1", cid)
    assert (fila["texto"], fila["like_count"], fila["reply_count"], fila["status_proveedor"]) == (
        "nuevo", 9, 2, "PUBLIC",
    )
    # nada de lo propio ni lo inmutable se pisa
    assert fila["oculto_local"] is True and fila["moderado_por"] == n.usuario_id
    assert fila["autor_nombre"] == "Original" and fila["creado_tiktok"] == _t(1)
    assert await fetch_value("SELECT count(*) FROM tiktok_respuestas WHERE comentario_id = $1", cid) == 1
    assert await fetch_value("SELECT count(*) FROM tiktok_decisiones WHERE comentario_id = $1", cid) == 1
    nuevo = await fetch_one("SELECT * FROM tiktok_comentarios WHERE comment_id = 'c2'")
    assert nuevo["autor_nombre"] == "Ana" and nuevo["creado_tiktok"] == _t(3) and nuevo["oculto_local"] is None
    por_id = {c["comment_id"]: c for c in r.json()["comentarios"]}
    assert por_id["c1"]["oculto"] is True and por_id["c1"]["respondido_por"] == "equipo"
    assert por_id["c1"]["decision"] == {"estado": "omitido", "motivo": "agente_apagado"}
    assert por_id["c2"]["decision"] is None


async def test_hilo_comentario_del_webhook_y_en_vivo_se_muestra_una_vez(http_client, n):
    await _comentario(n, "c1", texto="del webhook", min=2)
    n.cliente.programar("listar_comentarios", _pagina([_prov("c1", texto="en vivo", min=2, like=4)]))
    r = await _hilo(http_client, n)
    assert _ids(r) == ["c1"]
    assert await fetch_value("SELECT count(*) FROM tiktok_comentarios WHERE cuenta_id = $1", n.cuenta_id) == 1
    assert r.json()["comentarios"][0]["texto"] == "en vivo"


async def test_hilo_comentario_que_el_proveedor_ya_no_devuelve_se_sigue_mostrando(http_client, n):
    await _comentario(n, "viejo", min=1, texto="sigo aqui")
    await _comentario(n, "nuevo-no-devuelto", min=9)
    await _comentario(n, "devuelto", min=5)
    n.cliente.programar("listar_comentarios", _pagina([_prov("devuelto", min=5)]))
    r = await _hilo(http_client, n)
    assert set(_ids(r)) == {"viejo", "nuevo-no-devuelto", "devuelto"}


async def test_hilo_con_mas_paginas_solo_suma_lo_guardado_no_anterior_a_la_pagina(http_client, n):
    await _comentario(n, "a-antiguo", min=1)
    await _comentario(n, "c-mas-nuevo", min=9)
    n.cliente.programar("listar_comentarios", _pagina([_prov("b", min=5)], "sig", True))
    r = await _hilo(http_client, n)
    assert _ids(r) == ["c-mas-nuevo", "b"]


async def test_hilo_oculto_por_oculto_local_o_por_status_distinto_de_public(http_client, n):
    await _comentario(n, "local", min=1, oculto_local=True)
    await _comentario(n, "mostrado", min=2, oculto_local=False, status="HIDDEN")  # el proveedor manda
    await _comentario(n, "publico", min=3, status="PUBLIC")
    await _comentario(n, "sin_dato", min=4)
    r = await _hilo(http_client, n)
    por_id = {c["comment_id"]: c["oculto"] for c in r.json()["comentarios"]}
    assert por_id == {"local": True, "mostrado": True, "publico": False, "sin_dato": False}


async def test_hilo_respondido_por_equipo_agente_ninguno_y_respuesta_directa_no_cuenta(http_client, n):
    c_eq = await _comentario(n, "c-eq", min=1)
    c_ag = await _comentario(n, "c-ag", min=2)
    await _comentario(n, "c-ning", min=3)
    c_dir = await _comentario(n, "c-dir", min=4)
    await _respuesta(n, c_eq, "m1", "equipo")
    await _respuesta(n, c_ag, "m2", "agente")
    await _comentario(n, "r-directa", parent="c-dir", min=5)  # publicada directamente en TikTok
    r = await _hilo(http_client, n)
    por_id = {c["comment_id"]: c for c in r.json()["comentarios"]}
    assert por_id["c-eq"]["respondido_por"] == "equipo"
    assert por_id["c-ag"]["respondido_por"] == "agente"
    assert por_id["c-ning"]["respondido_por"] == "ninguno"
    assert por_id["c-dir"]["respondido_por"] == "ninguno"
    assert [x["comment_id"] for x in por_id["c-dir"]["respuestas"]] == ["r-directa"]
    assert por_id["c-dir"]["respuestas"][0]["origen"] == "tiktok"
    assert c_dir  # id usado


async def test_hilo_orden_fecha_descendente_y_en_empate_por_id(http_client, n):
    for cid in ("a", "b", "c"):
        await _comentario(n, cid, min=5)
    await _comentario(n, "z-viejo", min=1)
    await _comentario(n, "y-nuevo", min=9)
    r = await _hilo(http_client, n)
    assert _ids(r) == ["y-nuevo", "c", "b", "a", "z-viejo"]


async def test_hilo_respuestas_anidadas_y_bandera_ver_todas(http_client, n):
    await _video(n)
    n.cliente.programar(
        "listar_comentarios",
        _pagina([
            _prov("c1", min=1, reply=3, replies=[_prov("r1", min=2), _prov("r2", min=3)]),
            _prov("c2", min=2, reply=1, replies=[_prov("r3", min=4)]),
            _prov("c3", min=3, reply=0),
        ]),
    )
    r = await _hilo(http_client, n)
    por_id = {c["comment_id"]: c for c in r.json()["comentarios"]}
    assert [x["comment_id"] for x in por_id["c1"]["respuestas"]] == ["r1", "r2"]  # antigua primero
    assert por_id["c1"]["tiene_mas_respuestas"] is True   # reply_count 3 > 2 devueltas
    assert por_id["c2"]["tiene_mas_respuestas"] is False
    assert por_id["c3"]["respuestas"] == [] and por_id["c3"]["tiene_mas_respuestas"] is False
    hijo = await fetch_one("SELECT * FROM tiktok_comentarios WHERE comment_id = 'r1'")
    assert hijo["parent_comment_id"] == "c1" and hijo["video_id"] == "v1"
    assert "r1" not in _ids(r)  # no aparece como comentario de nivel superior


async def test_hilo_texto_sin_transformar_y_ids_largos_descartados(http_client, n, caplog):
    crudo = "<b>hola</b> https://malo.example/x?a=1&b=2 ‮"
    largo = "x" * 65
    await _video(n)
    n.cliente.programar(
        "listar_comentarios",
        _pagina([
            _prov("c1", texto=crudo, min=1, replies=[_prov(largo, min=2), _prov("r-ok", min=3)]),
            _prov(largo, min=2),
        ]),
    )
    r = await _hilo(http_client, n)
    assert r.status_code == 200, r.text
    c1 = r.json()["comentarios"][0]
    assert c1["texto"] == crudo
    assert [x["comment_id"] for x in c1["respuestas"]] == ["r-ok"]
    assert await fetch_value("SELECT count(*) FROM tiktok_comentarios WHERE cuenta_id = $1", n.cuenta_id) == 2
    assert crudo not in caplog.text and "Ana" not in caplog.text


async def test_hilo_403_de_recurso_muestra_lo_guardado_con_aviso_y_no_marca_la_cuenta(http_client, n):
    await _comentario(n, "c1", min=1, texto="guardado")
    n.cliente.fallar_con("listar_comentarios", "recurso", 403, ENDPOINT_COMENTARIOS)
    r = await _hilo(http_client, n)
    assert r.status_code == 200, r.text
    cuerpo = r.json()
    assert _ids(r) == ["c1"] and cuerpo["desactualizado"] is True
    assert "privado o haber sido borrado" in cuerpo["aviso"]["mensaje"]
    cuenta = await fetch_one("SELECT atencion_motivo, fallos_consecutivos FROM tiktok_cuentas WHERE id = $1", n.cuenta_id)
    assert cuenta["atencion_motivo"] is None and cuenta["fallos_consecutivos"] == 0


async def test_hilo_error_sin_datos_guardados_es_error_en_espanol(http_client, n):
    await _video(n)
    n.cliente.fallar_con("listar_comentarios", "transitorio", 500, ENDPOINT_COMENTARIOS)
    r = await _hilo(http_client, n)
    assert r.status_code == 502
    assert r.json()["detail"]["mensaje"] == "TikTok no responde por ahora"


async def test_hilo_error_transitorio_con_datos_guardados_es_200_desactualizado(http_client, n):
    await _comentario(n, "c1", min=1)
    n.cliente.fallar_con("listar_comentarios", "limite", 429, ENDPOINT_COMENTARIOS)
    r = await _hilo(http_client, n)
    assert r.status_code == 200 and r.json()["desactualizado"] is True and _ids(r) == ["c1"]


# ============================================================ 3. hilo completo
async def test_hilo_completo_de_otro_negocio_404_igual_que_inexistente(http_client, n, otro):
    await _comentario(otro, "c-ajeno")
    ajeno = await http_client.get("/api/tiktok/comentarios/c-ajeno/respuestas", headers=n.headers)
    inexistente = await http_client.get("/api/tiktok/comentarios/no-existe/respuestas", headers=n.headers)
    assert ajeno.status_code == inexistente.status_code == 404
    assert ajeno.json() == inexistente.json()
    assert n.cliente.llamadas == []


async def test_hilo_completo_usa_el_video_guardado_y_ordena_de_antigua_a_reciente(http_client, n):
    await _comentario(n, "c1", video_id="v-real", min=1)
    n.cliente.programar(
        "listar_respuestas",
        [_prov("r3", min=30), _prov("r1", min=10), _prov("r2", min=20)],
    )
    r = await http_client.get("/api/tiktok/comentarios/c1/respuestas", headers=n.headers)
    assert r.status_code == 200, r.text
    assert n.cliente.llamadas_de("listar_respuestas") == [
        {"cuenta": n.account_id, "video_id": "v-real", "comment_id": "c1"}
    ]
    cuerpo = r.json()
    assert cuerpo["comment_id"] == "c1" and cuerpo["video_id"] == "v-real"
    assert [x["comment_id"] for x in cuerpo["respuestas"]] == ["r1", "r2", "r3"]


async def test_hilo_completo_no_inventa_limite_de_profundidad(http_client, n):
    await _comentario(n, "c1", min=1)
    cadena = _prov("r1", min=2, replies=[_prov("r2", min=3, replies=[_prov("r3", min=4, replies=[_prov("r4", min=5)])])])
    n.cliente.programar("listar_respuestas", [cadena])
    r = await http_client.get("/api/tiktok/comentarios/c1/respuestas", headers=n.headers)
    nivel, profundidad = r.json()["respuestas"], 0
    while nivel:
        profundidad += 1
        nivel = nivel[0]["respuestas"]
    assert profundidad == 4


async def test_hilo_completo_fusion_no_pisa_lo_propio(http_client, n):
    await _comentario(n, "c1", min=1)
    await _comentario(n, "r1", parent="c1", min=2, texto="viejo", oculto_local=True)
    n.cliente.programar("listar_respuestas", [_prov("r1", texto="nuevo", min=2, like=3)])
    r = await http_client.get("/api/tiktok/comentarios/c1/respuestas", headers=n.headers)
    fila = await fetch_one("SELECT texto, like_count, oculto_local FROM tiktok_comentarios WHERE comment_id = 'r1'")
    assert (fila["texto"], fila["like_count"], fila["oculto_local"]) == ("nuevo", 3, True)
    assert r.json()["respuestas"][0]["oculto"] is True


async def test_hilo_completo_error_con_respuestas_guardadas_y_sin_ellas(http_client, n):
    await _comentario(n, "c1", min=1)
    n.cliente.fallar_con("listar_respuestas", "transitorio", 500, ENDPOINT_RESPUESTAS)
    sin = await http_client.get("/api/tiktok/comentarios/c1/respuestas", headers=n.headers)
    assert sin.status_code == 502
    await _comentario(n, "r1", parent="c1", min=2)
    con = await http_client.get("/api/tiktok/comentarios/c1/respuestas", headers=n.headers)
    assert con.status_code == 200 and con.json()["desactualizado"] is True
    assert [x["comment_id"] for x in con.json()["respuestas"]] == ["r1"]


# ============================================================ 4. responder
async def _responder(http_client, x, comment_id="c1", video_id="v1", texto="Gracias por escribir"):
    return await http_client.post(
        f"/api/tiktok/comentarios/{comment_id}/responder",
        json={"video_id": video_id, "texto": texto},
        headers=x.headers,
    )


@pytest.mark.parametrize("texto", ["", "   ", "\n\t "])
async def test_responder_vacio_422_sin_llamar(http_client, n, texto):
    await _comentario(n, "c1")
    r = await _responder(http_client, n, texto=texto)
    assert r.status_code == 422
    assert n.cliente.llamadas_de("responder") == []
    assert await fetch_value("SELECT count(*) FROM tiktok_respuestas WHERE cuenta_id = $1", n.cuenta_id) == 0


async def test_responder_demasiado_largo_422_con_el_maximo(http_client, n):
    await _comentario(n, "c1")
    maximo = settings.TIKTOK_RESPUESTA_MAX_CARACTERES
    r = await _responder(http_client, n, texto="a" * (maximo + 1))
    assert r.status_code == 422
    detalle = r.json()["detail"]
    assert detalle["codigo"] == "respuesta_demasiado_larga" and detalle["maximo"] == maximo
    assert n.cliente.llamadas_de("responder") == []


async def test_responder_cuenta_caracteres_unicode_tras_recortar(http_client, n):
    await _comentario(n, "c1")
    maximo = settings.TIKTOK_RESPUESTA_MAX_CARACTERES
    # el máximo exacto en emojis (cada uno es 1 carácter pero 4 bytes) y con espacios alrededor
    r = await _responder(http_client, n, texto="  " + "\U0001F600" * maximo + "  ")
    assert r.status_code == 200, r.text
    (llamada,) = n.cliente.llamadas_de("responder")
    assert llamada["texto"] == "\U0001F600" * maximo


async def test_responder_comentario_inexistente_o_con_otro_video_404(http_client, n):
    await _comentario(n, "c1", video_id="v1")
    a = await _responder(http_client, n, comment_id="no-existe")
    b = await _responder(http_client, n, comment_id="c1", video_id="otro-video")
    assert a.status_code == b.status_code == 404 and a.json() == b.json()
    assert n.cliente.llamadas_de("responder") == []


async def test_responder_a_una_respuesta_422_mientras_c17_sea_falso(http_client, n, monkeypatch):
    await _comentario(n, "c1")
    await _comentario(n, "r1", parent="c1")
    monkeypatch.setattr(settings, "TIKTOK_RESPONDER_A_RESPUESTAS", False)
    r = await _responder(http_client, n, comment_id="r1")
    assert r.status_code == 422
    assert r.json()["detail"]["codigo"] == "no_se_puede_responder_respuesta"
    assert n.cliente.llamadas_de("responder") == []
    monkeypatch.setattr(settings, "TIKTOK_RESPONDER_A_RESPUESTAS", True)
    assert (await _responder(http_client, n, comment_id="r1")).status_code == 200


async def test_responder_exito_registra_la_respuesta_del_equipo(http_client, n):
    await _comentario(n, "c1", min=1)
    n.cliente.programar("responder", RespuestaPublicada("resp-777", "PUBLISHED"))
    r = await _responder(http_client, n, texto="  Hola, gracias  ")
    assert r.status_code == 200, r.text
    assert r.json()["respuesta"]["comment_id"] == "resp-777" and r.json()["respuesta"]["origen"] == "equipo"
    assert n.cliente.llamadas_de("responder") == [
        {"cuenta": n.account_id, "video_id": "v1", "comment_id": "c1", "texto": "Hola, gracias"}
    ]
    fila = await fetch_one("SELECT * FROM tiktok_respuestas WHERE cuenta_id = $1", n.cuenta_id)
    assert fila["reply_comment_id"] == "resp-777" and fila["texto"] == "Hola, gracias"
    assert fila["origen"] == "equipo" and fila["portal_user_id"] == n.usuario_id
    assert fila["creada_en"] is not None
    n.cliente.programar("listar_comentarios", _pagina([_prov("c1", min=1)]))
    hilo = await _hilo(http_client, n)
    assert hilo.json()["comentarios"][0]["respondido_por"] == "equipo"


@pytest.mark.parametrize(
    "clase, status, esperado",
    [
        ("solicitud", 400, 502),
        ("autorizacion", 401, 409),
        ("recurso", 403, 409),
        ("transitorio", 503, 502),
        ("transitorio", None, 502),  # tiempo agotado
    ],
)
async def test_responder_errores_del_proveedor_en_espanol_y_sin_fila(http_client, n, clase, status, esperado):
    await _comentario(n, "c1")
    n.cliente.fallar_con("responder", clase, status, ENDPOINT_RESPONDER)
    r = await _responder(http_client, n)
    assert r.status_code == esperado, r.text
    mensaje = r.json()["detail"]["mensaje"]
    assert mensaje and "HTTP" not in mensaje and "NeuroAPI" not in mensaje
    assert await fetch_value("SELECT count(*) FROM tiktok_respuestas WHERE cuenta_id = $1", n.cuenta_id) == 0


async def test_responder_403_de_recurso_no_marca_la_cuenta(http_client, n):
    await _comentario(n, "c1")
    n.cliente.fallar_con("responder", "recurso", 403, ENDPOINT_RESPONDER)
    r = await _responder(http_client, n)
    assert "privado o haber sido borrado" in r.json()["detail"]["mensaje"]
    cuenta = await fetch_one("SELECT atencion_motivo, fallos_consecutivos FROM tiktok_cuentas WHERE id = $1", n.cuenta_id)
    assert cuenta["atencion_motivo"] is None and cuenta["fallos_consecutivos"] == 0


async def test_responder_no_cobra_ni_registra_consumo_ni_aplica_topes(http_client, n, monkeypatch):
    monkeypatch.setattr(settings, "TIKTOK_AGENTE_MAX_POR_VIDEO_HORA", 1)
    monkeypatch.setattr(settings, "TIKTOK_AGENTE_MAX_POR_NEGOCIO_HORA", 1)
    for i in range(3):
        await _comentario(n, f"c{i}", min=i)
    for i in range(3):
        assert (await _responder(http_client, n, comment_id=f"c{i}")).status_code == 200
    assert await fetch_value("SELECT count(*) FROM credit_transactions WHERE tenant_id = $1", n.tenant_id) == 0
    assert await fetch_value("SELECT count(*) FROM tenant_token_usage WHERE tenant_id = $1", n.tenant_id) == 0
    assert await fetch_value("SELECT count(*) FROM tiktok_decisiones WHERE tenant_id = $1", n.tenant_id) == 0


async def test_responder_permitido_sobre_un_comentario_ya_respondido_por_el_agente(http_client, n):
    cid = await _comentario(n, "c1")
    await _respuesta(n, cid, "agente-1", "agente")
    r = await _responder(http_client, n)
    assert r.status_code == 200
    assert await fetch_value("SELECT count(*) FROM tiktok_respuestas WHERE comentario_id = $1", cid) == 2


# ============================================================ 5. moderar
async def _moderar(http_client, x, comment_id="c1", video_id="v1", accion="ocultar"):
    return await http_client.post(
        f"/api/tiktok/comentarios/{comment_id}/moderacion",
        json={"video_id": video_id, "accion": accion},
        headers=x.headers,
    )


@pytest.mark.parametrize("accion", ["borrar", "", "OCULTAR", None, 1])
async def test_moderar_accion_fuera_de_ocultar_mostrar_422(http_client, n, accion):
    await _comentario(n, "c1")
    r = await _moderar(http_client, n, accion=accion)
    assert r.status_code == 422
    assert n.cliente.llamadas_de("moderar") == []


async def test_moderar_exito_guarda_estado_usuario_y_hora(http_client, n):
    await _comentario(n, "c1")
    r = await _moderar(http_client, n, accion="ocultar")
    assert r.status_code == 200, r.text
    assert r.json()["oculto"] is True
    assert n.cliente.llamadas_de("moderar") == [
        {"cuenta": n.account_id, "video_id": "v1", "comment_id": "c1", "accion": "HIDE"}
    ]
    fila = await fetch_one("SELECT * FROM tiktok_comentarios WHERE comment_id = 'c1'")
    assert fila["oculto_local"] is True and fila["moderado_por"] == n.usuario_id and fila["moderado_en"] is not None
    r2 = await _moderar(http_client, n, accion="mostrar")
    assert r2.status_code == 200 and r2.json()["oculto"] is False
    assert n.cliente.llamadas_de("moderar")[-1]["accion"] == "UNHIDE"
    assert (await fetch_value("SELECT oculto_local FROM tiktok_comentarios WHERE comment_id = 'c1'")) is False


async def test_moderar_repetir_con_el_mismo_estado_local_no_llama_al_proveedor(http_client, n):
    await _comentario(n, "c1", oculto_local=True)
    await _comentario(n, "c2", oculto_local=False)
    a = await _moderar(http_client, n, "c1", accion="ocultar")
    b = await _moderar(http_client, n, "c2", accion="mostrar")
    assert a.status_code == b.status_code == 200
    assert a.json()["oculto"] is True and b.json()["oculto"] is False
    assert n.cliente.llamadas_de("moderar") == []


async def test_moderar_estado_desconocido_llama_y_un_400_es_mensaje_generico(http_client, n):
    await _comentario(n, "c1")  # oculto_local NULL
    n.cliente.fallar_con("moderar", "solicitud", 400, ENDPOINT_MODERAR)
    r = await _moderar(http_client, n, accion="mostrar")
    assert r.status_code == 502
    assert r.json()["detail"]["mensaje"] == "TikTok no aceptó la solicitud"
    assert len(n.cliente.llamadas_de("moderar")) == 1
    assert (await fetch_value("SELECT oculto_local FROM tiktok_comentarios WHERE comment_id = 'c1'")) is None


async def test_moderar_aplica_tambien_a_respuestas(http_client, n):
    await _comentario(n, "c1")
    await _comentario(n, "r1", parent="c1")
    r = await _moderar(http_client, n, "r1", accion="ocultar")
    assert r.status_code == 200
    assert (await fetch_value("SELECT oculto_local FROM tiktok_comentarios WHERE comment_id = 'r1'")) is True


async def test_moderar_comentario_inexistente_o_de_otro_video_404(http_client, n):
    await _comentario(n, "c1")
    a = await _moderar(http_client, n, "no-existe")
    b = await _moderar(http_client, n, "c1", video_id="otro")
    assert a.status_code == b.status_code == 404 and a.json() == b.json()
    assert n.cliente.llamadas_de("moderar") == []


def test_el_agente_no_tiene_ruta_a_moderar():
    fuente = (RAIZ / "services" / "tiktok_agente.py").read_text(encoding="utf-8")
    assert "moderar" not in fuente.lower()
    # No importa el servicio de moderación del portal. (Desde T7 el agente lee la TABLA
    # `tiktok_comentarios` con SQL propio: eso no es una ruta a `moderar`.)
    assert "import tiktok_comentarios" not in fuente
    assert "services.tiktok_comentarios" not in fuente


# ============================================================ 6. aislamiento
async def test_negocio_b_no_ve_ni_modifica_comentarios_de_a(http_client, n, otro):
    await _comentario(n, "c-a", min=1, texto="privado de A")
    await _video(otro, "v1")  # B conoce un video con el mismo id, pero sin ese comentario
    otro_cliente = n.cliente
    # B consulta el hilo de su video y no ve nada de A (el proveedor responde vacío)
    r = await http_client.get("/api/tiktok/videos/v1/comentarios", headers=otro.headers)
    assert r.status_code == 200 and _ids(r) == []
    assert "privado de A" not in r.text
    # B intenta actuar sobre un comentario de A
    resp = await http_client.post(
        "/api/tiktok/comentarios/c-a/responder", json={"video_id": "v1", "texto": "hola"}, headers=otro.headers
    )
    mod = await http_client.post(
        "/api/tiktok/comentarios/c-a/moderacion", json={"video_id": "v1", "accion": "ocultar"}, headers=otro.headers
    )
    completo = await http_client.get("/api/tiktok/comentarios/c-a/respuestas", headers=otro.headers)
    assert resp.status_code == mod.status_code == completo.status_code == 404
    assert otro_cliente.llamadas_de("responder") == [] and otro_cliente.llamadas_de("moderar") == []
    assert otro_cliente.llamadas_de("listar_respuestas") == []
    fila = await fetch_one("SELECT oculto_local FROM tiktok_comentarios WHERE comment_id = 'c-a'")
    assert fila["oculto_local"] is None
    assert await fetch_value("SELECT count(*) FROM tiktok_respuestas WHERE tenant_id = $1", n.tenant_id) == 0


async def test_la_fusion_de_b_no_toca_filas_de_a_con_el_mismo_comment_id(http_client, n, otro):
    await _comentario(n, "mismo", min=1, texto="de A", like=1)
    await _comentario(otro, "mismo", min=1, texto="de B", like=1)
    n.cliente.programar("listar_comentarios", _pagina([_prov("mismo", texto="actualizado", min=1, like=50)]))
    r = await http_client.get("/api/tiktok/videos/v1/comentarios", headers=otro.headers)
    assert r.status_code == 200
    a = await fetch_one("SELECT texto, like_count FROM tiktok_comentarios WHERE tenant_id = $1", n.tenant_id)
    b = await fetch_one("SELECT texto, like_count FROM tiktok_comentarios WHERE tenant_id = $1", otro.tenant_id)
    assert (a["texto"], a["like_count"]) == ("de A", 1)
    assert (b["texto"], b["like_count"]) == ("actualizado", 50)


@pytest.mark.parametrize("extra", [{"account_id": "x"}, {"tenant_id": str(uuid4())}, {"cuenta": "x"}])
async def test_campos_extra_422_sin_efecto(http_client, n, extra):
    await _comentario(n, "c1")
    r1 = await http_client.post(
        "/api/tiktok/comentarios/c1/responder", json={"video_id": "v1", "texto": "hola", **extra}, headers=n.headers
    )
    r2 = await http_client.post(
        "/api/tiktok/comentarios/c1/moderacion", json={"video_id": "v1", "accion": "ocultar", **extra},
        headers=n.headers,
    )
    assert r1.status_code == r2.status_code == 422
    assert n.cliente.llamadas == []
    assert await fetch_value("SELECT count(*) FROM tiktok_respuestas WHERE tenant_id = $1", n.tenant_id) == 0


async def test_toda_llamada_al_doble_lleva_la_cuenta_del_negocio_autenticado(http_client, n, otro):
    await _comentario(n, "c1")
    await _comentario(otro, "c1")
    n.cliente.programar("listar_videos", PaginaVideos([VideoProv("v1", "A", None, None)], None, False))
    n.cliente.programar("listar_comentarios", _pagina([]))
    for x in (n, otro):
        assert (await http_client.get("/api/tiktok/videos", headers=x.headers)).status_code == 200
        assert (await _hilo(http_client, x)).status_code == 200
        assert (await http_client.get("/api/tiktok/comentarios/c1/respuestas", headers=x.headers)).status_code == 200
        assert (await _responder(http_client, x)).status_code == 200
        assert (await _moderar(http_client, x)).status_code == 200
        esperado = x.account_id
        for metodo in ("listar_videos", "listar_comentarios", "listar_respuestas", "responder", "moderar"):
            llamadas = [kw for m, kw in n.cliente.llamadas if m == metodo and kw["cuenta"] == esperado]
            assert llamadas, (metodo, esperado)
    cuentas = {kw["cuenta"] for _, kw in n.cliente.llamadas}
    assert cuentas == {n.account_id, otro.account_id}
    # y nunca una llamada de A con la cuenta de B o al revés para un mismo recurso propio
    for m, kw in n.cliente.llamadas:
        assert kw["cuenta"] in (n.account_id, otro.account_id)


# ============================================================ gating y roles de las rutas reales
async def test_rutas_sin_token_401_y_vendedor_403(http_client, n):
    rutas = [
        ("GET", "/api/tiktok/videos"),
        ("GET", "/api/tiktok/videos/v1/comentarios"),
        ("GET", "/api/tiktok/comentarios/c1/respuestas"),
        ("POST", "/api/tiktok/comentarios/c1/responder"),
        ("POST", "/api/tiktok/comentarios/c1/moderacion"),
    ]
    headers, _ = await n.neg["cabeceras_de"]("vendedor")
    for metodo, ruta in rutas:
        assert (await http_client.request(metodo, ruta)).status_code == 401
        r = await http_client.request(metodo, ruta, headers=headers, json={} if metodo == "POST" else None)
        assert r.status_code == 403, (ruta, r.status_code)


async def test_sin_familia_402_antes_que_la_validacion_del_cuerpo(http_client, n):
    await n.neg["quitar_familia"]()
    r = await http_client.post(
        "/api/tiktok/comentarios/c1/responder", json={"texto": 1, "extra": True}, headers=n.headers
    )
    assert r.status_code == 402
    assert n.cliente.llamadas == []
