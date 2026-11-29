# tests/test_celular_contacto.py — Tests del nuevo campo obligatorio "celular_contacto"

from agent.main import _extraer_tag_cliente, _CAMPOS_CLIENTE_VALIDOS
from agent.brain import construir_contexto_cliente


def test_celular_contacto_es_campo_valido():
    assert "celular_contacto" in _CAMPOS_CLIENTE_VALIDOS


def test_extraer_tag_cliente_incluye_celular_contacto():
    respuesta = (
        '[CLIENTE:{"nombre": "Juan Pérez", "dni": "12345678", '
        '"direccion": "Av. Central 123", "distrito": "Centro", '
        '"celular_contacto": "987654321"}] ¡Listo! Ya tengo tus datos 😊'
    )
    datos, limpia = _extraer_tag_cliente(respuesta)
    # Las claves "dni" y "distrito" del prompt se guardan como las columnas
    # genéricas "documento" y "zona" (ver sql/esquema_supabase.sql)
    assert datos == {
        "nombre": "Juan Pérez",
        "documento": "12345678",
        "direccion": "Av. Central 123",
        "zona": "Centro",
        "celular_contacto": "987654321",
    }
    assert "[CLIENTE:" not in limpia
    assert limpia == "¡Listo! Ya tengo tus datos 😊"


def test_extraer_tag_cliente_solo_celular_contacto_cliente_frecuente():
    respuesta = '[CLIENTE:{"celular_contacto": "912345678"}] Anotado, gracias 🙌'
    datos, limpia = _extraer_tag_cliente(respuesta)
    assert datos == {"celular_contacto": "912345678"}
    assert limpia == "Anotado, gracias 🙌"


def test_contexto_cliente_frecuente_sin_celular_pide_obligatorio():
    """Si falta el celular de contacto, la instrucción debe marcarlo obligatorio,
    NO tratarlo como opcional (a diferencia de email/cumpleaños)."""
    cliente = {"nombre": "Ana", "documento": "1", "direccion": "x", "zona": "y"}
    contexto = construir_contexto_cliente(cliente)
    assert "celular de contacto" in contexto.lower()
    linea_celular = next(l for l in contexto.splitlines() if "celular de contacto" in l.lower())
    # Debe marcarlo explícitamente como obligatorio (no como "opcional" sin calificar,
    # a diferencia de email/cumpleaños) — acepta la negación "no opcional".
    assert "obligatorio" in linea_celular.lower()
    assert "no opcional" in linea_celular.lower()


def test_contexto_cliente_frecuente_con_celular_no_lo_vuelve_a_pedir():
    cliente = {"nombre": "Ana", "documento": "1", "direccion": "x", "zona": "y", "celular_contacto": "987654321"}
    contexto = construir_contexto_cliente(cliente)
    assert "ya tenemos su celular de contacto registrado" in contexto.lower()


def test_contexto_cliente_no_revela_el_numero_real():
    """El contexto nunca debe filtrar el valor real del celular al modelo vía texto plano fuera de lo necesario."""
    cliente = {"nombre": "Ana", "documento": "1", "direccion": "x", "zona": "y", "celular_contacto": "987654321"}
    contexto = construir_contexto_cliente(cliente)
    assert "987654321" not in contexto


def test_extraer_tag_cliente_acepta_claves_genericas():
    datos, _ = _extraer_tag_cliente('[CLIENTE:{"documento": "123", "zona": "Norte", "otro": "x"}] ok')
    assert datos == {"documento": "123", "zona": "Norte"}
