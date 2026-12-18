"""Reglas puras de formularios (services/formularios_reglas.py): sin BD ni red."""

from uuid import uuid4

import pytest

from services.formularios_reglas import (
    DefinicionInvalida,
    RespuestaInvalida,
    avisos_de_cupo,
    normalizar_definicion,
    parsear_tenants_formularios,
    validar_respuesta,
)


# ---------------- FORMS_TENANTS ----------------
def test_parsea_la_lista_de_negocios():
    a, b = uuid4(), uuid4()
    assert parsear_tenants_formularios(f" {a}:200 , {b}:0 ") == {a: 200, b: 0}


def test_vacio_es_nadie():
    assert parsear_tenants_formularios("") == {}
    assert parsear_tenants_formularios(None) == {}


@pytest.mark.parametrize("malo", ["no-es-uuid:5", f"{uuid4()}", f"{uuid4()}:-1", f"{uuid4()}:abc", f"{uuid4()}:1.5"])
def test_rechaza_valores_mal_formados(malo):
    with pytest.raises(ValueError):
        parsear_tenants_formularios(malo)


def test_rechaza_negocio_repetido():
    a = uuid4()
    with pytest.raises(ValueError):
        parsear_tenants_formularios(f"{a}:1,{a}:2")


# ---------------- definición ----------------
def _campo(**kw):
    base = {"id": "nombre", "tipo": "texto", "etiqueta": "Nombre", "obligatorio": True}
    return {**base, **kw}


def test_definicion_valida_se_normaliza():
    salida = normalizar_definicion([_campo(extra="ignorado"), _campo(id="color", tipo="opcion", etiqueta="Color", opciones=["Rojo", "Azul"])])
    assert "extra" not in salida[0]
    assert salida[1]["opciones"] == ["Rojo", "Azul"]


@pytest.mark.parametrize(
    "campos",
    [
        "no-lista",
        [_campo(id="Mal Id")],
        [_campo(tipo="archivo")],
        [_campo(etiqueta="  ")],
        [_campo(), _campo()],  # id repetido
        [_campo(tipo="opcion")],  # sin opciones
        [_campo(tipo="opcion", opciones=["a", "a"])],
        [_campo(id=f"c{i}") for i in range(31)],
    ],
)
def test_definicion_invalida(campos):
    with pytest.raises(DefinicionInvalida):
        normalizar_definicion(campos)


# ---------------- respuestas ----------------
CAMPOS = normalizar_definicion(
    [
        _campo(),
        _campo(id="mail", tipo="email", etiqueta="Correo", obligatorio=False),
        _campo(id="edad", tipo="numero", etiqueta="Edad", obligatorio=False),
        _campo(id="color", tipo="opcion", etiqueta="Color", obligatorio=False, opciones=["Rojo", "Azul"]),
        _campo(id="extras", tipo="multiple", etiqueta="Extras", obligatorio=False, opciones=["A", "B"]),
        _campo(id="acepta", tipo="si_no", etiqueta="Acepta", obligatorio=False),
        _campo(id="dia", tipo="fecha", etiqueta="Día", obligatorio=False),
    ]
)


def test_respuesta_valida_y_opcionales_vacios_no_se_guardan():
    out = validar_respuesta(CAMPOS, {"nombre": " Ana ", "mail": "", "edad": "30", "color": "Rojo", "extras": ["A"], "acepta": "si", "dia": "2026-12-01"})
    assert out == {"nombre": "Ana", "edad": 30, "color": "Rojo", "extras": ["A"], "acepta": True, "dia": "2026-12-01"}


@pytest.mark.parametrize(
    "datos, campo",
    [
        ({}, "nombre"),  # obligatorio
        ({"nombre": "x", "mail": "no-correo"}, "mail"),
        ({"nombre": "x", "edad": "abc"}, "edad"),
        ({"nombre": "x", "color": "Verde"}, "color"),
        ({"nombre": "x", "extras": ["A", "A"]}, "extras"),
        ({"nombre": "x", "dia": "31/12/2026"}, "dia"),
        ({"nombre": "x" * 501}, "nombre"),
        ({"nombre": "x", "inventado": "1"}, "_"),
    ],
)
def test_respuesta_invalida_senala_el_campo(datos, campo):
    with pytest.raises(RespuestaInvalida) as e:
        validar_respuesta(CAMPOS, datos)
    assert campo in e.value.errores


def test_respuesta_que_no_es_objeto():
    with pytest.raises(RespuestaInvalida):
        validar_respuesta(CAMPOS, ["x"])


# ---------------- cupo ----------------
@pytest.mark.parametrize(
    "antes, despues, cupo, esperado",
    [
        (0, 79, 100, (False, False)),
        (79, 80, 100, (True, False)),
        (50, 100, 100, (True, True)),
        (100, 100, 100, (False, False)),
        (0, 5, 0, (False, False)),
        (3, 4, 5, (True, False)),  # 80 % de 5 = 4
    ],
)
def test_avisos_de_cupo(antes, despues, cupo, esperado):
    assert avisos_de_cupo(antes, despues, cupo) == esperado
