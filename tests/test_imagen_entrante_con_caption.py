# tests/test_imagen_entrante_con_caption.py — Descargar imagen entrante aunque traiga caption

import pytest
from unittest.mock import AsyncMock

from agent.providers.evolution import ProveedorEvolution


class FakeRequest:
    def __init__(self, payload):
        self._payload = payload

    async def json(self):
        return self._payload


def _payload_imagen(caption: str):
    return {
        "event": "messages.upsert",
        "data": {
            "key": {"remoteJid": "51999000111@s.whatsapp.net", "fromMe": False, "id": "MSG_IMG_1"},
            "pushName": "Cliente Test",
            "message": {"imageMessage": {"caption": caption, "mimetype": "image/jpeg"}},
        },
    }


async def test_imagen_con_caption_igual_se_descarga(monkeypatch):
    prov = ProveedorEvolution()
    monkeypatch.setattr(
        prov, "_descargar_imagen_base64",
        AsyncMock(return_value=("BASE64DEL_COMPROBANTE", "image/jpeg")),
    )

    msgs = await prov.parsear_webhook(FakeRequest(_payload_imagen("ya pagué 🙏")))

    assert len(msgs) == 1
    assert msgs[0].texto == "ya pagué 🙏"
    assert msgs[0].imagen_base64 == "BASE64DEL_COMPROBANTE"
    assert msgs[0].es_imagen is True


async def test_imagen_con_caption_y_descarga_fallida_usa_descriptor(monkeypatch):
    """Si la descarga falla, Claude debe seguir viendo que llegó una imagen (descriptor + caption)."""
    prov = ProveedorEvolution()
    monkeypatch.setattr(
        prov, "_descargar_imagen_base64",
        AsyncMock(return_value=None),
    )

    msgs = await prov.parsear_webhook(FakeRequest(_payload_imagen("ya pagué")))

    assert len(msgs) == 1
    assert msgs[0].imagen_base64 is None
    assert "📷" in msgs[0].texto
    assert "ya pagué" in msgs[0].texto


async def test_imagen_sin_caption_sigue_descargando(monkeypatch):
    prov = ProveedorEvolution()
    monkeypatch.setattr(
        prov, "_descargar_imagen_base64",
        AsyncMock(return_value=("BASE64X", "image/jpeg")),
    )

    msgs = await prov.parsear_webhook(FakeRequest(_payload_imagen("")))

    assert len(msgs) == 1
    assert msgs[0].imagen_base64 == "BASE64X"
