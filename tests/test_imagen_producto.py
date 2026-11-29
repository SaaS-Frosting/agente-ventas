# tests/test_imagen_producto.py — Envío de fotos de producto vía tag [IMAGEN:clave]
#
# El agente escribe [IMAGEN:catalogo] en su respuesta → el sistema quita el tag
# del texto (invisible para el cliente) y manda la foto justo después del mensaje.

import pytest
from unittest.mock import AsyncMock

import agent.main as main
from agent.tools import obtener_ruta_imagen
from agent.memory import inicializar_db, obtener_historial, limpiar_historial


@pytest.fixture(autouse=True)
async def setup_db():
    await inicializar_db()
    yield


# ── Parser del tag ──────────────────────────────────────────────────────────

def test_extraer_tag_imagen_encuentra_y_limpia():
    clave, limpia = main._extraer_tag_imagen("Aquí va el catálogo 🌱 [IMAGEN:catalogo]")
    assert clave == "catalogo"
    assert "[IMAGEN" not in limpia
    assert limpia == "Aquí va el catálogo 🌱"


def test_extraer_tag_imagen_sin_tag():
    clave, limpia = main._extraer_tag_imagen("Mensaje normal sin tag")
    assert clave is None
    assert limpia == "Mensaje normal sin tag"


def test_obtener_ruta_imagen_clave_desconocida():
    assert obtener_ruta_imagen("no_existe") is None


# ── Wiring end-to-end en _procesar_mensaje_cliente ──────────────────────────

async def test_agente_pide_imagen_se_envia_y_el_tag_no_llega_al_cliente(monkeypatch, tmp_path, negocio_test):
    telefono = "51900000701@s.whatsapp.net"
    await limpiar_historial(telefono)

    # Foto de prueba en disco + registro apuntando a ella
    foto = tmp_path / "catalogo.png"
    foto.write_bytes(b"\xff\xd8\xff\xe0JFIFdata")
    negocio_test["imagenes"] = {"catalogo": str(foto)}  # business.yaml → imagenes

    monkeypatch.setattr(
        main, "generar_respuesta",
        AsyncMock(return_value="El Pack Hogar trae 5 macetas, S/260 🙌 [IMAGEN:catalogo]"),
    )
    monkeypatch.setattr(main, "_consultar_cliente_supabase", AsyncMock(return_value=None))
    enviar_texto = AsyncMock(return_value=True)
    enviar_img = AsyncMock(return_value=True)
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", enviar_texto)
    monkeypatch.setattr(main.proveedor, "enviar_imagen", enviar_img)

    await main._procesar_mensaje_cliente(telefono, "info del pack hogar")

    # El texto enviado al cliente NO lleva el tag
    texto_enviado = enviar_texto.call_args[0][1]
    assert "[IMAGEN" not in texto_enviado
    assert "Pack Hogar" in texto_enviado

    # La imagen se mandó con la ruta resuelta del registro
    enviar_img.assert_awaited_once()
    assert enviar_img.call_args[0][0] == telefono
    assert enviar_img.call_args[0][1] == str(foto)

    # El historial SÍ conserva el tag (para que el agente sepa que ya mandó la
    # foto en el siguiente turno y no la repita)
    hist = await obtener_historial(telefono)
    assert any("[IMAGEN:catalogo]" in m["content"] for m in hist if m["role"] == "assistant")


async def test_tag_con_clave_desconocida_no_rompe_ni_envia_imagen(monkeypatch):
    telefono = "51900000702@s.whatsapp.net"
    await limpiar_historial(telefono)

    monkeypatch.setattr(
        main, "generar_respuesta",
        AsyncMock(return_value="Mira esto [IMAGEN:no_existe_xyz]"),
    )
    monkeypatch.setattr(main, "_consultar_cliente_supabase", AsyncMock(return_value=None))
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", AsyncMock(return_value=True))
    enviar_img = AsyncMock(return_value=True)
    monkeypatch.setattr(main.proveedor, "enviar_imagen", enviar_img)

    await main._procesar_mensaje_cliente(telefono, "hola")

    enviar_img.assert_not_awaited()
