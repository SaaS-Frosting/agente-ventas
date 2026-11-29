# tests/test_comprobante_grupo_pagos.py — Reenvío de comprobantes al grupo de pagos

import os

import pytest
from unittest.mock import AsyncMock

import agent.main as main
from agent.providers.evolution import ProveedorEvolution


# ── Task 1: enviar_imagen desde base64 ──────────────────────────────────────

async def test_enviar_imagen_desde_base64_arma_payload_correcto(monkeypatch):
    prov = ProveedorEvolution()
    prov.api_key = "test-key"

    capturado = {}

    class FakeResp:
        status_code = 201
        text = "ok"

    async def fake_post(url, json=None, headers=None):
        capturado["url"] = url
        capturado["json"] = json
        return FakeResp()

    monkeypatch.setattr(prov.http_client, "post", fake_post)

    ok = await prov.enviar_imagen(
        "51999888777@s.whatsapp.net",
        caption="🧾 Comprobante de pago",
        media_base64="QkFTRTY0REFUQQ==",
        mimetype="image/png",
    )

    assert ok is True
    assert capturado["json"]["media"] == "QkFTRTY0REFUQQ=="
    assert capturado["json"]["mediatype"] == "image"
    assert capturado["json"]["mimetype"] == "image/png"
    assert capturado["json"]["caption"] == "🧾 Comprobante de pago"
    assert capturado["json"]["number"] == "51999888777"


# ── Task 3: parser del tag [COMPROBANTE] ────────────────────────────────────

def test_extraer_tag_comprobante_encuentra_y_limpia():
    encontrado, limpia = main._extraer_tag_comprobante(
        "¡Recibido! Ya lo pasé a validación 🙌 [COMPROBANTE]"
    )
    assert encontrado is True
    assert "[COMPROBANTE" not in limpia
    assert limpia == "¡Recibido! Ya lo pasé a validación 🙌"


def test_extraer_tag_comprobante_case_insensitive_y_con_espacios():
    encontrado, limpia = main._extraer_tag_comprobante("Listo [ comprobante ]")
    assert encontrado is True
    assert limpia == "Listo"


def test_extraer_tag_comprobante_sin_tag():
    encontrado, limpia = main._extraer_tag_comprobante("Mensaje normal")
    assert encontrado is False
    assert limpia == "Mensaje normal"


# ── Task 4: reenvío end-to-end al grupo de pagos ────────────────────

from agent.memory import inicializar_db, obtener_historial, limpiar_historial


@pytest.fixture(autouse=True)
async def _db():
    await inicializar_db()
    yield


@pytest.fixture
def _grupo(monkeypatch):
    monkeypatch.setattr(main, "GRUPO_PAGOS_ID", "120363000000000000@g.us")
    main._comprobantes_reenviados.clear()


async def _stub_comunes(monkeypatch, respuesta_agente):
    monkeypatch.setattr(main, "generar_respuesta", AsyncMock(return_value=respuesta_agente))
    monkeypatch.setattr(main, "_consultar_cliente_supabase", AsyncMock(return_value=None))


async def test_comprobante_se_reenvia_al_grupo_con_imagen(monkeypatch, _grupo):
    telefono = "51900001001@s.whatsapp.net"
    await limpiar_historial(telefono)
    await _stub_comunes(monkeypatch, "¡Recibido! Lo pasé a validación 🙌 [COMPROBANTE]")

    enviar_texto = AsyncMock(return_value=True)
    enviar_img = AsyncMock(return_value=True)
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", enviar_texto)
    monkeypatch.setattr(main.proveedor, "enviar_imagen", enviar_img)

    await main._procesar_mensaje_cliente(
        telefono, "ya pagué",
        imagenes_comprobante=[("B64COMPROBANTE", "image/jpeg", "IMG_A")],
        pushname="Juan Pérez",
    )

    # El cliente recibe el texto SIN el tag
    assert "[COMPROBANTE" not in enviar_texto.call_args[0][1]

    # La imagen se reenvió al grupo, con caption de identificación, sin monto
    enviar_img.assert_awaited_once()
    kwargs = enviar_img.call_args.kwargs
    assert enviar_img.call_args[0][0] == "120363000000000000@g.us"
    assert kwargs["media_base64"] == "B64COMPROBANTE"
    assert "Comprobante de pago" in kwargs["caption"]
    assert "51900001001" in kwargs["caption"]
    assert "Juan Pérez" in kwargs["caption"]
    assert "S/" not in kwargs["caption"]

    # El historial conserva el tag
    hist = await obtener_historial(telefono)
    assert any("[COMPROBANTE]" in m["content"] for m in hist if m["role"] == "assistant")


async def test_sin_tag_no_reenvia(monkeypatch, _grupo):
    telefono = "51900001002@s.whatsapp.net"
    await limpiar_historial(telefono)
    await _stub_comunes(monkeypatch, "Claro, te muestro las opciones 🌱")
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", AsyncMock(return_value=True))
    enviar_img = AsyncMock(return_value=True)
    monkeypatch.setattr(main.proveedor, "enviar_imagen", enviar_img)

    await main._procesar_mensaje_cliente(
        telefono, "hola",
        imagenes_comprobante=[("B64", "image/jpeg", "IMG_B")], pushname="Ana",
    )
    enviar_img.assert_not_awaited()


async def test_descarga_fallida_manda_aviso_de_texto_al_grupo(monkeypatch, _grupo):
    telefono = "51900001003@s.whatsapp.net"
    await limpiar_historial(telefono)
    await _stub_comunes(monkeypatch, "¡Recibido! 🙌 [COMPROBANTE]")

    enviar_texto = AsyncMock(return_value=True)
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", enviar_texto)
    monkeypatch.setattr(main.proveedor, "enviar_imagen", AsyncMock(return_value=True))

    await main._procesar_mensaje_cliente(
        telefono, "ya pagué",
        imagenes_comprobante=[(None, None, "IMG_C")], pushname="Pedro",
    )

    # Se mandó un texto al grupo pidiendo revisión manual
    llamadas_grupo = [c for c in enviar_texto.call_args_list if c[0][0] == "120363000000000000@g.us"]
    assert len(llamadas_grupo) == 1
    assert "no pudimos descargar la imagen" in llamadas_grupo[0][0][1]
    assert "51900001003" in llamadas_grupo[0][0][1]


async def test_dedup_no_reenvia_la_misma_imagen_dos_veces(monkeypatch, _grupo):
    telefono = "51900001004@s.whatsapp.net"
    await limpiar_historial(telefono)
    await _stub_comunes(monkeypatch, "¡Recibido! 🙌 [COMPROBANTE]")
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", AsyncMock(return_value=True))
    enviar_img = AsyncMock(return_value=True)
    monkeypatch.setattr(main.proveedor, "enviar_imagen", enviar_img)

    for _ in range(2):
        await main._procesar_mensaje_cliente(
            telefono, "ya pagué",
            imagenes_comprobante=[("B64", "image/jpeg", "IMG_DUP")], pushname="Luis",
        )

    assert enviar_img.await_count == 1


async def test_dos_comprobantes_distintos_del_mismo_cliente_si_se_reenvian(monkeypatch, _grupo):
    # Pagos en partes: dos comprobantes con mensaje_id distinto SÍ pasan ambos.
    telefono = "51900001006@s.whatsapp.net"
    await limpiar_historial(telefono)
    await _stub_comunes(monkeypatch, "¡Recibido! 🙌 [COMPROBANTE]")
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", AsyncMock(return_value=True))
    enviar_img = AsyncMock(return_value=True)
    monkeypatch.setattr(main.proveedor, "enviar_imagen", enviar_img)

    for mid in ("IMG_P1", "IMG_P2"):
        await main._procesar_mensaje_cliente(
            telefono, "ya pagué otra parte",
            imagenes_comprobante=[("B64", "image/jpeg", mid)], pushname="Marta",
        )

    assert enviar_img.await_count == 2


async def test_dos_comprobantes_en_el_mismo_turno_se_reenvian_ambos(monkeypatch, _grupo):
    # FIX 1: dos imágenes agrupadas en un turno de debounce → 1 [COMPROBANTE]
    # del agente, pero ambas imágenes deben llegar al grupo de pagos.
    telefono = "51900001007@s.whatsapp.net"
    await limpiar_historial(telefono)
    await _stub_comunes(monkeypatch, "[COMPROBANTE]")
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", AsyncMock(return_value=True))
    enviar_img = AsyncMock(return_value=True)
    monkeypatch.setattr(main.proveedor, "enviar_imagen", enviar_img)

    await main._procesar_mensaje_cliente(
        telefono, "ya pagué",
        imagenes_comprobante=[
            ("B64_1", "image/jpeg", "IMG_1"),
            ("B64_2", "image/jpeg", "IMG_2"),
        ],
        pushname="Nora",
    )

    assert enviar_img.await_count == 2
    enviados = [c.kwargs["media_base64"] for c in enviar_img.call_args_list]
    assert enviados == ["B64_1", "B64_2"]


async def test_lid_con_respuesta_solo_tag_no_dispara_falsa_alarma(monkeypatch, _grupo):
    # Guard de respuesta vacía: un @lid cuyo turno solo produce "[COMPROBANTE]"
    # NO debe caer en la rama de fallo de envío (_notificar_admins "contáctalo
    # manualmente"). El comprobante sí se reenvía al grupo.
    telefono = "99887766554433@lid"
    await limpiar_historial(telefono)
    await _stub_comunes(monkeypatch, "[COMPROBANTE]")

    enviar_texto = AsyncMock(return_value=True)
    enviar_img = AsyncMock(return_value=True)
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", enviar_texto)
    monkeypatch.setattr(main.proveedor, "enviar_imagen", enviar_img)
    notificar = AsyncMock()
    monkeypatch.setattr(main, "_notificar_admins", notificar)

    await main._procesar_mensaje_cliente(
        telefono, "ya pagué",
        imagenes_comprobante=[("B64", "image/jpeg", "IMG_LID")], pushname="Cliente Lid",
    )

    # Ninguna alerta de "no se pudo responder" (la única permitida es la de
    # pago sin venta registrada: este turno no trajo [VENTA:])
    textos = [c.args[0] for c in notificar.call_args_list]
    assert not any("No se pudo responder" in t for t in textos)
    assert all("Pago recibido sin venta registrada" in t for t in textos)
    enviar_img.assert_awaited_once()
    assert enviar_img.call_args[0][0] == "120363000000000000@g.us"
    # @lid sin número resoluble → el caption lo avisa explícitamente
    assert "sin número visible" in enviar_img.call_args.kwargs["caption"]


async def test_comprobante_sin_imagen_en_el_turno_no_avisa_al_grupo(monkeypatch, _grupo):
    # FIX 2: [COMPROBANTE] en un turno de solo texto (sin imagen entrante) →
    # nada que reenviar, sin falsa alarma de "no pudimos descargar la imagen".
    telefono = "51900001008@s.whatsapp.net"
    await limpiar_historial(telefono)
    await _stub_comunes(monkeypatch, "Sí, ya lo tenemos [COMPROBANTE]")
    enviar_texto = AsyncMock(return_value=True)
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", enviar_texto)
    enviar_img = AsyncMock(return_value=True)
    monkeypatch.setattr(main.proveedor, "enviar_imagen", enviar_img)

    await main._procesar_mensaje_cliente(
        telefono, "¿lo recibiste?", imagenes_comprobante=[], pushname="Iván",
    )

    enviar_img.assert_not_awaited()
    llamadas_grupo = [c for c in enviar_texto.call_args_list if c[0][0] == "120363000000000000@g.us"]
    assert llamadas_grupo == []


async def test_grupo_sin_configurar_no_rompe(monkeypatch):
    monkeypatch.setattr(main, "GRUPO_PAGOS_ID", "")
    main._comprobantes_reenviados.clear()
    telefono = "51900001005@s.whatsapp.net"
    await limpiar_historial(telefono)
    await _stub_comunes(monkeypatch, "¡Recibido! 🙌 [COMPROBANTE]")
    enviar_texto = AsyncMock(return_value=True)
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", enviar_texto)
    enviar_img = AsyncMock(return_value=True)
    monkeypatch.setattr(main.proveedor, "enviar_imagen", enviar_img)

    await main._procesar_mensaje_cliente(
        telefono, "ya pagué",
        imagenes_comprobante=[("B64", "image/jpeg", "IMG_E")], pushname="Sofía",
    )

    enviar_img.assert_not_awaited()
    # El cliente igual recibió su confirmación
    assert enviar_texto.await_count >= 1


# ── Step 4-5: smoke tests del prompt con la API real (SKIP sin API key) ──
# Verifican la detección del agente contra comprobantes de ejemplo (imágenes sintéticas)
# y contra una foto que NO es comprobante (falso positivo = foto random al grupo).

import base64 as _base64
import pathlib as _pathlib

_FIXTURES = _pathlib.Path(__file__).parent / "fixtures"
_MIME = {".webp": "image/webp", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}


def _cargar_fixture(nombre: str) -> tuple[str, str]:
    """Devuelve (base64, mediatype) de una imagen en tests/fixtures/."""
    ruta = _FIXTURES / nombre
    if not ruta.exists():
        pytest.skip(f"falta {ruta}")
    return _base64.b64encode(ruta.read_bytes()).decode(), _MIME[ruta.suffix.lower()]


@pytest.mark.skipif(not os.getenv("ANTHROPIC_API_KEY", "").startswith("sk-ant-"), reason="requiere API key real")
@pytest.mark.parametrize("fixture", ["comprobante_yape.webp", "comprobante_plin.png"])
async def test_prompt_emite_tag_ante_comprobante_real(fixture):
    """Con la API real: un comprobante de pago (billetera digital) debe producir [COMPROBANTE]."""
    from agent.brain import generar_respuesta
    b64, mime = _cargar_fixture(fixture)
    resp = await generar_respuesta(
        "ya pagué", [], cliente=None, imagen_base64=b64, imagen_mediatype=mime,
    )
    assert "[COMPROBANTE]" in resp


@pytest.mark.skipif(not os.getenv("ANTHROPIC_API_KEY", "").startswith("sk-ant-"), reason="requiere API key real")
async def test_prompt_no_emite_tag_ante_foto_producto():
    """Con la API real: una foto de producto (producto) NO debe producir [COMPROBANTE]."""
    from agent.brain import generar_respuesta
    b64, mime = _cargar_fixture("foto_producto.png")
    resp = await generar_respuesta(
        "tienen este?", [], cliente=None, imagen_base64=b64, imagen_mediatype=mime,
    )
    assert "[COMPROBANTE]" not in resp
