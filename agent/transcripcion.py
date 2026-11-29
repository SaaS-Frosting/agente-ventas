# agent/transcripcion.py — Convierte las notas de voz del cliente en texto

"""
La API de Claude no recibe audio, así que Groq (plan gratuito) lo transcribe y
el agente recibe el texto, que además queda en el historial.

Usa el formato de transcripción compatible con OpenAI; cambiar de servicio es
cambiar TRANSCRIPCION_URL y TRANSCRIPCION_MODELO en el .env.
Sin TRANSCRIPCION_API_KEY no se transcribe y el agente pide que lo escriban.
"""

import base64
import logging
import os
import re

import httpx
from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger("agente_ventas")

TRANSCRIPCION_API_KEY = os.getenv("TRANSCRIPCION_API_KEY", "")
TRANSCRIPCION_URL = os.getenv("TRANSCRIPCION_URL", "https://api.groq.com/openai/v1/audio/transcriptions")
TRANSCRIPCION_MODELO = os.getenv("TRANSCRIPCION_MODELO", "whisper-large-v3-turbo")
# Idioma de los audios (código ISO 639-1, ej. "es", "en", "pt"). Default: "es".
# Vacío (TRANSCRIPCION_IDIOMA=) = autodetección: no se envía el campo "language".
TRANSCRIPCION_IDIOMA = os.getenv("TRANSCRIPCION_IDIOMA", "es").strip()

# Los audios reales rara vez pasan de ~3 min; más de esto mejor lo atiende un humano
AUDIO_MAX_SEGUNDOS = int(os.getenv("AUDIO_MAX_SEGUNDOS", "300"))

# Frases que Whisper inventa con ruido o música; ninguna la diría un cliente.
# (No se le pasa vocabulario del negocio: probado con audios reales, lo repetía
# en audios sin voz clara e inventaba pedidos.)
_FRASES_INVENTADAS = re.compile(
    r"gracias por ver|suscr[ií]bete|subt[ií]tulos? (realizados|por|de)|amara\.org",
    re.IGNORECASE,
)


def _datos_formulario() -> dict:
    """Campos del formulario: el modelo y, si está configurado, el idioma."""
    datos = {"model": TRANSCRIPCION_MODELO}
    if TRANSCRIPCION_IDIOMA:
        datos["language"] = TRANSCRIPCION_IDIOMA
    return datos


async def transcribir_audio(audio_base64: str, mediatype: str | None) -> str | None:
    """Retorna el texto del audio, "" si no tiene voz, o None si no se pudo transcribir."""
    if not TRANSCRIPCION_API_KEY:
        return None
    # "audio/ogg; codecs=opus" → "audio/ogg" (WhatsApp manda las notas de voz en ogg)
    tipo = (mediatype or "audio/ogg").split(";")[0].strip().lower()
    extension = tipo.split("/")[-1]
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            r = await client.post(
                TRANSCRIPCION_URL,
                headers={"Authorization": f"Bearer {TRANSCRIPCION_API_KEY}"},
                files={"file": (f"audio.{extension}", base64.b64decode(audio_base64), tipo)},
                data=_datos_formulario(),
            )
        if r.status_code != 200:
            logger.warning(f"Transcripción falló: {r.status_code} — {r.text[:200]}")
            return None
        texto = (r.json().get("text") or "").strip()
        if _FRASES_INVENTADAS.search(texto):
            logger.info("Audio sin voz clara: la transcripción era una frase inventada")
            return ""
        return texto
    except Exception as e:
        logger.warning(f"No se pudo transcribir el audio: {e}")
        return None
