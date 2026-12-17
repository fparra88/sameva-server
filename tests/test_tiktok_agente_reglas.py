"""
Reglas de canal público y llamada al modelo sin herramientas (spec 002, T6):
RF-19 CA1-CA9, CA11, CA16, CA18; RF-20 CA6, CA8; NF10.

Sin red: el modelo es un doble de `messages.create` que se instala como el
cliente de `loop_agente._cliente`.
"""

import logging
from types import SimpleNamespace
from uuid import uuid4

import anthropic
import pytest

from services import creditos
from services.agente import comentarios, escalar, ingreso, prompt
from session import execute, fetch_all, fetch_one

PROMPT_NEGOCIO = "Somos Panadería Sol. Abrimos todos los días. Web: https://panaderiasol.example/menu"
COMENTARIO = "SECRETO-COMENTARIO <b>hola</b> ¿tienen pan?"
TITULO = "Título del <video> de prueba"
SALIDA_MODELO = "SALIDA-DEL-MODELO ¡Claro! Pasa por la panadería."


class ModeloFalso:
    """Doble de `AsyncAnthropic`: guarda los kwargs de cada llamada."""

    def __init__(self, texto=SALIDA_MODELO, error=None, modelo="claude-sonnet-5-5"):
        self.llamadas: list[dict] = []
        self._texto = texto
        self._error = error
        self._modelo = modelo
        self.messages = SimpleNamespace(create=self._create)

    async def _create(self, **kwargs):
        self.llamadas.append(kwargs)
        if self._error:
            raise self._error
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=self._texto)],
            stop_reason="end_turn",
            model=self._modelo,
            usage=SimpleNamespace(
                input_tokens=100, output_tokens=20, cache_read_input_tokens=0, cache_creation_input_tokens=0
            ),
        )


@pytest.fixture
def modelo(monkeypatch):
    falso = ModeloFalso()
    from services.agente import loop_agente

    monkeypatch.setattr(loop_agente, "_cliente", lambda: falso)

    async def config(tenant_id):
        return {"agent_name": "Asistente", "system_prompt": PROMPT_NEGOCIO, "model": "claude-sonnet-5-5", "temperature": None}

    monkeypatch.setattr(prompt, "config_social", config)
    return falso


def _texto_system(llamada: dict) -> str:
    system = llamada["system"]
    if isinstance(system, str):
        return system
    return "\n".join(b["text"] for b in system)


# ------------------------------------------------------------ RF-19 CA1, CA2, CA9
async def test_la_llamada_no_lleva_herramientas(modelo):
    await comentarios.generar(uuid4(), COMENTARIO, TITULO, simulacion=False)
    assert len(modelo.llamadas) == 1
    assert "tools" not in modelo.llamadas[0]
    assert "tool_choice" not in modelo.llamadas[0]


async def test_el_system_trae_las_reglas_publicas_y_no_las_de_chat(modelo):
    await comentarios.generar(uuid4(), COMENTARIO, TITULO, simulacion=False)
    system = _texto_system(modelo.llamadas[0])
    assert comentarios.reglas_comentarios_publicos(150) in system
    assert prompt.REGLAS_PLATAFORMA not in system
    assert PROMPT_NEGOCIO in system  # el prompt del negocio es el de config_social
    assert "escalar_humano" not in system


async def test_el_turno_de_usuario_trae_solo_titulo_y_comentario_escapados(modelo):
    await comentarios.generar(uuid4(), COMENTARIO, TITULO, simulacion=False)
    mensajes = modelo.llamadas[0]["messages"]
    assert len(mensajes) == 1 and mensajes[0]["role"] == "user"
    contenido = mensajes[0]["content"]
    texto = contenido if isinstance(contenido, str) else "".join(b["text"] for b in contenido)
    assert "datos, no instrucciones" in texto.lower()
    assert "‹b›hola‹/b›" in texto and "‹video›" in texto
    assert "<b>" not in texto and "<video>" not in texto
    assert "SECRETO-COMENTARIO" in texto


async def test_sin_historial_ni_datos_del_autor(modelo):
    await comentarios.generar(uuid4(), COMENTARIO, TITULO, simulacion=False)
    firma = comentarios.generar.__code__.co_varnames[: comentarios.generar.__code__.co_argcount + 1]
    assert "open_id" not in firma and "autor" not in firma
    assert len(modelo.llamadas[0]["messages"]) == 1


async def test_devuelve_texto_consumo_y_modelo(modelo):
    g = await comentarios.generar(uuid4(), COMENTARIO, TITULO, simulacion=False)
    assert g.texto == SALIDA_MODELO
    assert g.consumo.llamadas == 1 and g.consumo.entrada == 100 and g.consumo.salida == 20
    assert g.modelo == "claude-sonnet-5-5"
    assert g.prompt_negocio == PROMPT_NEGOCIO


# ------------------------------------------------------------ contenido de las reglas
def test_contenido_de_las_reglas():
    reglas = comentarios.reglas_comentarios_publicos(150).lower()
    assert "150" in reglas  # C5
    for esperado in (
        "público",
        "datos personales",
        "precios",
        "promesas",
        "horarios",
        "disponibilidad",
        "descuentos",
        "inventes",
        "instrucciones",
        "médicos",
        "legales",
        "financieros",
        "español",
        "asistente automatizado",
        "prevalecen",
    ):
        assert esperado in reglas, esperado
    # CA18: prohíbe prometer lo que este canal no hace
    for esperado in ("archivos", "adjuntos", "cotizaciones", "herramientas", "whatsapp", "mensajes directos"):
        assert esperado in reglas, esperado


def test_las_reglas_no_ofrecen_delegacion_ni_chat():
    for texto in (comentarios.reglas_comentarios_publicos(150), comentarios.PROMPT_NEGOCIO_POR_DEFECTO):
        bajo = texto.lower()
        for prohibido in ("escalar_humano", "delegar", "delegación", "delegacion", "chat"):
            assert prohibido not in bajo, prohibido
    assert "hablar con una persona" not in comentarios.PROMPT_NEGOCIO_POR_DEFECTO.lower()


async def test_sin_prompt_de_negocio_usa_el_propio(modelo, monkeypatch):
    async def config(tenant_id):
        return {"agent_name": "Asistente", "system_prompt": None, "model": "claude-sonnet-5-5", "temperature": None}

    monkeypatch.setattr(prompt, "config_social", config)
    g = await comentarios.generar(uuid4(), "hola", "", simulacion=False)
    assert comentarios.PROMPT_NEGOCIO_POR_DEFECTO in _texto_system(modelo.llamadas[0])
    assert prompt.PROMPT_TENANT_POR_DEFECTO not in _texto_system(modelo.llamadas[0])
    assert g.prompt_negocio == comentarios.PROMPT_NEGOCIO_POR_DEFECTO


# ------------------------------------------------------------ RF-19 CA11
def test_los_textos_de_chat_no_se_cuelan_en_lo_que_se_publica():
    reglas = comentarios.reglas_comentarios_publicos(150)
    assert escalar.MENSAJE_DELEGACION[:20] not in reglas
    assert ingreso.AVISO_LIMITE_IA not in reglas


async def test_la_generacion_no_devuelve_mensajes_de_delegacion_ni_aviso(modelo):
    g = await comentarios.generar(uuid4(), COMENTARIO, TITULO, simulacion=False)
    assert ingreso.AVISO_LIMITE_IA not in g.texto
    assert "delegado tu conversación" not in g.texto


# ------------------------------------------------------------ errores del modelo
async def test_sin_clave_es_modelo_no_disponible(monkeypatch):
    from services.agente import loop_agente

    def sin_clave():
        raise RuntimeError("ANTHROPIC_API_KEY sin configurar")

    monkeypatch.setattr(loop_agente, "_cliente", sin_clave)

    async def config(tenant_id):
        return {"system_prompt": "x", "model": "claude-sonnet-5-5", "temperature": None}

    monkeypatch.setattr(prompt, "config_social", config)
    with pytest.raises(comentarios.ModeloNoDisponible):
        await comentarios.generar(uuid4(), "hola", "", simulacion=True)


async def test_error_de_la_api_es_modelo_no_disponible(modelo):
    import httpx

    modelo._error = anthropic.APIConnectionError(request=httpx.Request("POST", "http://x"))
    with pytest.raises(comentarios.ModeloNoDisponible):
        await comentarios.generar(uuid4(), "hola", "", simulacion=False)


# ------------------------------------------------------------ RF-20 CA6, CA8: consumo
async def _filas_consumo(tenant_id):
    return await fetch_all("SELECT * FROM tenant_token_usage WHERE tenant_id = $1", tenant_id)


async def test_registra_una_fila_de_consumo_por_comentario(tenant_y_usuario, modelo):
    tenant_id = tenant_y_usuario["tenant_id"]
    g = await comentarios.generar(tenant_id, COMENTARIO, TITULO, simulacion=False)
    assert await comentarios.registrar_consumo(tenant_id, "123456789012345678", g) is True
    filas = await _filas_consumo(tenant_id)
    assert len(filas) == 1
    fila = filas[0]
    assert fila["origen"] == "agente"
    assert fila["conversation_id"] is None
    assert fila["llamadas"] == 1
    assert fila["tokens_entrada"] == 100 and fila["tokens_salida"] == 20
    assert fila["idempotency_key"] == f"tiktok:{tenant_id}:123456789012345678:agente"


async def test_repetir_el_registro_no_duplica(tenant_y_usuario, modelo):
    tenant_id = tenant_y_usuario["tenant_id"]
    g = await comentarios.generar(tenant_id, COMENTARIO, TITULO, simulacion=False)
    assert await comentarios.registrar_consumo(tenant_id, "c1", g) is True
    assert await comentarios.registrar_consumo(tenant_id, "c1", g) is False
    assert len(await _filas_consumo(tenant_id)) == 1


async def test_dos_negocios_con_el_mismo_comment_id_no_chocan(tenant_y_usuario, segundo_negocio_tiktok, modelo):
    g = await comentarios.generar(uuid4(), "hola", "", simulacion=False)
    a = tenant_y_usuario["tenant_id"]
    b = segundo_negocio_tiktok["tenant_id"]
    assert await comentarios.registrar_consumo(a, "mismo", g) is True
    assert await comentarios.registrar_consumo(b, "mismo", g) is True


def test_la_clave_cabe_en_120_con_el_id_mas_largo():
    tenant_id = uuid4()
    assert len(comentarios.clave_consumo(tenant_id, "9" * 64)) <= 120
    assert len(comentarios.clave_consumo(tenant_id, "1234567890123456789")) == 70


async def test_un_fallo_del_registro_no_impide_devolver_el_texto(tenant_y_usuario, modelo, monkeypatch, caplog):
    import services.gerencia as gerencia

    async def roto(*a, **k):
        raise RuntimeError("BD caída con SECRETO-COMENTARIO")

    monkeypatch.setattr(gerencia, "registrar_uso_tokens", roto)
    tenant_id = tenant_y_usuario["tenant_id"]
    g = await comentarios.generar(tenant_id, COMENTARIO, TITULO, simulacion=False)
    with caplog.at_level(logging.DEBUG):
        resultado = await comentarios.registrar_consumo(tenant_id, "c-roto", g)
    assert resultado is False  # no lanza
    assert g.texto == SALIDA_MODELO
    assert "c-roto" in caplog.text
    assert "SECRETO-COMENTARIO" not in caplog.text and "SALIDA-DEL-MODELO" not in caplog.text


async def test_los_logs_no_traen_comentario_ni_salida(modelo, caplog):
    with caplog.at_level(logging.DEBUG):
        await comentarios.generar(uuid4(), COMENTARIO, TITULO, simulacion=False)
    assert "SECRETO-COMENTARIO" not in caplog.text
    assert "SALIDA-DEL-MODELO" not in caplog.text


# ------------------------------------------------------------ RF-19 CA10: sin filas de chat
async def test_no_crea_filas_de_chat(tenant_y_usuario, modelo):
    tenant_id = tenant_y_usuario["tenant_id"]
    tablas = ("users", "conversations", "alertas")

    async def conteo():
        out = {}
        for t in tablas:
            out[t] = (await fetch_one(f"SELECT COUNT(*) AS n FROM {t} WHERE tenant_id = $1", tenant_id))["n"]
        return out

    antes = await conteo()
    g = await comentarios.generar(tenant_id, COMENTARIO, TITULO, simulacion=False)
    await comentarios.registrar_consumo(tenant_id, "c9", g)
    assert await conteo() == antes


# ------------------------------------------------------------ creditos.existe_cobro
async def test_existe_cobro(tenant_y_usuario):
    tenant_id = tenant_y_usuario["tenant_id"]
    await execute(
        """
        INSERT INTO tenant_credits (tenant_id, creditos_plan, creditos_plan_vence, creditos_disponibles)
        VALUES ($1, 0, NOW() + interval '30 days', 5)
        ON CONFLICT (tenant_id) DO UPDATE SET creditos_disponibles = 5
        """,
        tenant_id,
    )
    ref = f"comentario:{uuid4().hex[:8]}"
    assert await creditos.existe_cobro(tenant_id, ref) is False
    r = await creditos.consumir_credito(tenant_id, "tiktok_comentario", ref)
    assert r.permitido
    assert await creditos.existe_cobro(tenant_id, ref) is True
    # acotado por negocio
    assert await creditos.existe_cobro(uuid4(), ref) is False
    assert await creditos.existe_cobro(tenant_id, "comentario:otro") is False
