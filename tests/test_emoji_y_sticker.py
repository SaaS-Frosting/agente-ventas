# tests/test_emoji_y_sticker.py — Emojis sueltos y stickers entrantes (incidente 20/10/2026)
#
# Un cliente mandó solo "🫶" tras pagar y el agente respondió "no entendí": brain.py
# cortaba todo mensaje de < 2 caracteres. Y los stickers llegaban como un aviso
# genérico sin saber qué mostraban.

import pytest
from unittest.mock import AsyncMock

import agent.brain as brain
from agent.providers.evolution import ProveedorEvolution


class FakeRequest:
    def __init__(self, payload):
        self._payload = payload

    async def json(self):
        return self._payload


def _payload(message: dict, from_me: bool = False):
    return {
        "event": "messages.upsert",
        "data": {
            "key": {"remoteJid": "51999000111@s.whatsapp.net", "fromMe": from_me, "id": "MSG_1"},
            "pushName": "Cliente Test",
            "message": message,
        },
    }


# ───────────────────────────── emojis ─────────────────────────────

@pytest.mark.parametrize("emoji", ["🫶", "👍", "😊", "k"])
async def test_mensaje_de_un_caracter_llega_a_claude(monkeypatch, emoji):
    """Un emoji de 1 solo carácter ya no recibe el fallback 'no entendí'."""
    llamada = AsyncMock(side_effect=RuntimeError("llegó a la API"))
    monkeypatch.setattr(brain.client.messages, "create", llamada)
    monkeypatch.setattr(brain, "obtener_mensaje_error", lambda: "ERROR")

    respuesta = await brain.generar_respuesta(emoji, [])

    assert llamada.await_count == 1
    assert respuesta == "ERROR"  # llegó a Claude (y el mock falló), no al fallback


@pytest.mark.parametrize("vacio", ["", "   ", "\n"])
async def test_mensaje_vacio_sigue_usando_fallback(monkeypatch, vacio):
    llamada = AsyncMock()
    monkeypatch.setattr(brain.client.messages, "create", llamada)
    monkeypatch.setattr(brain, "obtener_mensaje_fallback", lambda: "FALLBACK")

    assert await brain.generar_respuesta(vacio, []) == "FALLBACK"
    assert llamada.await_count == 0


# ───────────────────────────── stickers ─────────────────────────────

async def test_sticker_se_describe_en_texto_y_no_es_imagen(monkeypatch):
    prov = ProveedorEvolution()
    monkeypatch.setattr(prov, "_descargar_imagen_base64", AsyncMock(return_value=("B64STICKER", "image/webp")))
    describir = AsyncMock(return_value='carita sonriente con "Gracias", agradecimiento')
    monkeypatch.setattr(brain, "describir_sticker", describir)

    msgs = await prov.parsear_webhook(FakeRequest(_payload({"stickerMessage": {"mimetype": "image/webp"}})))

    assert len(msgs) == 1
    assert msgs[0].texto == '🏷️ [El cliente envió un sticker: carita sonriente con "Gracias", agradecimiento]'
    # Nunca debe viajar como imagen: así no se trata como comprobante ni se reenvía al grupo de pagos
    assert msgs[0].es_imagen is False
    assert msgs[0].imagen_base64 is None
    describir.assert_awaited_once_with("B64STICKER", "image/webp")


async def test_sticker_con_descarga_fallida_usa_descriptor_generico(monkeypatch):
    prov = ProveedorEvolution()
    monkeypatch.setattr(prov, "_descargar_imagen_base64", AsyncMock(return_value=None))

    msgs = await prov.parsear_webhook(FakeRequest(_payload({"stickerMessage": {"mimetype": "image/webp"}})))

    assert msgs[0].texto == "🏷️ [El cliente envió un sticker]"


async def test_sticker_con_descripcion_fallida_usa_descriptor_generico(monkeypatch):
    prov = ProveedorEvolution()
    monkeypatch.setattr(prov, "_descargar_imagen_base64", AsyncMock(return_value=("B64", "image/webp")))
    monkeypatch.setattr(brain, "describir_sticker", AsyncMock(return_value=None))

    msgs = await prov.parsear_webhook(FakeRequest(_payload({"stickerMessage": {"mimetype": "image/webp"}})))

    assert msgs[0].texto == "🏷️ [El cliente envió un sticker]"


async def test_sticker_saliente_no_se_descarga(monkeypatch):
    """Los stickers que manda el propio número no gastan una llamada a Haiku."""
    prov = ProveedorEvolution()
    descarga = AsyncMock(return_value=("B64", "image/webp"))
    monkeypatch.setattr(prov, "_descargar_imagen_base64", descarga)

    await prov.parsear_webhook(FakeRequest(_payload({"stickerMessage": {"mimetype": "image/webp"}}, from_me=True)))

    assert descarga.await_count == 0


async def test_describir_sticker_formato_no_imagen_retorna_none(monkeypatch):
    """Stickers Lottie (application/was) no son imagen: no se llama a la API."""
    llamada = AsyncMock()
    monkeypatch.setattr(brain.client.messages, "create", llamada)

    assert await brain.describir_sticker("xxx", "application/was") is None
    assert llamada.await_count == 0
