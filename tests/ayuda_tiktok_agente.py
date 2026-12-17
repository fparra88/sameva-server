"""
Ayudas compartidas por los tests del agente de comentarios de TikTok (spec 002, T7).

No es un archivo de tests: sembrar decisiones en cualquier estado, un doble del
modelo y consultas de lectura. Todo con BD real y sin red.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Optional
from uuid import UUID, uuid4

from session import execute, fetch_all, fetch_one, fetch_value

AHORA = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
PROMPT_NEGOCIO = "Somos Panadería Sol. Abrimos todos los días. Web: https://panaderiasol.example/menu"
SALIDA_VALIDA = "¡Claro! Pasa por la panadería, abrimos todos los días."


class ModeloFalso:
    """Doble de `AsyncAnthropic`: guarda los kwargs de cada llamada y puede fallar."""

    def __init__(self, texto: str = SALIDA_VALIDA, error: Optional[Exception] = None, alta=None):
        self.llamadas: list[dict] = []
        self.texto = texto
        self.error = error
        self.alta = alta  # coroutine opcional que se ejecuta dentro de la llamada
        self.messages = SimpleNamespace(create=self._create)

    async def _create(self, **kwargs: Any):
        self.llamadas.append(kwargs)
        if self.alta is not None:
            await self.alta()
        if self.error:
            raise self.error
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=self.texto)],
            stop_reason="end_turn",
            model="claude-sonnet-5-5",
            usage=SimpleNamespace(
                input_tokens=100, output_tokens=20, cache_read_input_tokens=0, cache_creation_input_tokens=0
            ),
        )


def instalar_modelo(monkeypatch, modelo: ModeloFalso) -> ModeloFalso:
    from services.agente import loop_agente, prompt

    monkeypatch.setattr(loop_agente, "_cliente", lambda: modelo)

    async def config(tenant_id):
        return {
            "agent_name": "Asistente",
            "system_prompt": PROMPT_NEGOCIO,
            "model": "claude-sonnet-5-5",
            "temperature": None,
        }

    monkeypatch.setattr(prompt, "config_social", config)
    return modelo


async def dar_saldo(tenant_id: UUID, comprados: int | Decimal) -> None:
    await execute(
        """
        INSERT INTO tenant_credits (tenant_id, creditos_disponibles) VALUES ($1, $2)
        ON CONFLICT (tenant_id) DO UPDATE SET creditos_disponibles = EXCLUDED.creditos_disponibles,
                                              creditos_plan = 0
        """,
        tenant_id, Decimal(comprados),
    )


async def sembrar(
    negocio: dict,
    *,
    cuenta: Optional[dict] = None,
    agente_activo: bool = True,
    saldo: Optional[int] = 10,
    texto: str = "¿Tienen pan integral?",
    video_id: str = "video-1",
    comment_id: Optional[str] = None,
    parent: Optional[str] = None,
    creado: Optional[datetime] = None,
    estado: str = "pendiente",
    motivo: Optional[str] = None,
    autor_open_id: str = "open-autor",
    **decision: Any,
) -> dict:
    """
    Siembra comentario + decisión en el estado pedido. `decision` admite cualquier
    columna de `tiktok_decisiones` (en_rafaga, reclamada_en, texto_generado,
    cobrada_en, intentos_publicacion, envio_iniciado_en, reintentos_barrido,
    tope_reservado, actualizada_en, creada_en).
    """
    tenant_id = negocio["tenant_id"]
    if cuenta is None:
        # Un negocio solo puede tener UNA cuenta activa: se reutiliza la que ya haya sembrado el test.
        existente = await fetch_one(
            "SELECT id, tenant_id, account_id, estado FROM tiktok_cuentas WHERE tenant_id = $1 AND estado = 'activa'",
            tenant_id,
        )
        cuenta = dict(existente) if existente else await negocio["crear_cuenta"](agente_activo=agente_activo)
    if saldo is not None:
        await dar_saldo(tenant_id, saldo)
    comment_id = comment_id or f"c-{uuid4().hex[:12]}"
    creado = creado or AHORA - timedelta(hours=1)
    comentario_id = await fetch_value(
        """
        INSERT INTO tiktok_comentarios (tenant_id, cuenta_id, video_id, comment_id, parent_comment_id,
                                        texto, creado_tiktok, recibido_en, autor_open_id, autor_nombre)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $7, $8, 'Autor')
        RETURNING id
        """,
        tenant_id, cuenta["id"], video_id, comment_id, parent, texto, creado, autor_open_id,
    )
    await fetch_value(
        """
        INSERT INTO tiktok_videos (tenant_id, cuenta_id, video_id, titulo, visto_en)
        VALUES ($1, $2, $3, 'Título del video', $4) ON CONFLICT (cuenta_id, video_id) DO NOTHING RETURNING 1
        """,
        tenant_id, cuenta["id"], video_id, AHORA,
    )
    valores: dict[str, Any] = {
        "tenant_id": tenant_id, "cuenta_id": cuenta["id"], "comentario_id": comentario_id,
        "video_id": video_id, "comment_id": comment_id, "estado": estado, "motivo": motivo,
        "creada_en": creado, "actualizada_en": creado,
    }
    valores.update(decision)
    columnas = ", ".join(valores)
    marcas = ", ".join(f"${i}" for i in range(1, len(valores) + 1))
    decision_id = await fetch_value(
        f"INSERT INTO tiktok_decisiones ({columnas}) VALUES ({marcas}) RETURNING id", *valores.values()
    )
    return {
        "cuenta": cuenta, "comentario_id": comentario_id, "decision_id": decision_id,
        "comment_id": comment_id, "video_id": video_id, "tenant_id": tenant_id,
    }


async def decision(decision_id: UUID):
    return await fetch_one("SELECT * FROM tiktok_decisiones WHERE id = $1", decision_id)


async def estado_de(decision_id: UUID) -> tuple[str, Optional[str]]:
    fila = await decision(decision_id)
    return fila["estado"], fila["motivo"]


async def cobros(tenant_id: UUID, comment_id: str) -> int:
    return await fetch_value(
        "SELECT count(*) FROM credit_transactions WHERE tenant_id = $1 AND tipo = 'gasto' AND referencia = $2",
        tenant_id, f"comentario:{comment_id}",
    )


async def consumos(tenant_id: UUID) -> int:
    return await fetch_value(
        "SELECT count(*) FROM tenant_token_usage WHERE tenant_id = $1 AND idempotency_key LIKE 'tiktok:%'",
        tenant_id,
    )


async def respuestas(tenant_id: UUID) -> list:
    return await fetch_all(
        "SELECT * FROM tiktok_respuestas WHERE tenant_id = $1 ORDER BY creada_en", tenant_id
    )


async def cobrar_en_el_libro(tenant_id: UUID, comment_id: str) -> None:
    """Deja el cobro `comentario:{id}` en el libro (como si el proceso hubiera caído después de cobrar)."""
    from services import creditos

    await creditos.consumir_credito(tenant_id, "tiktok_comentario", f"comentario:{comment_id}")
