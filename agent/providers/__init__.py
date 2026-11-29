# agent/providers/__init__.py — Factory de proveedores de WhatsApp

"""
Selecciona el proveedor de WhatsApp según la variable WHATSAPP_PROVIDER en .env.

Hoy solo existe Evolution API (agent/providers/evolution.py).

¿Cómo agregar otro proveedor (ej. Meta Cloud API, Twilio)?
  1. Crea agent/providers/<nombre>.py con una clase que herede de
     ProveedorWhatsApp (agent/providers/base.py) e implemente:
       - parsear_webhook(request) → list[MensajeEntrante]
       - enviar_mensaje(telefono, mensaje) → bool
       - (opcional) enviar_imagen(...) y validar_webhook(request)
  2. Agrégalo al diccionario _PROVEEDORES de abajo.
  3. Pon WHATSAPP_PROVIDER=<nombre> en el .env.
"""

import importlib
import os

from agent.providers.base import ProveedorWhatsApp

# nombre en .env → (módulo, clase)
_PROVEEDORES = {
    "evolution": ("agent.providers.evolution", "ProveedorEvolution"),
}


def obtener_proveedor() -> ProveedorWhatsApp:
    """Retorna el proveedor de WhatsApp configurado en .env (por defecto: evolution)."""
    nombre = os.getenv("WHATSAPP_PROVIDER", "evolution").strip().lower()
    if nombre not in _PROVEEDORES:
        disponibles = ", ".join(sorted(_PROVEEDORES))
        raise ValueError(f"Proveedor no soportado: {nombre}. Disponibles: {disponibles}")
    modulo, clase = _PROVEEDORES[nombre]
    return getattr(importlib.import_module(modulo), clase)()
