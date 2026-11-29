# agent/providers/evolution.py — Adaptador para Evolution API

"""
Proveedor de WhatsApp usando Evolution API (auto-hospedada).
Incluye el fix para mensajes con formato LID (migración de WhatsApp).
"""

import os
import base64
import mimetypes
import logging
import httpx
from fastapi import Request
from agent.providers.base import ProveedorWhatsApp, MensajeEntrante

logger = logging.getLogger("agente_ventas")


def resolver_jid(key: dict) -> str:
    """
    Resuelve el número real del remitente considerando el formato LID.

    WhatsApp está migrando al formato LID: algunos mensajes llegan con
    remoteJid: "700000000000001@lid" en lugar de "51912345678@s.whatsapp.net".
    El número real en esos casos está en remoteJidAlt.
    """
    remote_jid = key.get("remoteJid", "")
    remote_jid_alt = key.get("remoteJidAlt", "")

    # Si el JID principal es formato LID, usar el alternativo
    if remote_jid.endswith("@lid") and remote_jid_alt:
        return remote_jid_alt

    return remote_jid


def extraer_numero(jid: str) -> str:
    """Extrae solo el número de un JID de WhatsApp (quita el @s.whatsapp.net)."""
    return jid.split("@")[0]


def _destino_para_envio(jid: str) -> str:
    """
    Resuelve qué valor pasarle al parámetro "number" de Evolution API al enviar.

    Para JIDs normales, Evolution espera solo el número pelado (sin @s.whatsapp.net)
    y él arma el JID completo internamente. Pero para contactos @lid no existe un
    número de teléfono real que pelar — "700000000000003" no es un número válido,
    es un identificador interno de WhatsApp. Baileys (la librería que usa Evolution
    por debajo) sabe rutear mensajes usando el JID @lid completo directamente, así
    que para estos casos hay que preservar el sufijo en vez de quitarlo.
    """
    if jid.endswith("@lid"):
        return jid
    return extraer_numero(jid)


# Tipos de mensaje que deben ignorarse silenciosamente — no son mensajes del cliente
_TIPOS_SILENCIOSOS = {
    "reactionMessage",          # reacciones: ❤️ 👍 etc.
    "protocolMessage",          # borrar/editar mensaje
    "secretEncryptedMessage",   # mensajes cifrados no descifrados
    "pollUpdateMessage",        # voto en una encuesta
    "keepInChatMessage",        # pin de mensaje
}

# Mapa de tipos de media de WhatsApp → descripción para el bot
_MEDIA_DESCRIPTORES = {
    "imageMessage": "📷 [El cliente envió una imagen]",
    "videoMessage": "🎥 [El cliente envió un video]",
    "audioMessage": "🎵 [El cliente envió un audio]",
    "documentMessage": "📄 [El cliente envió un documento: {nombre}]",
    "stickerMessage": "🏷️ [El cliente envió un sticker]",
    "contactMessage": "👤 [El cliente envió un contacto]",
    "contactsArrayMessage": "👥 [El cliente envió varios contactos]",
    "locationMessage": "📍 [El cliente envió una ubicación]",
    "liveLocationMessage": "📍 [El cliente envió su ubicación en tiempo real]",
}


def _detectar_media(message: dict) -> str:
    """
    Detecta si el mensaje contiene media (imagen, audio, video, etc.)
    y retorna un texto descriptivo para que el bot sepa qué recibió.
    No analiza el contenido del media, solo informa su tipo.
    """
    for tipo_media, descripcion in _MEDIA_DESCRIPTORES.items():
        if tipo_media in message:
            media_data = message[tipo_media]

            # Para documentos, incluir el nombre del archivo si existe
            if tipo_media == "documentMessage":
                nombre = media_data.get("fileName", "sin nombre")
                descripcion = descripcion.format(nombre=nombre)

            # Si el media tiene caption (texto adjunto), agregarlo
            caption = media_data.get("caption", "") if isinstance(media_data, dict) else ""
            if caption:
                return f"{descripcion} con mensaje: \"{caption}\""

            return descripcion

    return ""


class ProveedorEvolution(ProveedorWhatsApp):
    """Proveedor de WhatsApp usando Evolution API auto-hospedada."""

    def __init__(self):
        self.api_url = os.getenv("EVOLUTION_API_URL", "http://evolution-api:8080")
        self.api_key = os.getenv("EVOLUTION_API_KEY")
        self.instancia = os.getenv("EVOLUTION_INSTANCE", "agente-ventas")
        self.http_client = httpx.AsyncClient(timeout=15.0)

    async def _descargar_imagen_base64(self, item: dict) -> tuple[str, str] | None:
        """
        Descarga la imagen de Evolution API como base64.
        Recibe el item completo del webhook (con key, message, messageTimestamp, etc.).
        Retorna (base64_data, mimetype) o None si falla o tarda más de 5s.
        Si falla, el bot continúa con el texto descriptivo como fallback.
        """
        if not self.api_key:
            return None

        instancia_encoded = self.instancia.replace(" ", "%20")
        url = f"{self.api_url}/chat/getBase64FromMediaMessage/{instancia_encoded}"

        headers = {
            "apikey": self.api_key,
            "Content-Type": "application/json",
        }

        # Evolution API espera el item completo del webhook, no solo item["message"]
        payload = {"message": item}

        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                r = await client.post(url, json=payload, headers=headers)
                if r.status_code in (200, 201):
                    data = r.json()
                    base64_data = data.get("base64") or data.get("data")
                    mimetype = data.get("mimetype", "image/jpeg")
                    if base64_data:
                        return base64_data, mimetype
                logger.warning(f"Evolution API no devolvió imagen: {r.status_code} — {r.text[:100]}")
                return None
        except Exception as e:
            logger.warning(f"Timeout o error al descargar imagen (fallback a texto): {e}")
            return None

    async def _describir_sticker(self, item: dict) -> str | None:
        """
        Descarga el sticker (mismo endpoint que las imágenes) y retorna el texto
        para el agente, ej: '🏷️ [El cliente envió un sticker: pulgar arriba con "Gracias"]'.
        Retorna None si la descarga o la descripción fallan.
        """
        # Import local: brain.py carga el cliente de Anthropic y el config
        from agent.brain import describir_sticker

        resultado = await self._descargar_imagen_base64(item)
        if not resultado:
            return None
        sticker_base64, mediatype = resultado
        descripcion = await describir_sticker(sticker_base64, mediatype)
        if not descripcion:
            return None
        return f"🏷️ [El cliente envió un sticker: {descripcion}]"

    async def _describir_audio(self, item: dict) -> str | None:
        """
        Descarga la nota de voz (mismo endpoint que las imágenes) y retorna su texto
        para el agente, ej: '🎤 [Audio del cliente]: "quiero dos unidades del producto A"'.
        Retorna None si es muy largo o si la descarga o la transcripción fallan.
        """
        from agent import transcripcion

        segundos = item.get("message", {}).get("audioMessage", {}).get("seconds") or 0
        if segundos > transcripcion.AUDIO_MAX_SEGUNDOS:
            logger.info(f"Audio de {segundos}s no se transcribe (máximo {transcripcion.AUDIO_MAX_SEGUNDOS}s)")
            return None
        resultado = await self._descargar_imagen_base64(item)
        if not resultado:
            return None
        audio_base64, mediatype = resultado
        texto = await transcripcion.transcribir_audio(audio_base64, mediatype)
        if not texto:
            return None
        logger.info(f"Audio transcrito ({segundos}s, {len(texto)} caracteres)")
        return f'🎤 [Audio del cliente]: "{texto}"'

    async def parsear_webhook(self, request: Request) -> list[MensajeEntrante]:
        """
        Parsea el payload de Evolution API.
        Solo procesa eventos de tipo MESSAGE con mensajes entrantes de texto.
        Ignora grupos, mensajes propios y mensajes sin texto.
        """
        try:
            body = await request.json()
        except Exception:
            logger.warning("Webhook recibido con body inválido")
            return []

        mensajes = []

        # Evolution API envía el evento en body["event"] y los datos en body["data"]
        evento = body.get("event", "")

        # Procesamos mensajes entrantes y salientes (SEND_MESSAGE para handoff)
        if evento not in ("messages.upsert", "MESSAGES_UPSERT", "message", "send.message", "SEND_MESSAGE"):
            if evento:
                logger.info(f"[DIAGNÓSTICO] Evento ignorado: '{evento}'")
            return []

        data = body.get("data", {})

        # Puede llegar como objeto único o como lista
        if isinstance(data, list):
            items = data
        else:
            items = [data]

        for item in items:
            key = item.get("key", {})

            # Ignorar grupos siempre (propios o no)
            remote_jid = key.get("remoteJid", "")
            if "@g.us" in remote_jid:
                continue

            es_propio = key.get("fromMe", False)

            # Resolver JID considerando el formato LID
            jid_real = resolver_jid(key)

            # @lid crudo original (aunque ya se haya resuelto arriba vía
            # remoteJidAlt) — main.py lo usa para aprender/consultar el mapeo
            # @lid→número, porque Evolution no siempre manda remoteJidAlt para
            # un mismo contacto (ver LidMapping en agent/memory.py).
            jid_lid = remote_jid if remote_jid.endswith("@lid") else None

            # Procesar contactos normales (@s.whatsapp.net) y contactos LID sin número
            # alternativo disponible (@lid) — WhatsApp está migrando algunos usuarios
            # (sobre todo Android) a este sistema y a veces no expone el número real.
            # Antes estos mensajes se descartaban en silencio y el cliente nunca
            # recibía respuesta. Ver agent/providers/evolution.py::enviar_mensaje
            # para cómo se responde a un JID @lid (no se puede pelar a solo dígitos).
            if not (jid_real.endswith("@s.whatsapp.net") or jid_real.endswith("@lid")):
                logger.info(f"JID ignorado (formato no soportado): {jid_real}")
                continue

            # Extraer texto del mensaje (o descripción del media recibido)
            message = item.get("message", {})
            texto = (
                message.get("conversation")
                or message.get("extendedTextMessage", {}).get("text")
                # Mensajes de Click-to-WhatsApp (Meta Ads) y botones interactivos
                or message.get("buttonsResponseMessage", {}).get("selectedDisplayText")
                or message.get("templateButtonReplyMessage", {}).get("selectedDisplayText")
                or message.get("listResponseMessage", {}).get("singleSelectReply", {}).get("selectedRowId")
                # Caption de una imagen entrante (ej. "ya pagué" junto al comprobante)
                or message.get("imageMessage", {}).get("caption")
                or ""
            )

            # Intentar descargar SIEMPRE la imagen entrante (con o sin caption) —
            # así Claude la puede clasificar (ej. detectar un comprobante de pago
            # que el cliente manda con un texto adjunto tipo "ya pagué").
            imagen_base64 = None
            imagen_mediatype = None
            if "imageMessage" in message and not es_propio:
                resultado = await self._descargar_imagen_base64(item)
                if resultado:
                    imagen_base64, imagen_mediatype = resultado
                    logger.info(f"Imagen descargada para análisis visual ({imagen_mediatype})")

            # Generar descripción del media:
            # - Si era una imagen entrante pero la descarga falló (imagen_base64 vacío),
            #   forzamos el descriptor de _detectar_media aunque el caption ya haya
            #   poblado `texto` — así Claude no pierde la señal de que llegó un
            #   comprobante/imagen (el descriptor incluye el caption).
            # - En cualquier otro caso, solo si no hay texto.
            if not texto or ("imageMessage" in message and not es_propio and not imagen_base64):
                texto = _detectar_media(message)

            # Sticker entrante: se descarga y Haiku lo describe en texto, así
            # el agente sabe si es un "gracias", una risa, un ok, etc. Va como
            # TEXTO (no como imagen) para que quede en el historial y nunca se
            # trate como posible comprobante. Si algo falla, queda el genérico.
            if "stickerMessage" in message and not es_propio:
                texto = await self._describir_sticker(item) or texto

            # Nota de voz del cliente: va como TEXTO para que quede en el historial.
            # Si no se pudo transcribir, queda el genérico y el agente pide que lo escriban.
            if "audioMessage" in message and not es_propio:
                texto = await self._describir_audio(item) or texto

            if not texto:
                tipos_presentes = list(message.keys())
                es_silencioso = any(t in _TIPOS_SILENCIOSOS for t in tipos_presentes)
                logger.info(
                    f"[DIAGNÓSTICO] Mensaje sin texto de {jid_real} — "
                    f"tipos: {tipos_presentes} — silencioso: {es_silencioso}"
                )
                if es_propio or es_silencioso:
                    continue
                texto = "hola"  # Fallback: responde con bienvenida para no perder el lead

            mensaje_id = key.get("id", "")
            push_name = item.get("pushName", "")

            mensajes.append(MensajeEntrante(
                telefono=jid_real,
                texto=texto,
                mensaje_id=mensaje_id,
                es_propio=es_propio,
                imagen_base64=imagen_base64,
                imagen_mediatype=imagen_mediatype,
                pushname=push_name or None,
                es_imagen="imageMessage" in message,
                jid_lid=jid_lid,
            ))

        return mensajes

    async def enviar_mensaje(self, telefono: str, mensaje: str) -> bool:
        """
        Envía un mensaje de texto via Evolution API.
        El teléfono puede venir como JID completo (51912345678@s.whatsapp.net)
        o solo el número.
        """
        if not self.api_key:
            logger.warning("EVOLUTION_API_KEY no configurada — mensaje no enviado")
            return False

        # Extraer solo el número si viene como JID completo (o preservar el JID
        # completo si es un contacto @lid — ver _destino_para_envio)
        numero = _destino_para_envio(telefono)

        # URL de la instancia (nombre con espacios requiere URL encoding)
        instancia_encoded = self.instancia.replace(" ", "%20")
        url = f"{self.api_url}/message/sendText/{instancia_encoded}"

        headers = {
            "apikey": self.api_key,
            "Content-Type": "application/json",
        }

        payload = {
            "number": numero,
            "text": mensaje,
        }

        try:
            r = await self.http_client.post(url, json=payload, headers=headers)
            if r.status_code not in (200, 201):
                logger.error(f"Error Evolution API al enviar texto: {r.status_code} — {r.text}")
                return False
            return True
        except Exception as e:
            logger.error(f"Excepción al enviar mensaje con Evolution API: {e}")
            return False

    async def enviar_imagen(
        self,
        telefono: str,
        url_imagen: str = "",
        caption: str = "",
        media_base64: str | None = None,
        mimetype: str | None = None,
    ) -> bool:
        """
        Envía una imagen via Evolution API.

        Fuentes de la imagen (en orden de prioridad):
          1. `media_base64` — contenido ya codificado (ej. un comprobante que el
             cliente mandó y que ya descargamos). No toca disco.
          2. `url_imagen` como URL pública (http/https) → se manda tal cual.
          3. `url_imagen` como ruta local → se lee y se manda como base64.
        Usado para mandar fotos de producto cuando el
        cliente pregunta por ellas — el agente lo pide con el tag [IMAGEN:clave].
        """
        if not self.api_key:
            logger.warning("EVOLUTION_API_KEY no configurada — imagen no enviada")
            return False

        numero = _destino_para_envio(telefono)
        instancia_encoded = self.instancia.replace(" ", "%20")
        url = f"{self.api_url}/message/sendMedia/{instancia_encoded}"

        headers = {
            "apikey": self.api_key,
            "Content-Type": "application/json",
        }

        if media_base64:
            media = media_base64
            mime = mimetype or "image/jpeg"
            file_name = f"comprobante{mimetypes.guess_extension(mime) or '.jpg'}"
        elif url_imagen.startswith(("http://", "https://")):
            media = url_imagen
            file_name = url_imagen.rsplit("/", 1)[-1] or "imagen.jpg"
            mime = mimetypes.guess_type(file_name)[0] or "image/jpeg"
        else:
            if not url_imagen or not os.path.exists(url_imagen):
                logger.error(f"Imagen local no encontrada, no se envía: {url_imagen!r}")
                return False
            with open(url_imagen, "rb") as f:
                media = base64.b64encode(f.read()).decode("ascii")
            file_name = os.path.basename(url_imagen)
            mime = mimetypes.guess_type(url_imagen)[0] or "image/jpeg"

        payload = {
            "number": numero,
            "mediatype": "image",
            "mimetype": mime,
            "media": media,
            "fileName": file_name,
            "caption": caption,
        }

        try:
            r = await self.http_client.post(url, json=payload, headers=headers)
            if r.status_code not in (200, 201):
                logger.error(f"Error Evolution API al enviar imagen: {r.status_code} — {r.text}")
                return False
            return True
        except Exception as e:
            logger.error(f"Excepción al enviar imagen con Evolution API: {e}")
            return False
