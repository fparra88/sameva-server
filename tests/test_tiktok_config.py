"""
Spec 002 (canal TikTok), T1: configuración (C1-C26), propiedades de disponibilidad
y reglas de `settings.validate()`. Sin red ni base de datos.
"""

import pytest

from config import Settings, settings

ENTEROS = {
    "TIKTOK_SESION_MINUTOS": 15,                              # C1
    "TIKTOK_TIMEOUT_SEGUNDOS": 15,                            # C2
    "TIKTOK_WEBHOOK_MAX_BYTES": 65536,                        # C3
    "TIKTOK_WEBHOOK_MAX_FIRMAS_INVALIDAS_MINUTO_IP": 120,     # C4
    "TIKTOK_RESPUESTA_MAX_CARACTERES": 150,                   # C5
    "TIKTOK_AGENTE_MAX_POR_VIDEO_HORA": 20,                   # C6
    "TIKTOK_AGENTE_MAX_POR_NEGOCIO_HORA": 60,                 # C7
    "TIKTOK_AGENTE_MAX_ANTIGUEDAD_HORAS": 24,                 # C8
    "TIKTOK_FALLAS_PARA_ATENCION": 5,                         # C9
    "TIKTOK_VENTANA_FALLAS_MINUTOS": 30,                      # C10
    "TIKTOK_RETENCION_COMENTARIOS_DIAS": 180,                 # C11
    "TIKTOK_RETENCION_ENTREGAS_DIAS": 7,                      # C12
    "TIKTOK_VIDEOS_POR_PAGINA": 20,                           # C13
    "TIKTOK_AGENTE_REINTENTOS": 2,                            # C14
    "TIKTOK_AGENTE_ESPERA_BARRIDO_MINUTOS": 3,                # C15
    "TIKTOK_COMENTARIO_MAX_CARACTERES_GUARDADOS": 2000,       # C18
    "TIKTOK_PRUEBAS_POR_MINUTO": 10,                          # C19
    "TIKTOK_WEBHOOK_MAX_POR_MINUTO_CUENTA": 600,              # C20
    "TIKTOK_403_VIDEOS_PARA_REVOCADA": 2,                     # C21
    "TIKTOK_PUBLICACION_REINTENTO_SEGUNDOS": 120,             # C23
    "TIKTOK_BARRIDO_SEGUNDOS": 60,                            # C24
    "TIKTOK_401_VENTANA_MINUTOS": 10,                         # C25
    "TIKTOK_401_NEGOCIOS_PARA_PLATAFORMA": 2,                 # C26
}
BOOLEANAS = (
    "TIKTOK_CANAL_HABILITADO", "TIKTOK_DMS_ACTIVOS", "TIKTOK_RESPONDER_A_RESPUESTAS",
    "TIKTOK_UNA_CUENTA_POR_CLAVE", "TIKTOK_OPEN_ID_IGUAL_ACCOUNT_ID",
)

CLAVE_DE_PRUEBA = "clave-de-prueba-no-real"
SECRETO_DE_PRUEBA = "secreto-de-prueba-no-real"


@pytest.fixture
def base(monkeypatch):
    """Parte de una configuración TikTok limpia y válida (canal apagado)."""
    monkeypatch.setattr(settings, "JWT_SECRET", settings.JWT_SECRET or "x")
    monkeypatch.setattr(settings, "META_APP_ID", settings.META_APP_ID or "x")
    monkeypatch.setattr(settings, "META_APP_SECRET", settings.META_APP_SECRET or "x")
    for nombre, valor in ENTEROS.items():
        monkeypatch.setattr(settings, nombre, valor)
    for nombre in BOOLEANAS:
        monkeypatch.setattr(settings, nombre, False)
    monkeypatch.setattr(settings, "NEUROAPI_TIKTOK_KEY", "")
    monkeypatch.setattr(settings, "NEUROAPI_TIKTOK_WEBHOOK_SECRET", "")
    monkeypatch.setattr(settings, "TIKTOK_SELECTOR_CUENTA", "")
    monkeypatch.setattr(settings, "TIKTOK_PROXIES_CONFIANZA", "")
    return monkeypatch


def _completa(mp, **cambios):
    mp.setattr(settings, "NEUROAPI_TIKTOK_KEY", CLAVE_DE_PRUEBA)
    mp.setattr(settings, "NEUROAPI_TIKTOK_WEBHOOK_SECRET", SECRETO_DE_PRUEBA)
    mp.setattr(settings, "TIKTOK_SELECTOR_CUENTA", "cabecera:x-cuenta")
    mp.setattr(settings, "TIKTOK_CANAL_HABILITADO", True)
    for k, v in cambios.items():
        mp.setattr(settings, k, v)


# ---------- valores por defecto (tabla §8 de la spec) ----------
@pytest.mark.parametrize("nombre,valor", sorted(ENTEROS.items()))
def test_valores_por_defecto_de_las_constantes(nombre, valor):
    assert getattr(Settings, nombre) == valor


def test_valores_por_defecto_de_booleanas_texto_y_claves():
    for nombre in BOOLEANAS:
        assert getattr(Settings, nombre) is False, nombre
    assert Settings.NEUROAPI_TIKTOK_KEY == ""
    assert Settings.NEUROAPI_TIKTOK_WEBHOOK_SECRET == ""
    assert Settings.TIKTOK_SELECTOR_CUENTA == ""
    assert Settings.TIKTOK_PROXIES_CONFIANZA == ""


# ---------- validate() ----------
def test_con_todo_apagado_validate_no_lanza(base):
    settings.validate()


@pytest.mark.parametrize("nombre", sorted(ENTEROS))
@pytest.mark.parametrize("malo", [0, -1])
def test_entero_menor_que_uno_lanza(base, nombre, malo):
    base.setattr(settings, nombre, malo)
    with pytest.raises(RuntimeError, match=nombre):
        settings.validate()


def test_c23_debe_ser_mayor_que_c2(base):
    base.setattr(settings, "TIKTOK_TIMEOUT_SEGUNDOS", 30)
    base.setattr(settings, "TIKTOK_PUBLICACION_REINTENTO_SEGUNDOS", 30)
    with pytest.raises(RuntimeError, match="TIKTOK_PUBLICACION_REINTENTO_SEGUNDOS"):
        settings.validate()
    base.setattr(settings, "TIKTOK_PUBLICACION_REINTENTO_SEGUNDOS", 31)
    settings.validate()


@pytest.mark.parametrize("nombre", BOOLEANAS)
def test_booleana_con_valor_no_booleano_lanza(base, nombre):
    base.setattr(settings, nombre, "quizas")
    with pytest.raises(RuntimeError, match=nombre):
        settings.validate()


def test_bool_estricto_lee_true_false_y_vacio(monkeypatch):
    from config import _bool_estricto

    monkeypatch.setenv("TIKTOK_PRUEBA_BOOL", "TRUE")
    assert _bool_estricto("TIKTOK_PRUEBA_BOOL") is True
    monkeypatch.setenv("TIKTOK_PRUEBA_BOOL", " false ")
    assert _bool_estricto("TIKTOK_PRUEBA_BOOL") is False
    monkeypatch.setenv("TIKTOK_PRUEBA_BOOL", "")
    assert _bool_estricto("TIKTOK_PRUEBA_BOOL") is False
    monkeypatch.delenv("TIKTOK_PRUEBA_BOOL")
    assert _bool_estricto("TIKTOK_PRUEBA_BOOL") is False
    # Un texto raro no se lee como falso en silencio: se conserva como str.
    monkeypatch.setenv("TIKTOK_PRUEBA_BOOL", "quizas")
    assert _bool_estricto("TIKTOK_PRUEBA_BOOL") == "quizas"


def test_habilitado_sin_claves_lanza(base):
    base.setattr(settings, "TIKTOK_CANAL_HABILITADO", True)
    base.setattr(settings, "TIKTOK_SELECTOR_CUENTA", "cabecera:x-cuenta")
    with pytest.raises(RuntimeError, match="TIKTOK_CANAL_HABILITADO"):
        settings.validate()


def test_habilitado_sin_selector_ni_modo_una_cuenta_lanza(base):
    _completa(base, TIKTOK_SELECTOR_CUENTA="")
    with pytest.raises(RuntimeError, match="TIKTOK_CANAL_HABILITADO"):
        settings.validate()


def test_habilitado_con_una_cuenta_por_clave_sin_selector_no_lanza(base):
    _completa(base, TIKTOK_SELECTOR_CUENTA="", TIKTOK_UNA_CUENTA_POR_CLAVE=True)
    settings.validate()


def test_habilitado_con_todo_bien_no_lanza(base):
    _completa(base)
    settings.validate()


def test_claves_vacias_solo_avisan_sin_imprimir_valores(base, caplog):
    base.setattr(settings, "NEUROAPI_TIKTOK_KEY", "")
    base.setattr(settings, "NEUROAPI_TIKTOK_WEBHOOK_SECRET", SECRETO_DE_PRUEBA)
    with caplog.at_level("WARNING", logger="operativai.config"):
        settings.validate()
    mensajes = " ".join(r.getMessage() for r in caplog.records)
    assert "NEUROAPI_TIKTOK_KEY" in mensajes
    assert SECRETO_DE_PRUEBA not in mensajes

    caplog.clear()
    base.setattr(settings, "NEUROAPI_TIKTOK_KEY", CLAVE_DE_PRUEBA)
    base.setattr(settings, "NEUROAPI_TIKTOK_WEBHOOK_SECRET", "")
    with caplog.at_level("WARNING", logger="operativai.config"):
        settings.validate()
    mensajes = " ".join(r.getMessage() for r in caplog.records)
    assert "NEUROAPI_TIKTOK_WEBHOOK_SECRET" in mensajes
    assert CLAVE_DE_PRUEBA not in mensajes


@pytest.mark.parametrize("basura", ["no-es-ip", "10.0.0.1, xyz", "10.0.0.0/99", "1.2.3"])
def test_proxies_con_basura_lanzan(base, basura):
    base.setattr(settings, "TIKTOK_PROXIES_CONFIANZA", basura)
    with pytest.raises(RuntimeError, match="TIKTOK_PROXIES_CONFIANZA"):
        settings.validate()


def test_proxies_validos_no_lanzan(base):
    base.setattr(settings, "TIKTOK_PROXIES_CONFIANZA", "10.0.0.1, 172.16.0.0/12, ::1, 2001:db8::/32")
    settings.validate()
    base.setattr(settings, "TIKTOK_PROXIES_CONFIANZA", "")
    settings.validate()


# ---------- propiedades (RF-2 CA6, RF-31 CA1) ----------
def test_propiedades_de_disponibilidad(base):
    assert settings.tiktok_configurado is False
    assert settings.tiktok_selector_ok is False
    assert settings.tiktok_disponible is False

    _completa(base)
    assert settings.tiktok_configurado is True
    assert settings.tiktok_selector_ok is True
    assert settings.tiktok_disponible is True


@pytest.mark.parametrize(
    "falta",
    [
        {"NEUROAPI_TIKTOK_KEY": ""},
        {"NEUROAPI_TIKTOK_WEBHOOK_SECRET": ""},
        {"TIKTOK_SELECTOR_CUENTA": ""},
        {"TIKTOK_CANAL_HABILITADO": False},
    ],
)
def test_tiktok_disponible_es_falso_si_falta_cualquier_pieza(base, falta):
    _completa(base, **falta)
    assert settings.tiktok_disponible is False


def test_las_claves_sin_habilitar_no_encienden_el_canal(base):
    _completa(base, TIKTOK_CANAL_HABILITADO=False)
    assert settings.tiktok_configurado is True
    assert settings.tiktok_disponible is False


def test_modo_una_cuenta_por_clave_basta_como_selector(base):
    _completa(base, TIKTOK_SELECTOR_CUENTA="", TIKTOK_UNA_CUENTA_POR_CLAVE=True)
    assert settings.tiktok_selector_ok is True
    assert settings.tiktok_disponible is True


def test_env_example_documenta_las_variables_y_la_advertencia():
    from pathlib import Path

    texto = (Path(__file__).resolve().parent.parent / ".env.example").read_text(encoding="utf-8")
    for nombre in list(ENTEROS) + list(BOOLEANAS) + [
        "NEUROAPI_TIKTOK_KEY", "NEUROAPI_TIKTOK_WEBHOOK_SECRET",
        "TIKTOK_SELECTOR_CUENTA", "TIKTOK_PROXIES_CONFIANZA",
    ]:
        assert f"{nombre}=" in texto, nombre
    assert "TIKTOK_CANAL_HABILITADO=true" in texto  # dentro de la advertencia
    assert "TIKTOK_CANAL_HABILITADO=false" in texto
