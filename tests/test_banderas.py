# tests/test_banderas.py — Solo se permite la bandera del negocio (business.yaml → negocio.bandera)
# Caso real: pegada a otro emoji, el modelo a veces se equivoca de "letra" y
# escribe la bandera de otro país.

from agent.main import _normalizar_banderas


def test_bandera_equivocada_junto_a_otro_emoji():
    assert _normalizar_banderas("¡Justo a tiempo! 🎉🇰🇵 Este 31") == "¡Justo a tiempo! 🎉🇵🇪 Este 31"


def test_varias_banderas_equivocadas():
    for mala in ["🇹🇷", "🇫🇷", "🇧🇵", "🇹🇻", "🇹🇵", "🇯🇵", "🇻🇪"]:
        assert _normalizar_banderas(f"Pack Nacional {mala}") == "Pack Nacional 🇵🇪"


def test_bandera_correcta_no_cambia():
    texto = "– *Pack Nacional* 🇵🇪: 3 unidades → S/295 🎉🇵🇪"
    assert _normalizar_banderas(texto) == texto


def test_autocorreccion_se_colapsa():
    assert _normalizar_banderas("el Pack Nacional 🇯🇵... digo 🇵🇪\n\n¿Prefieres") == "el Pack Nacional 🇵🇪\n\n¿Prefieres"
    assert _normalizar_banderas("dos sabores 🎉🇻🇪 digo, 🎉🇵🇪:") == "dos sabores 🎉🇵🇪:"


def test_texto_sin_banderas():
    assert _normalizar_banderas("Hola 🌱 🙌") == "Hola 🌱 🙌"


def test_otra_bandera_configurada(negocio_test):
    # Otro país: se corrige hacia la bandera configurada
    negocio_test["negocio"]["bandera"] = "🇲🇽"
    assert _normalizar_banderas("Hecho en casa 🇵🇪") == "Hecho en casa 🇲🇽"
    assert _normalizar_banderas("🇨🇴... perdón 🇲🇽") == "🇲🇽"


def test_sin_bandera_configurada_no_toca_nada(negocio_test):
    negocio_test["negocio"]["bandera"] = ""
    assert _normalizar_banderas("Viajamos 🇯🇵 y 🇫🇷") == "Viajamos 🇯🇵 y 🇫🇷"
