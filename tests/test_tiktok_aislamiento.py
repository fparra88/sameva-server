"""
Aislamiento por cuenta y por negocio del canal TikTok (spec 002, T7): NF1, NF2,
NF17 CA1, CA5, CA6.

BD real; sin red. El negocio dueño de cada llamada sale siempre de la cuenta
guardada, nunca de datos que vengan en el evento o en la petición.
"""

import json
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
import pytest
from fastapi import HTTPException

from config import settings
from services import tiktok_agente, tiktok_comentarios, tiktok_webhook
from tests.doubles_tiktok import construir_entrega_firmada
from session import execute, fetch_value
from tests.ayuda_tiktok_agente import AHORA, ModeloFalso, instalar_modelo, respuestas, sembrar

pytestmark = pytest.mark.usefixtures("tiktok_habilitado")


@pytest.fixture
def modelo(monkeypatch):
    return instalar_modelo(monkeypatch, ModeloFalso())


@pytest.fixture
def cliente(cliente_tiktok):
    return cliente_tiktok


@pytest.fixture
def lanzados(monkeypatch):
    ids: list = []
    monkeypatch.setattr(tiktok_agente, "lanzar", lambda decision_id: ids.append(decision_id))
    return ids


async def _n(tabla, tenant_id):
    return await fetch_value(f"SELECT count(*) FROM {tabla} WHERE tenant_id = $1", tenant_id)


async def test_la_misma_account_id_no_puede_estar_activa_en_dos_negocios(negocio_tiktok, segundo_negocio_tiktok):
    compartida = f"acc-{uuid4().hex[:10]}"
    await negocio_tiktok["crear_cuenta"](account_id=compartida)
    with pytest.raises(asyncpg.UniqueViolationError):
        await segundo_negocio_tiktok["crear_cuenta"](account_id=compartida)


async def test_una_entrega_de_la_cuenta_de_a_nunca_escribe_en_b(negocio_tiktok, segundo_negocio_tiktok, lanzados):
    cuenta_a = await negocio_tiktok["crear_cuenta"]()
    await segundo_negocio_tiktok["crear_cuenta"]()
    cuerpo, _ = construir_entrega_firmada(
        cuenta_a["account_id"], secreto=settings.NEUROAPI_TIKTOK_WEBHOOK_SECRET, comment_id="c-de-a"
    )
    objeto = json.loads(cuerpo)
    # Un evento que intenta señalar al otro negocio no cambia nada: el dueño sale de la cuenta.
    objeto["tenant_id"] = str(segundo_negocio_tiktok["tenant_id"])
    objeto["data"]["tenant_id"] = str(segundo_negocio_tiktok["tenant_id"])
    await tiktok_webhook.procesar_entrega(objeto, str(uuid4()), AHORA)

    a, b = negocio_tiktok["tenant_id"], segundo_negocio_tiktok["tenant_id"]
    for tabla in ("tiktok_comentarios", "tiktok_decisiones", "tiktok_entregas", "tiktok_videos"):
        assert await _n(tabla, a) == 1, tabla
        assert await _n(tabla, b) == 0, tabla
    assert len(lanzados) == 1
    assert await fetch_value("SELECT tenant_id FROM tiktok_decisiones WHERE id = $1", lanzados[0]) == a


async def test_cada_negocio_recibe_solo_lo_de_su_cuenta(negocio_tiktok, segundo_negocio_tiktok, lanzados):
    cuenta_a = await negocio_tiktok["crear_cuenta"]()
    cuenta_b = await segundo_negocio_tiktok["crear_cuenta"]()
    for cuenta in (cuenta_a, cuenta_b):
        cuerpo, _ = construir_entrega_firmada(
            cuenta["account_id"], secreto=settings.NEUROAPI_TIKTOK_WEBHOOK_SECRET, comment_id="mismo-comment-id"
        )
        await tiktok_webhook.procesar_entrega(json.loads(cuerpo), str(uuid4()), AHORA)
    for negocio, cuenta in ((negocio_tiktok, cuenta_a), (segundo_negocio_tiktok, cuenta_b)):
        assert await _n("tiktok_comentarios", negocio["tenant_id"]) == 1
        assert await fetch_value(
            "SELECT cuenta_id FROM tiktok_comentarios WHERE tenant_id = $1", negocio["tenant_id"]
        ) == cuenta["id"]


async def test_el_agente_publica_siempre_con_la_cuenta_del_negocio_dueno(
    negocio_tiktok, segundo_negocio_tiktok, modelo, cliente
):
    cuenta_a = await negocio_tiktok["crear_cuenta"](agente_activo=True)
    cuenta_b = await segundo_negocio_tiktok["crear_cuenta"](agente_activo=True)
    sa = await sembrar(negocio_tiktok, cuenta=cuenta_a, comment_id="mismo-id")
    sb = await sembrar(segundo_negocio_tiktok, cuenta=cuenta_b, comment_id="mismo-id")
    await tiktok_agente.procesar(sa["decision_id"], AHORA)
    await tiktok_agente.procesar(sb["decision_id"], AHORA)
    llamadas = cliente.llamadas_de("responder")
    assert sorted(c["cuenta"] for c in llamadas) == sorted([cuenta_a["account_id"], cuenta_b["account_id"]])
    por_cuenta = {c["cuenta"]: c for c in llamadas}
    assert por_cuenta[cuenta_a["account_id"]]["comment_id"] == "mismo-id"
    assert [r["cuenta_id"] for r in await respuestas(negocio_tiktok["tenant_id"])] == [cuenta_a["id"]]
    assert [r["cuenta_id"] for r in await respuestas(segundo_negocio_tiktok["tenant_id"])] == [cuenta_b["id"]]
    # Cobros y consumo, por negocio.
    for s in (sa, sb):
        assert await fetch_value(
            "SELECT count(*) FROM credit_transactions WHERE tenant_id = $1 AND referencia = $2",
            s["tenant_id"], "comentario:mismo-id",
        ) == 1


async def test_el_agente_no_toma_la_decision_de_otro_negocio_ni_mezcla_cuentas(
    negocio_tiktok, segundo_negocio_tiktok, modelo, cliente
):
    cuenta_a = await negocio_tiktok["crear_cuenta"](agente_activo=True)
    await segundo_negocio_tiktok["crear_cuenta"](agente_activo=True)
    sa = await sembrar(negocio_tiktok, cuenta=cuenta_a)
    # El negocio B sin familia no afecta a la decisión de A.
    await segundo_negocio_tiktok["quitar_familia"]()
    await tiktok_agente.procesar(sa["decision_id"], AHORA)
    assert cliente.llamadas_de("responder")[0]["cuenta"] == cuenta_a["account_id"]


async def test_el_portal_pasa_la_cuenta_del_negocio_y_no_ve_comentarios_ajenos(
    negocio_tiktok, segundo_negocio_tiktok, cliente
):
    cuenta_a = await negocio_tiktok["crear_cuenta"]()
    cuenta_b = await segundo_negocio_tiktok["crear_cuenta"]()
    sa = await sembrar(negocio_tiktok, cuenta=cuenta_a, comment_id="ca")
    sb = await sembrar(segundo_negocio_tiktok, cuenta=cuenta_b, comment_id="cb")
    usuario = SimpleNamespace(id=negocio_tiktok["usuario_id"])
    # A responde a lo suyo: la llamada lleva la cuenta de A.
    resultado = await tiktok_comentarios.responder(cuenta_a, usuario, "ca", sa["video_id"], "Hola", AHORA)
    assert resultado["ok"] is True
    assert cliente.llamadas_de("responder")[-1]["cuenta"] == cuenta_a["account_id"]
    # A intenta responder al comentario de B: 404 idéntico a uno inexistente, sin llamar al proveedor.
    llamadas_antes = len(cliente.llamadas_de("responder"))
    with pytest.raises(HTTPException) as ajeno:
        await tiktok_comentarios.responder(cuenta_a, usuario, "cb", sb["video_id"], "Hola", AHORA)
    with pytest.raises(HTTPException) as inexistente:
        await tiktok_comentarios.responder(cuenta_a, usuario, "no-existe", sb["video_id"], "Hola", AHORA)
    assert ajeno.value.status_code == inexistente.value.status_code == 404
    assert ajeno.value.detail == inexistente.value.detail
    assert len(cliente.llamadas_de("responder")) == llamadas_antes
    # Ni escribió nada en B.
    assert await respuestas(segundo_negocio_tiktok["tenant_id"]) == []
