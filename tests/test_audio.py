# tests/test_audio.py — Notas de voz del cliente: se transcriben a texto paral agente.
# Si no hay clave o algo falla, queda el aviso genérico y el agente pide que lo escriban.

import base64
import pytest
from unittest.mock import AsyncMock, MagicMock
from fastapi import Request

import agent.transcripcion as transcripcion
from agent.providers.evolution import ProveedorEvolution

GENERICO = "🎵 [El cliente envió un audio]"


def _request(mensaje, propio=False):
    req = MagicMock(spec=Request)
    req.json = AsyncMock(return_value={
        "event": "messages.upsert",
        "data": {"key": {"fromMe": propio, "remoteJid": "51911111111@s.whatsapp.net", "id": "A1"}, "message": mensaje},
    })
    return req


def _audio(segundos=12):
    return {"audioMessage": {"mimetype": "audio/ogg; codecs=opus", "seconds": segundos}}


@pytest.fixture
def proveedor(monkeypatch):
    p = ProveedorEvolution()
    p.api_key = "k"
    monkeypatch.setattr(p, "_descargar_imagen_base64", AsyncMock(return_value=("QUJD", "audio/ogg; codecs=opus")))
    return p


async def test_audio_se_transcribe_y_no_es_imagen(proveedor, monkeypatch):
    monkeypatch.setattr(transcripcion, "transcribir_audio", AsyncMock(return_value="quiero dos macetas medianas"))
    msgs = await proveedor.parsear_webhook(_request(_audio()))
    assert msgs[0].texto == '🎤 [Audio del cliente]: "quiero dos macetas medianas"'
    assert msgs[0].es_imagen is False
    assert msgs[0].imagen_base64 is None


@pytest.mark.parametrize("descarga, texto", [
    (None, "hola"),                    # falló la descarga
    (("QUJD", "audio/ogg"), None),     # falló la transcripción
    (("QUJD", "audio/ogg"), ""),       # audio sin voz
])
async def test_si_algo_falla_queda_el_aviso_generico(proveedor, monkeypatch, descarga, texto):
    monkeypatch.setattr(proveedor, "_descargar_imagen_base64", AsyncMock(return_value=descarga))
    monkeypatch.setattr(transcripcion, "transcribir_audio", AsyncMock(return_value=texto))
    msgs = await proveedor.parsear_webhook(_request(_audio()))
    assert msgs[0].texto == GENERICO


async def test_audio_del_vendedor_no_se_descarga(proveedor):
    msgs = await proveedor.parsear_webhook(_request(_audio(), propio=True))
    proveedor._descargar_imagen_base64.assert_not_awaited()
    assert msgs[0].texto == GENERICO


async def test_audio_muy_largo_no_se_transcribe(proveedor, monkeypatch):
    transcribir = AsyncMock(return_value="x")
    monkeypatch.setattr(transcripcion, "transcribir_audio", transcribir)
    msgs = await proveedor.parsear_webhook(_request(_audio(segundos=transcripcion.AUDIO_MAX_SEGUNDOS + 1)))
    transcribir.assert_not_awaited()
    assert msgs[0].texto == GENERICO


# ── Llamada al servicio ─────────────────────────────────────────────────────

class _Resp:
    def __init__(self, status_code, cuerpo):
        self.status_code, self._cuerpo, self.text = status_code, cuerpo, str(cuerpo)

    def json(self):
        return self._cuerpo


def _cliente_falso(monkeypatch, resp=None, error=None):
    llamadas = []

    class Cliente:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, **kwargs):
            llamadas.append((url, kwargs))
            if error:
                raise error
            return resp

    monkeypatch.setattr(transcripcion.httpx, "AsyncClient", Cliente)
    return llamadas


async def test_transcribir_envia_el_audio_en_espanol(monkeypatch):
    monkeypatch.setattr(transcripcion, "TRANSCRIPCION_API_KEY", "clave")
    llamadas = _cliente_falso(monkeypatch, _Resp(200, {"text": "  dos macetas  "}))
    b64 = base64.b64encode(b"ogg").decode()
    assert await transcripcion.transcribir_audio(b64, "audio/ogg; codecs=opus") == "dos macetas"
    url, kwargs = llamadas[0]
    assert url == transcripcion.TRANSCRIPCION_URL
    assert kwargs["headers"]["Authorization"] == "Bearer clave"
    assert kwargs["files"]["file"] == ("audio.ogg", b"ogg", "audio/ogg")
    assert kwargs["data"]["language"] == "es"
    assert kwargs["data"]["model"] == transcripcion.TRANSCRIPCION_MODELO
    # Con una pista de vocabulario Whisper inventó orígenes en audios sin voz clara
    assert "prompt" not in kwargs["data"]


@pytest.mark.parametrize("texto", [
    "Gracias por ver el video. Gracias. Gracias.",
    "¡Suscríbete al canal!",
    "Subtítulos realizados por la comunidad de Amara.org",
])
async def test_frases_que_whisper_inventa_cuentan_como_sin_voz(monkeypatch, texto):
    monkeypatch.setattr(transcripcion, "TRANSCRIPCION_API_KEY", "clave")
    _cliente_falso(monkeypatch, _Resp(200, {"text": texto}))
    assert await transcripcion.transcribir_audio("QUJD", "audio/ogg") == ""


async def test_gracias_real_del_cliente_se_conserva(monkeypatch):
    monkeypatch.setattr(transcripcion, "TRANSCRIPCION_API_KEY", "clave")
    _cliente_falso(monkeypatch, _Resp(200, {"text": "Muchas gracias, ya te pagué"}))
    assert await transcripcion.transcribir_audio("QUJD", "audio/ogg") == "Muchas gracias, ya te pagué"


async def test_sin_clave_no_llama_al_servicio(monkeypatch):
    monkeypatch.setattr(transcripcion, "TRANSCRIPCION_API_KEY", "")
    llamadas = _cliente_falso(monkeypatch, _Resp(200, {"text": "x"}))
    assert await transcripcion.transcribir_audio("QUJD", "audio/ogg") is None
    assert llamadas == []


@pytest.mark.parametrize("resp, error", [
    (_Resp(401, {"error": "clave"}), None),
    (None, TimeoutError("lento")),
])
async def test_error_del_servicio_retorna_none(monkeypatch, resp, error):
    monkeypatch.setattr(transcripcion, "TRANSCRIPCION_API_KEY", "clave")
    _cliente_falso(monkeypatch, resp, error)
    assert await transcripcion.transcribir_audio("QUJD", "audio/ogg") is None
