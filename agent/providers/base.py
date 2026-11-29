# agent/providers/base.py — Clase base para proveedores de WhatsApp

"""
Define la interfaz común que todos los proveedores de WhatsApp deben implementar.
Esto permite cambiar de proveedor sin modificar el resto del código.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from fastapi import Request


@dataclass
class MensajeEntrante:
    """Mensaje normalizado — mismo formato sin importar el proveedor."""
    telefono: str                   # Número del remitente (formato: 51912345678@s.whatsapp.net)
    texto: str                      # Contenido del mensaje
    mensaje_id: str                 # ID único del mensaje
    es_propio: bool                 # True si lo envió el agente (se ignora)
    imagen_base64: str | None = None      # Base64 de la imagen (si el cliente envió una)
    imagen_mediatype: str | None = None   # MIME type de la imagen (ej: "image/jpeg")
    pushname: str | None = None           # Nombre visible en WhatsApp del remitente (fallback para contactos @lid sin número real)
    es_imagen: bool = False               # True si el mensaje (entrante o saliente) trae una imagen —
                                           # usado para detectar envíos masivos/campañas salientes,
                                           # que siempre llevan imagen y nunca son un vendedor 1 a 1
    jid_lid: str | None = None            # El @lid crudo, si el remoteJid original venía en ese formato
                                           # (sin importar si telefono ya se resolvió a un número real vía
                                           # remoteJidAlt). Permite a main.py aprender/usar el mapeo @lid→número
                                           # cuando Evolution no manda remoteJidAlt en este mensaje puntual.


class ProveedorWhatsApp(ABC):
    """Interfaz que cada proveedor de WhatsApp debe implementar."""

    @abstractmethod
    async def parsear_webhook(self, request: Request) -> list[MensajeEntrante]:
        """Extrae y normaliza mensajes del payload del webhook."""
        ...

    @abstractmethod
    async def enviar_mensaje(self, telefono: str, mensaje: str) -> bool:
        """Envía un mensaje de texto. Retorna True si fue exitoso."""
        ...

    async def enviar_imagen(
        self,
        telefono: str,
        url_imagen: str = "",
        caption: str = "",
        media_base64: str | None = None,
        mimetype: str | None = None,
    ) -> bool:
        """
        Envía una imagen. Retorna True si fue exitoso. Opcional para cada proveedor.

        Se puede pasar `url_imagen` (ruta local o URL http) O `media_base64`
        (contenido ya codificado, sin tocar disco). Si se pasan ambos, gana base64.
        """
        return False

    async def validar_webhook(self, request: Request) -> dict | int | None:
        """Verificación GET del webhook. Retorna respuesta o None."""
        return None
