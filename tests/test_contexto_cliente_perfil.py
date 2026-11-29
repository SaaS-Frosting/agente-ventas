# tests/test_contexto_cliente_perfil.py — El contexto de cliente solo afirma lo que de verdad tenemos
# Caso real: fila en `clientes` con es_frecuente=true pero sin nombre, documento ni
# dirección → el agente ofreció "tu dirección de siempre" sin tener ninguna.
# El nombre del documento sale de business.yaml (aquí "DNI", ver tests/conftest.py).

from agent.brain import construir_contexto_cliente


def test_perfil_vacio_no_ofrece_direccion_de_siempre():
    contexto = construir_contexto_cliente({"es_frecuente": True, "celular_contacto": "900000910"})
    assert "dirección de siempre" not in contexto.lower()
    assert "no tenemos su dirección" in contexto.lower()
    assert "ya los tenemos registrados" not in contexto.lower()


def test_perfil_vacio_pide_nombre_y_dni():
    contexto = construir_contexto_cliente({"es_frecuente": True})
    assert "no pidas nombre" not in contexto.lower()
    assert "nombre y dni" in contexto.lower()


def test_perfil_completo_usa_direccion_de_siempre_y_no_pide_datos():
    cliente = {"nombre": "Ana", "documento": "1", "direccion": "Av. Central 1", "zona": "Centro", "celular_contacto": "987654321"}
    contexto = construir_contexto_cliente(cliente)
    assert "¿enviamos a tu dirección de siempre?" in contexto.lower()
    assert "no pidas nombre, dni ni dirección de nuevo" in contexto.lower()
    assert "Av. Central" not in contexto  # nunca revela los datos reales


def test_con_direccion_sin_dni_ofrece_direccion_pero_pide_dni():
    contexto = construir_contexto_cliente({"nombre": "Ana", "direccion": "Av. Central 1", "zona": "Centro"})
    assert "¿enviamos a tu dirección de siempre?" in contexto.lower()
    assert "falta su dni" in contexto.lower()


def test_con_nombre_sin_direccion_pide_direccion():
    contexto = construir_contexto_cliente({"nombre": "Ana", "documento": "1"})
    assert "no tenemos su dirección" in contexto.lower()
    assert "no pidas nombre ni dni" in contexto.lower()


def test_usa_el_documento_configurado(negocio_test):
    negocio_test["cliente"]["documento_identidad"] = "RUT"
    contexto = construir_contexto_cliente({"es_frecuente": True})
    assert "nombre y RUT" in contexto and "DNI" not in contexto
