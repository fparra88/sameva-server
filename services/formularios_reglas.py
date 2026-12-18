"""
Reglas puras de los formularios (sin base ni red).

- `FORMS_TENANTS`: quién tiene el servicio y con qué cupo.
- Definición de un formulario (`campos`): validación y normalización.
- Respuesta: validación contra esa definición.

`frontend/src/lib/formularios.ts` replica los límites y mensajes de la definición y
de la respuesta: mantener ambos y sus tests (`test_formularios_reglas.py` /
`formularios.test.ts`) sincronizados.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any
from uuid import UUID

MAX_CAMPOS = 30
MAX_ETIQUETA = 120
MAX_AYUDA = 200
MAX_OPCIONES = 30
MAX_OPCION = 80
MAX_TEXTO = 500
MAX_PARRAFO = 4000
MAX_BYTES_RESPUESTA = 32_000
TIPOS = ("texto", "parrafo", "numero", "email", "telefono", "opcion", "multiple", "fecha", "si_no")
TIPOS_CON_OPCIONES = ("opcion", "multiple")

_ID_CAMPO = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_TELEFONO = re.compile(r"^\+?[0-9][0-9 ()\-.]{5,24}$")

TEXTO_DECLARACION_VERSION = "2026-12-v1"


# ------------------------------------------------------------
# FORMS_TENANTS
# ------------------------------------------------------------
def parsear_tenants_formularios(valor: str | None) -> dict[UUID, int]:
    """
    "<uuid>:<cupo>,<uuid>:<cupo>" -> {uuid: cupo}. Vacío = {}. ValueError si hay un
    UUID inválido, un cupo que no sea entero >= 0 o un negocio repetido.
    """
    resultado: dict[UUID, int] = {}
    for trozo in (valor or "").split(","):
        trozo = trozo.strip()
        if not trozo:
            continue
        if ":" not in trozo:
            raise ValueError("FORMS_TENANTS: cada elemento debe ser <uuid>:<cupo>")
        crudo_id, crudo_cupo = (p.strip() for p in trozo.split(":", 1))
        try:
            tenant = UUID(crudo_id)
        except ValueError as e:
            raise ValueError("FORMS_TENANTS: UUID inválido") from e
        if not crudo_cupo.isascii() or not crudo_cupo.isdigit():
            raise ValueError("FORMS_TENANTS: el cupo debe ser un entero >= 0")
        if tenant in resultado:
            raise ValueError("FORMS_TENANTS: negocio repetido")
        resultado[tenant] = int(crudo_cupo)
    return resultado


# ------------------------------------------------------------
# Definición
# ------------------------------------------------------------
class DefinicionInvalida(ValueError):
    """La definición de campos no cumple las reglas (mensaje en español para el portal)."""


def _texto(valor: Any, maximo: int, nombre: str, obligatorio: bool = True) -> str:
    if valor is None:
        valor = ""
    if not isinstance(valor, str):
        raise DefinicionInvalida(f"{nombre} debe ser texto")
    limpio = valor.strip()
    if obligatorio and not limpio:
        raise DefinicionInvalida(f"{nombre} no puede estar vacío")
    if len(limpio) > maximo:
        raise DefinicionInvalida(f"{nombre} no puede pasar de {maximo} caracteres")
    return limpio


def normalizar_definicion(campos: Any) -> list[dict[str, Any]]:
    """Valida la lista de campos y la devuelve limpia (solo las claves conocidas)."""
    if not isinstance(campos, list):
        raise DefinicionInvalida("Los campos deben ser una lista")
    if len(campos) > MAX_CAMPOS:
        raise DefinicionInvalida(f"Un formulario admite hasta {MAX_CAMPOS} campos")
    limpios: list[dict[str, Any]] = []
    vistos: set[str] = set()
    for i, c in enumerate(campos, start=1):
        if not isinstance(c, dict):
            raise DefinicionInvalida(f"El campo {i} no es válido")
        cid = c.get("id")
        if not isinstance(cid, str) or not _ID_CAMPO.fullmatch(cid):
            raise DefinicionInvalida(f"El campo {i} tiene un identificador no válido")
        if cid in vistos:
            raise DefinicionInvalida("Hay dos campos con el mismo identificador")
        vistos.add(cid)
        tipo = c.get("tipo")
        if tipo not in TIPOS:
            raise DefinicionInvalida(f"El campo {i} tiene un tipo no permitido")
        campo: dict[str, Any] = {
            "id": cid,
            "tipo": tipo,
            "etiqueta": _texto(c.get("etiqueta"), MAX_ETIQUETA, f"La etiqueta del campo {i}"),
            "obligatorio": bool(c.get("obligatorio", False)),
        }
        ayuda = _texto(c.get("ayuda"), MAX_AYUDA, f"La ayuda del campo {i}", obligatorio=False)
        if ayuda:
            campo["ayuda"] = ayuda
        if tipo in TIPOS_CON_OPCIONES:
            ops = c.get("opciones")
            if not isinstance(ops, list) or not ops:
                raise DefinicionInvalida(f"El campo {i} necesita al menos una opción")
            if len(ops) > MAX_OPCIONES:
                raise DefinicionInvalida(f"El campo {i} admite hasta {MAX_OPCIONES} opciones")
            lista = [_texto(o, MAX_OPCION, f"Una opción del campo {i}") for o in ops]
            if len(set(lista)) != len(lista):
                raise DefinicionInvalida(f"El campo {i} tiene opciones repetidas")
            campo["opciones"] = lista
        limpios.append(campo)
    return limpios


# ------------------------------------------------------------
# Respuesta
# ------------------------------------------------------------
class RespuestaInvalida(ValueError):
    """`errores` = {id_campo | '_': mensaje}. El portal público los muestra junto a cada campo."""

    def __init__(self, errores: dict[str, str]):
        super().__init__("Respuesta no válida")
        self.errores = errores


def validar_respuesta(campos: list[dict[str, Any]], datos: Any) -> dict[str, Any]:
    """
    Valida `datos` ({id_campo: valor}) contra la definición y devuelve el dict limpio.
    Campos desconocidos = error. Los opcionales vacíos no se guardan.
    """
    if not isinstance(datos, dict):
        raise RespuestaInvalida({"_": "Respuesta no válida"})
    errores: dict[str, str] = {}
    conocidos = {c["id"] for c in campos}
    for extra in datos:
        if extra not in conocidos:
            errores["_"] = "La respuesta trae campos que el formulario no tiene"
            break

    limpio: dict[str, Any] = {}
    for c in campos:
        cid, tipo = c["id"], c["tipo"]
        valor = datos.get(cid)
        vacio = valor is None or (isinstance(valor, str) and not valor.strip()) or valor == []
        if vacio:
            if c.get("obligatorio"):
                errores[cid] = "Este campo es obligatorio"
            continue
        try:
            limpio[cid] = _validar_valor(c, tipo, valor)
        except ValueError as e:
            errores[cid] = str(e)

    if not errores and len(repr(limpio).encode("utf-8")) > MAX_BYTES_RESPUESTA:
        errores["_"] = "La respuesta es demasiado grande"
    if errores:
        raise RespuestaInvalida(errores)
    return limpio


def _validar_valor(campo: dict[str, Any], tipo: str, valor: Any) -> Any:
    if tipo in ("texto", "parrafo", "email", "telefono", "fecha"):
        if not isinstance(valor, str):
            raise ValueError("Valor no válido")
        v = valor.strip()
        maximo = MAX_PARRAFO if tipo == "parrafo" else MAX_TEXTO
        if len(v) > maximo:
            raise ValueError(f"Máximo {maximo} caracteres")
        if tipo == "email" and not _EMAIL.fullmatch(v):
            raise ValueError("Correo no válido")
        if tipo == "telefono" and not _TELEFONO.fullmatch(v):
            raise ValueError("Teléfono no válido")
        if tipo == "fecha":
            try:
                date.fromisoformat(v)
            except ValueError as e:
                raise ValueError("Fecha no válida (AAAA-MM-DD)") from e
        return v
    if tipo == "numero":
        if isinstance(valor, bool) or not isinstance(valor, (int, float, str)):
            raise ValueError("Número no válido")
        try:
            n = float(str(valor).strip().replace(",", "."))
        except ValueError as e:
            raise ValueError("Número no válido") from e
        if n != n or n in (float("inf"), float("-inf")) or abs(n) > 1e12:
            raise ValueError("Número no válido")
        return int(n) if n == int(n) else n
    if tipo == "si_no":
        if isinstance(valor, bool):
            return valor
        if valor in ("si", "sí", "true"):
            return True
        if valor in ("no", "false"):
            return False
        raise ValueError("Responde sí o no")
    if tipo == "opcion":
        if not isinstance(valor, str) or valor not in campo["opciones"]:
            raise ValueError("Opción no válida")
        return valor
    if tipo == "multiple":
        if not isinstance(valor, list) or not all(isinstance(x, str) for x in valor):
            raise ValueError("Selección no válida")
        if any(x not in campo["opciones"] for x in valor) or len(set(valor)) != len(valor):
            raise ValueError("Selección no válida")
        return valor
    raise ValueError("Tipo no válido")  # pragma: no cover


# ------------------------------------------------------------
# Cupo
# ------------------------------------------------------------
def avisos_de_cupo(usado_antes: int, usado_despues: int, cupo: int) -> tuple[bool, bool]:
    """(cruzó el 80 %, llegó al 100 %) al pasar de `usado_antes` a `usado_despues`. Cupo 0 = nada."""
    if cupo <= 0:
        return False, False
    umbral = -(-cupo * 80 // 100)  # techo
    return usado_antes < umbral <= usado_despues, usado_antes < cupo <= usado_despues
