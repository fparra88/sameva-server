"""
Almacén de comentarios de TikTok y operaciones del portal (spec 002, T5:
RF-12 a RF-16, RF-17 CA6/CA7, RF-30 CA9, NF1, NF2, NF6, NF7, NF17 CA2/CA5).

- Videos: una página del proveedor por petición, caché mínima en `tiktok_videos`
  (sin portada: la URL de la portada viaja al navegador y nada más) y contadores
  «recibidos en OperativAI» calculados con una sola consulta agregada.
- Hilo: la página del proveedor se FUSIONA en el almacén tocando solo
  `texto, like_count, reply_count, status_proveedor`; lo propio (ocultar desde el
  portal, respuestas del equipo, decisiones) jamás se pisa. La respuesta sale del
  almacén, no del proveedor, así un comentario que el proveedor deja de devolver
  se sigue mostrando.
- Responder y moderar: el negocio y la cuenta salen siempre del servidor; un
  recurso de otro negocio responde igual que uno inexistente (404). Responder
  no cuesta créditos ni pasa por los topes del agente. El agente NO importa este
  módulo ni tiene ruta a `moderar` (test de fuente).

Toda llamada al proveedor pasa por `tiktok_salud.llamar`; un fallo se traduce con
`tiktok_salud.a_http` (mensajes de RF-17, nunca un 500). No se registra texto de
comentarios ni nombres: solo ids y conteos (RF-17 CA8).
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Mapping, Optional

from fastapi import HTTPException

from config import settings
from deps import UsuarioActual
from services import tiktok_cliente
from services import tiktok_reglas as reglas
from services import tiktok_salud as salud
from services.tiktok_cliente import ComentarioProv, ErrorProveedor, SelectorNoConfigurado
from session import execute, fetch_all, fetch_one, fetch_value, transaccion

log = logging.getLogger("operativai.tiktok.comentarios")

MAX_LARGO_ID = 64
# Tope de comentarios de nivel superior que devuelve una sola petición del hilo
# (protege el tamaño de la respuesta cuando hay muchos guardados).
MAX_COMENTARIOS_POR_RESPUESTA = 500
_ENTERO_MAX = 2_147_483_647


# ============================================================ utilidades


def no_encontrado() -> HTTPException:
    """Única respuesta para «no existe» y «es de otro negocio» (Const. 3.4, RF-13 CA1)."""
    return HTTPException(
        status_code=404,
        detail={"codigo": "tiktok_no_encontrado", "mensaje": "No encontramos ese video o comentario."},
    )


def _id_valido(valor: Any) -> bool:
    return isinstance(valor, str) and 1 <= len(valor) <= MAX_LARGO_ID and "\x00" not in valor


def _limpio(texto: Any) -> str:
    """Texto de terceros tal cual salvo el byte NUL, que PostgreSQL no admite."""
    return texto.replace("\x00", "") if isinstance(texto, str) else ""


def _entero(valor: Optional[int]) -> Optional[int]:
    if valor is None:
        return None
    return max(0, min(valor, _ENTERO_MAX))


def _iso(fecha: Optional[datetime]) -> Optional[str]:
    return fecha.isoformat() if fecha is not None else None


async def _intentar(
    cuenta: Mapping[str, Any], endpoint: str, coro: Any, ahora: datetime
) -> tuple[Any, Optional[HTTPException]]:
    """Llama al proveedor por `tiktok_salud.llamar`; un fallo vuelve ya traducido, no lanzado."""
    try:
        return await salud.llamar(cuenta, endpoint, coro, ahora), None
    except (ErrorProveedor, SelectorNoConfigurado) as error:
        return None, salud.a_http(error)


async def _exigir(cuenta: Mapping[str, Any], endpoint: str, coro: Any, ahora: datetime) -> Any:
    resultado, error = await _intentar(cuenta, endpoint, coro, ahora)
    if error is not None:
        raise error
    return resultado


# ============================================================ videos (RF-12)


async def _contadores(cuenta: Mapping[str, Any], video_ids: list[str]) -> dict[str, tuple[int, int]]:
    """«Recibidos en OperativAI» y «sin responder»: comentarios de nivel superior guardados."""
    if not video_ids:
        return {}
    filas = await fetch_all(
        """
        SELECT c.video_id,
               count(*) AS total,
               count(*) FILTER (
                   WHERE NOT EXISTS (SELECT 1 FROM tiktok_respuestas r WHERE r.comentario_id = c.id)
               ) AS sin_responder
          FROM tiktok_comentarios c
         WHERE c.tenant_id = $1 AND c.cuenta_id = $2
           AND c.video_id = ANY($3::text[]) AND c.parent_comment_id IS NULL
         GROUP BY c.video_id
        """,
        cuenta["tenant_id"], cuenta["id"], video_ids,
    )
    return {f["video_id"]: (f["total"], f["sin_responder"]) for f in filas}


def _video_dict(
    video_id: str, titulo: Optional[str], fecha: Optional[datetime], enlace: Any, portada: Any,
    contadores: dict[str, tuple[int, int]],
) -> dict[str, Any]:
    total, sin_responder = contadores.get(video_id, (0, 0))
    return {
        "video_id": video_id,
        "titulo": titulo,
        "fecha": _iso(fecha),
        "enlace_https": reglas.url_https(enlace),
        "portada_url": reglas.url_https(portada),
        "total_recibidos": total,
        "sin_responder": sin_responder,
    }


async def listar_videos(cuenta: Mapping[str, Any], cursor: Optional[str], ahora: datetime) -> dict[str, Any]:
    cliente = tiktok_cliente.obtener_cliente()
    pagina, error = await _intentar(
        cuenta,
        reglas.ENDPOINT_VIDEOS,
        cliente.listar_videos(cuenta["account_id"], max_count=settings.TIKTOK_VIDEOS_POR_PAGINA, cursor=cursor),
        ahora,
    )
    if error is not None:
        # Con datos guardados la primera página sale de la caché (RF-17 CA6); sin ellos, el error (CA7).
        if cursor is None:
            guardados = await fetch_all(
                """
                SELECT video_id, titulo, creado_tiktok, enlace FROM tiktok_videos
                 WHERE tenant_id = $1 AND cuenta_id = $2
                 ORDER BY creado_tiktok DESC NULLS LAST, visto_en DESC, video_id
                 LIMIT $3
                """,
                cuenta["tenant_id"], cuenta["id"], settings.TIKTOK_VIDEOS_POR_PAGINA,
            )
            if guardados:
                contadores = await _contadores(cuenta, [g["video_id"] for g in guardados])
                return {
                    "videos": [
                        _video_dict(g["video_id"], g["titulo"], g["creado_tiktok"], g["enlace"], None, contadores)
                        for g in guardados
                    ],
                    "cursor": None,
                    "has_more": False,
                    "desactualizado": True,
                    "aviso": error.detail,
                }
        raise error

    validos = [v for v in pagina.videos if _id_valido(v.id)]
    fechas = {
        v.id: (reglas.parsear_fecha(v.create_time, ahora) if v.create_time is not None else None)
        for v in validos
    }
    if validos:
        async with transaccion() as conn:
            for v in validos:
                await conn.execute(
                    """
                    INSERT INTO tiktok_videos (tenant_id, cuenta_id, video_id, titulo, creado_tiktok, enlace, visto_en)
                    VALUES ($1, $2, $3, $4, $5, $6, $7)
                    ON CONFLICT (cuenta_id, video_id) DO UPDATE SET
                        titulo = EXCLUDED.titulo,
                        creado_tiktok = COALESCE(EXCLUDED.creado_tiktok, tiktok_videos.creado_tiktok),
                        enlace = EXCLUDED.enlace,
                        visto_en = EXCLUDED.visto_en
                    """,
                    cuenta["tenant_id"], cuenta["id"], v.id, _limpio(v.title) or None, fechas[v.id],
                    reglas.url_https(v.share_url), ahora,
                )
    contadores = await _contadores(cuenta, [v.id for v in validos])
    log.info("Videos de TikTok listados (cuenta=%s, videos=%s)", cuenta["id"], len(validos))
    return {
        "videos": [
            _video_dict(v.id, _limpio(v.title) or None, fechas[v.id], v.share_url, v.portada_url, contadores)
            for v in validos
        ],
        "cursor": pagina.cursor,
        "has_more": pagina.has_more,
        "desactualizado": False,
        "aviso": None,
    }


# ============================================================ fusión (RF-13 CA3)


async def _fusionar(
    cuenta: Mapping[str, Any], video_id: str, comentarios: list[ComentarioProv], ahora: datetime,
    padre: Optional[str] = None,
) -> int:
    """
    Inserta o actualiza por `(negocio, cuenta, comment_id)`. En una fila que ya existe SOLO se
    tocan los campos del proveedor; el autor y la fecha solo se escriben al insertar. Los ids de
    más de 64 caracteres (y todo lo que cuelga de ellos) se descartan y se cuentan.
    """
    pendientes: list[tuple[ComentarioProv, Optional[str]]] = [(c, padre) for c in reversed(comentarios)]
    filas: list[tuple[ComentarioProv, Optional[str]]] = []
    descartados = 0
    while pendientes:
        comentario, id_padre = pendientes.pop()
        if not _id_valido(comentario.id):
            descartados += 1
            continue
        filas.append((comentario, id_padre))
        pendientes.extend((r, comentario.id) for r in reversed(comentario.replies))
    if filas:
        async with transaccion() as conn:
            for c, id_padre in filas:
                await conn.execute(
                    """
                    INSERT INTO tiktok_comentarios (
                        tenant_id, cuenta_id, video_id, comment_id, parent_comment_id, texto,
                        creado_tiktok, recibido_en, autor_open_id, autor_nombre,
                        like_count, reply_count, status_proveedor
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)
                    ON CONFLICT (tenant_id, cuenta_id, comment_id) DO UPDATE SET
                        texto = EXCLUDED.texto,
                        like_count = COALESCE(EXCLUDED.like_count, tiktok_comentarios.like_count),
                        reply_count = COALESCE(EXCLUDED.reply_count, tiktok_comentarios.reply_count),
                        status_proveedor = COALESCE(EXCLUDED.status_proveedor, tiktok_comentarios.status_proveedor)
                    """,
                    cuenta["tenant_id"], cuenta["id"], video_id, c.id, id_padre,
                    reglas.recortar_texto(_limpio(c.text), settings.TIKTOK_COMENTARIO_MAX_CARACTERES_GUARDADOS),
                    reglas.parsear_fecha(c.create_time, ahora), ahora,
                    _limpio(c.open_id) or None, _limpio(c.display_name) or None,
                    _entero(c.like_count), _entero(c.reply_count), _limpio(c.status) or None,
                )
    if descartados:
        log.warning("Comentarios de TikTok con id demasiado largo descartados (cuenta=%s, n=%s)", cuenta["id"], descartados)
    return len(filas)


# ============================================================ armado desde el almacén


async def _descendientes(cuenta: Mapping[str, Any], raices: list[str]) -> list[Any]:
    """Todas las respuestas guardadas bajo `raices`, a cualquier profundidad (sin límite inventado)."""
    if not raices:
        return []
    return await fetch_all(
        """
        WITH RECURSIVE d AS (
            SELECT comment_id, parent_comment_id, texto, autor_nombre, creado_tiktok,
                   like_count, reply_count, status_proveedor, oculto_local
              FROM tiktok_comentarios
             WHERE tenant_id = $1 AND cuenta_id = $2 AND parent_comment_id = ANY($3::text[])
            UNION
            SELECT h.comment_id, h.parent_comment_id, h.texto, h.autor_nombre, h.creado_tiktok,
                   h.like_count, h.reply_count, h.status_proveedor, h.oculto_local
              FROM tiktok_comentarios h
              JOIN d ON h.tenant_id = $1 AND h.cuenta_id = $2 AND h.parent_comment_id = d.comment_id
        )
        SELECT * FROM d
        """,
        cuenta["tenant_id"], cuenta["id"], raices,
    )


async def _respuestas_plataforma(cuenta: Mapping[str, Any], padres: list[str]) -> list[Any]:
    if not padres:
        return []
    return await fetch_all(
        """
        SELECT r.reply_comment_id, r.texto, r.origen, r.creada_en, c.comment_id AS padre
          FROM tiktok_respuestas r
          JOIN tiktok_comentarios c ON c.id = r.comentario_id
         WHERE r.tenant_id = $1 AND r.cuenta_id = $2 AND c.comment_id = ANY($3::text[])
        """,
        cuenta["tenant_id"], cuenta["id"], padres,
    )


class _Arbol:
    """Respuestas anidadas armadas con lo guardado más lo que publicó la plataforma."""

    def __init__(self, hijos: list[Any], equipo: list[Any]):
        self.hijos: dict[str, list[Any]] = {}
        for h in hijos:
            self.hijos.setdefault(h["parent_comment_id"], []).append(h)
        self.equipo: dict[str, list[Any]] = {}
        for e in equipo:
            self.equipo.setdefault(e["padre"], []).append(e)
        self.origen = {e["reply_comment_id"]: e["origen"] for e in equipo}
        self.guardados = {h["comment_id"] for h in hijos}

    def respondido_por(self, comment_id: str) -> str:
        return reglas.respondido_por(self.equipo.get(comment_id, []))

    def respuestas(self, comment_id: str, vistos: Optional[set[str]] = None) -> list[dict[str, Any]]:
        vistos = vistos if vistos is not None else {comment_id}
        nodos: list[tuple[Any, dict[str, Any]]] = []
        for h in self.hijos.get(comment_id, []):
            if h["comment_id"] in vistos:  # protección ante ciclos del proveedor
                continue
            vistos.add(h["comment_id"])
            nodos.append((
                (h["creado_tiktok"], h["comment_id"]),
                {
                    "comment_id": h["comment_id"],
                    "texto": h["texto"],
                    "autor_nombre": h["autor_nombre"],
                    "creado_tiktok": _iso(h["creado_tiktok"]),
                    "like_count": h["like_count"],
                    "reply_count": h["reply_count"],
                    "oculto": reglas.oculto(h["oculto_local"], h["status_proveedor"]),
                    "origen": self.origen.get(h["comment_id"], "tiktok"),
                    "respuestas": self.respuestas(h["comment_id"], vistos),
                },
            ))
        for e in self.equipo.get(comment_id, []):
            if e["reply_comment_id"] in self.guardados:
                continue  # el proveedor ya la devolvió: sale una sola vez
            nodos.append((
                (e["creada_en"], e["reply_comment_id"]),
                {
                    "comment_id": e["reply_comment_id"],
                    "texto": e["texto"],
                    "autor_nombre": None,
                    "creado_tiktok": _iso(e["creada_en"]),
                    "like_count": None,
                    "reply_count": None,
                    "oculto": False,
                    "origen": e["origen"],
                    "respuestas": [],
                },
            ))
        nodos.sort(key=lambda par: par[0])
        return [n for _, n in nodos]


async def _hilo_desde_almacen(
    cuenta: Mapping[str, Any], video_id: str, ids_pagina: list[str],
    desde: Optional[datetime], hasta: Optional[datetime],
) -> list[dict[str, Any]]:
    tops = await fetch_all(
        """
        SELECT comment_id, texto, autor_nombre, creado_tiktok, like_count, reply_count,
               status_proveedor, oculto_local
          FROM tiktok_comentarios
         WHERE tenant_id = $1 AND cuenta_id = $2 AND video_id = $3 AND parent_comment_id IS NULL
           AND (comment_id = ANY($4::text[])
                OR (($5::timestamptz IS NULL OR creado_tiktok >= $5)
                    AND ($6::timestamptz IS NULL OR creado_tiktok <= $6)))
         ORDER BY creado_tiktok DESC, comment_id DESC
         LIMIT $7
        """,
        cuenta["tenant_id"], cuenta["id"], video_id, ids_pagina, desde, hasta, MAX_COMENTARIOS_POR_RESPUESTA,
    )
    ids = [t["comment_id"] for t in tops]
    hijos = await _descendientes(cuenta, ids)
    equipo = await _respuestas_plataforma(cuenta, ids + [h["comment_id"] for h in hijos])
    decisiones = {
        d["comment_id"]: d
        for d in (
            await fetch_all(
                "SELECT comment_id, estado, motivo FROM tiktok_decisiones "
                "WHERE tenant_id = $1 AND comment_id = ANY($2::text[])",
                cuenta["tenant_id"], ids,
            )
            if ids
            else []
        )
    }
    arbol = _Arbol(hijos, equipo)
    salida = []
    for t in tops:
        directas = arbol.respuestas(t["comment_id"])
        decision = decisiones.get(t["comment_id"])
        salida.append({
            "comment_id": t["comment_id"],
            "video_id": video_id,
            "texto": t["texto"],
            "autor_nombre": t["autor_nombre"],
            "creado_tiktok": _iso(t["creado_tiktok"]),
            "like_count": t["like_count"],
            "reply_count": t["reply_count"],
            "oculto": reglas.oculto(t["oculto_local"], t["status_proveedor"]),
            "respondido_por": arbol.respondido_por(t["comment_id"]),
            "respuestas": directas,
            "tiene_mas_respuestas": (t["reply_count"] or 0) > len(directas),
            "decision": {"estado": decision["estado"], "motivo": decision["motivo"]} if decision else None,
        })
    return salida


# ============================================================ hilo (RF-13)


async def listar_hilo(
    cuenta: Mapping[str, Any], video_id: str, cursor: Optional[str], ahora: datetime
) -> dict[str, Any]:
    conocido = _id_valido(video_id) and await fetch_value(
        """
        SELECT 1 WHERE EXISTS (SELECT 1 FROM tiktok_videos WHERE cuenta_id = $1 AND video_id = $2)
                    OR EXISTS (SELECT 1 FROM tiktok_comentarios WHERE cuenta_id = $1 AND video_id = $2)
        """,
        cuenta["id"], video_id,
    )
    if not conocido:
        raise no_encontrado()

    cliente = tiktok_cliente.obtener_cliente()
    pagina, error = await _intentar(
        cuenta,
        reglas.ENDPOINT_COMENTARIOS,
        cliente.listar_comentarios(cuenta["account_id"], video_id, cursor=cursor),
        ahora,
    )
    if error is not None:
        guardados = cursor is None and await fetch_value(
            "SELECT 1 FROM tiktok_comentarios WHERE tenant_id = $1 AND cuenta_id = $2 AND video_id = $3 LIMIT 1",
            cuenta["tenant_id"], cuenta["id"], video_id,
        )
        if not guardados:
            raise error
        return {
            "video_id": video_id,
            "comentarios": await _hilo_desde_almacen(cuenta, video_id, [], None, None),
            "cursor": None,
            "has_more": False,
            "desactualizado": True,
            "aviso": error.detail,
        }

    await _fusionar(cuenta, video_id, pagina.comentarios, ahora)
    ids_pagina = [c.id for c in pagina.comentarios if _id_valido(c.id)]
    if cursor and not ids_pagina:
        comentarios: list[dict[str, Any]] = []
    else:
        desde = hasta = None
        if ids_pagina:
            limites = await fetch_one(
                "SELECT min(creado_tiktok) AS minimo, max(creado_tiktok) AS maximo FROM tiktok_comentarios "
                "WHERE tenant_id = $1 AND cuenta_id = $2 AND comment_id = ANY($3::text[])",
                cuenta["tenant_id"], cuenta["id"], ids_pagina,
            )
            # Lo guardado que el proveedor no devolvió se suma solo dentro del rango que cubre esta página.
            desde = limites["minimo"] if pagina.has_more else None
            hasta = limites["maximo"] if cursor else None
        comentarios = await _hilo_desde_almacen(cuenta, video_id, ids_pagina, desde, hasta)
    log.info("Hilo de TikTok listado (cuenta=%s, video=%s, comentarios=%s)", cuenta["id"], video_id, len(comentarios))
    return {
        "video_id": video_id,
        "comentarios": comentarios,
        "cursor": pagina.cursor,
        "has_more": pagina.has_more,
        "desactualizado": False,
        "aviso": None,
    }


# ============================================================ hilo completo (RF-14)


async def _comentario_de_la_cuenta(cuenta: Mapping[str, Any], comment_id: str, video_id: Optional[str] = None):
    """El comentario guardado de la cuenta activa del negocio; `None` si no existe o es de otro."""
    if not _id_valido(comment_id) or (video_id is not None and not _id_valido(video_id)):
        return None
    return await fetch_one(
        """
        SELECT id, video_id, comment_id, parent_comment_id, oculto_local, status_proveedor
          FROM tiktok_comentarios
         WHERE tenant_id = $1 AND cuenta_id = $2 AND comment_id = $3 AND ($4::text IS NULL OR video_id = $4)
        """,
        cuenta["tenant_id"], cuenta["id"], comment_id, video_id,
    )


async def hilo_completo(cuenta: Mapping[str, Any], comment_id: str, ahora: datetime) -> dict[str, Any]:
    guardado = await _comentario_de_la_cuenta(cuenta, comment_id)
    if guardado is None:
        raise no_encontrado()
    video_id = guardado["video_id"]  # el guardado, nunca uno que mande el cliente

    cliente = tiktok_cliente.obtener_cliente()
    respuestas, error = await _intentar(
        cuenta,
        reglas.ENDPOINT_RESPUESTAS,
        cliente.listar_respuestas(cuenta["account_id"], video_id, comment_id),
        ahora,
    )
    if error is None:
        await _fusionar(cuenta, video_id, respuestas, ahora, padre=comment_id)
    arbol_hijos = await _descendientes(cuenta, [comment_id])
    equipo = await _respuestas_plataforma(cuenta, [comment_id] + [h["comment_id"] for h in arbol_hijos])
    if error is not None and not arbol_hijos and not equipo:
        raise error
    arbol = _Arbol(arbol_hijos, equipo)
    return {
        "comment_id": comment_id,
        "video_id": video_id,
        "respuestas": arbol.respuestas(comment_id),
        "desactualizado": error is not None,
        "aviso": error.detail if error is not None else None,
    }


# ============================================================ responder (RF-15)


def _error_422(codigo: str, mensaje: str, **extra: Any) -> HTTPException:
    return HTTPException(status_code=422, detail={"codigo": codigo, "mensaje": mensaje, **extra})


async def responder(
    cuenta: Mapping[str, Any], usuario: UsuarioActual, comment_id: str, video_id: str, texto: str,
    ahora: datetime,
) -> dict[str, Any]:
    texto = texto.strip() if isinstance(texto, str) else ""
    if not texto:
        raise _error_422("respuesta_vacia", "Escribe una respuesta antes de enviarla.")
    maximo = settings.TIKTOK_RESPUESTA_MAX_CARACTERES
    if len(texto) > maximo:
        raise _error_422(
            "respuesta_demasiado_larga",
            f"La respuesta no puede pasar de {maximo} caracteres.",
            maximo=maximo,
        )
    comentario = await _comentario_de_la_cuenta(cuenta, comment_id, video_id)
    if comentario is None:
        raise no_encontrado()
    if comentario["parent_comment_id"] is not None and not settings.TIKTOK_RESPONDER_A_RESPUESTAS:
        raise _error_422(
            "no_se_puede_responder_respuesta",
            "Por ahora solo se puede responder a comentarios, no a respuestas de otras personas.",
        )

    cliente = tiktok_cliente.obtener_cliente()
    publicada = await _exigir(
        cuenta,
        reglas.ENDPOINT_RESPONDER,
        cliente.responder(cuenta["account_id"], video_id, comment_id, texto),
        ahora,
    )
    # Ya publicada: se registra. Sin créditos, sin consumo de IA y sin topes del agente (RF-15 CA6).
    if _id_valido(publicada.comment_id):
        await execute(
            """
            INSERT INTO tiktok_respuestas (
                tenant_id, cuenta_id, comentario_id, reply_comment_id, texto, origen, portal_user_id, creada_en
            )
            VALUES ($1, $2, $3, $4, $5, 'equipo', $6, $7)
            ON CONFLICT (tenant_id, cuenta_id, reply_comment_id) DO NOTHING
            """,
            cuenta["tenant_id"], cuenta["id"], comentario["id"], publicada.comment_id, texto, usuario.id, ahora,
        )
    else:
        log.warning("Respuesta publicada en TikTok sin id registrable (cuenta=%s)", cuenta["id"])
    log.info("Respuesta del equipo publicada en TikTok (cuenta=%s, comentario=%s)", cuenta["id"], comment_id)
    return {
        "ok": True,
        "respuesta": {
            "comment_id": publicada.comment_id,
            "texto": texto,
            "origen": "equipo",
            "creada_en": ahora.isoformat(),
        },
        "respondido_por": "equipo",
    }


# ============================================================ ocultar y mostrar (RF-16)

_ACCIONES = {"ocultar": ("HIDE", True), "mostrar": ("UNHIDE", False)}


async def moderar(
    cuenta: Mapping[str, Any], usuario: UsuarioActual, comment_id: str, video_id: str, accion: str,
    ahora: datetime,
) -> dict[str, Any]:
    """Solo el portal llega aquí: el agente no tiene ruta a esta función (RF-16 CA7, RF-19 CA1)."""
    if accion not in _ACCIONES:
        raise _error_422("accion_invalida", "La acción debe ser ocultar o mostrar.")
    comentario = await _comentario_de_la_cuenta(cuenta, comment_id, video_id)
    if comentario is None:
        raise no_encontrado()
    orden_proveedor, deseado = _ACCIONES[accion]
    estado = comentario["status_proveedor"]
    if comentario["oculto_local"] is deseado:
        # Ya está así en el portal: no se vuelve a molestar al proveedor (CA4).
        return {"ok": True, "oculto": reglas.oculto(deseado, estado), "sin_cambios": True}

    cliente = tiktok_cliente.obtener_cliente()
    await _exigir(
        cuenta,
        reglas.ENDPOINT_MODERAR,
        cliente.moderar(cuenta["account_id"], video_id, comment_id, orden_proveedor),
        ahora,
    )
    await execute(
        "UPDATE tiktok_comentarios SET oculto_local = $2, moderado_por = $3, moderado_en = $4 WHERE id = $1",
        comentario["id"], deseado, usuario.id, ahora,
    )
    log.info("Comentario de TikTok %s (cuenta=%s, comentario=%s)", accion, cuenta["id"], comment_id)
    return {"ok": True, "oculto": reglas.oculto(deseado, estado), "sin_cambios": False}
