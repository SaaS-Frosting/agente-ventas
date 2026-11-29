# agent/ventas.py — Detección de ventas cerradas por vendedores humanos

"""
¿Por qué existe esto?

La tabla `ventas` de Supabase solo recibía las ventas en las que el agente
emitía el tag [VENTA:]. Las que cerraba un vendedor humano desde el teléfono
no quedaban registradas (caso real: en dos semanas, un tercio de las ventas
por WhatsApp no aparecía en el reporte).

Los vendedores cierran con una cotización, casi siempre con este formato
(el símbolo de moneda sale de business.yaml → moneda.simbolo):

    Detalle de tu pedido:
    •  02 Producto A - S/189
    •  Delivery - S/ 15
    Total - S/ 204

También valen variantes como "Total: S/319", "💰 Total a pagar: S/ 280" y el
mensaje del link de pago: "coloca S/204 (el total de tu pedido)".

Ese mensaje llega al webhook (sale del teléfono) y se guarda en el historial
como "[VENDEDOR dd/mm/aaaa HH:MM] …". Una venta del vendedor se registra cuando,
después de su ÚLTIMA cotización, aparece una señal de pago:
  - el cliente manda una imagen que Haiku reconoce como comprobante, o
  - el vendedor escribe "PAGADO" en la línea del Total.

Este módulo solo tiene funciones puras (sin red ni base de datos) para que se
puedan testear fácil. La parte que registra en Supabase vive en main.py.
"""

import re
from datetime import datetime, timedelta
from functools import lru_cache

from agent import negocio

# Prefijos con los que main.py marca en el historial lo que NO escribió el agente
PREFIJO_VENDEDOR = "[VENDEDOR"
PREFIJO_CAMPANA = "[CAMPAÑA"

# Caracteres invisibles que WhatsApp mete en las viñetas ("•⁠  ⁠")
_INVISIBLES = re.compile(r"[⁠​‌‍﻿]")

def _patron_simbolo(simbolo: str) -> str:
    """
    Regex del símbolo de moneda tolerando espacios entre sus caracteres y un
    punto final opcional: "S/" acepta "S/", "S /", "S/." ; "$" acepta "$".
    """
    caracteres = [re.escape(c) for c in simbolo if not c.isspace()] or [re.escape("$")]
    return r"\s*".join(caracteres) + r"\s*\.?"


@lru_cache(maxsize=8)
def _regex_total(simbolo: str) -> re.Pattern:
    # Línea del total: "Total - S/ 549", "– Total: S/204", "💰 Total a pagar: S/. 1,200.50".
    # Debe EMPEZAR por "total": "El total sería S/ 200" es conversación, no una cotización.
    return re.compile(
        r"^[^\w\n]*total\b[^\n\d]*?" + _patron_simbolo(simbolo) + r"\s*(\d[\d.,]*)",
        re.IGNORECASE | re.MULTILINE,
    )


@lru_cache(maxsize=8)
def _regex_coloca(simbolo: str) -> re.Pattern:
    # Mensaje del link de pago: "coloca S/204 (el total de tu pedido)"
    return re.compile(r"\bcoloca\s+" + _patron_simbolo(simbolo) + r"\s*(\d[\d.,]*)", re.IGNORECASE)

# Viñetas aceptadas al inicio de una línea de producto
_VINETA = re.compile(r"^\s*[•\-–—*·]\s*")

# Líneas que no son producto (costos de envío y el propio total)
_NO_PRODUCTO = re.compile(r"delivery|env[ií]o|motorizado|agencia|courier|^\W*total\b", re.IGNORECASE)

DESCRIPCION_GENERICA = "Pedido cerrado por vendedor"

# "PAGADO" en la línea del total (ej. "Total - S/ 189 - PAGADO")
_PAGADO = re.compile(r"^[^\w\n]*total\b.*\bpagado\b", re.IGNORECASE | re.MULTILINE)


def _sin_prefijo(texto: str) -> str:
    """Quita la marca "[VENDEDOR dd/mm/aaaa HH:MM] " del inicio, si la tiene."""
    if texto.startswith(PREFIJO_VENDEDOR):
        cierre = texto.find("]")
        if cierre != -1:
            return texto[cierre + 1:].lstrip()
    return texto


def a_float(numero: str) -> float | None:
    """'1,200.50' / '1200,50' / '549' → float. None si no se puede leer."""
    numero = numero.strip().rstrip(".,")
    if "," in numero and "." in numero:
        numero = numero.replace(",", "")          # 1,200.50 → 1200.50
    elif "," in numero:
        partes = numero.split(",")
        # "1200,50" → decimal; "1,200" → miles
        numero = numero.replace(",", ".") if len(partes[-1]) == 2 else numero.replace(",", "")
    try:
        return float(numero)
    except ValueError:
        return None


def extraer_cotizacion(texto: str) -> tuple[str, float] | None:
    """
    Si el mensaje es una cotización de cierre del vendedor, retorna
    (descripcion, total). Si no, None.

    La descripción son las líneas con viñeta que no son envío, unidas con " + ",
    ej: "02 Producto A - S/189".
    """
    if not texto:
        return None
    limpio = _INVISIBLES.sub("", _sin_prefijo(texto))
    simbolo = negocio.simbolo_moneda()
    # Si hay varias líneas (subtotal y total), vale la última
    montos = _regex_total(simbolo).findall(limpio) or _regex_coloca(simbolo).findall(limpio)
    if not montos:
        return None
    total = a_float(montos[-1])
    if not total or total <= 0:
        return None

    productos = []
    for linea in limpio.splitlines():
        if not _VINETA.match(linea):
            continue
        linea = _VINETA.sub("", linea).strip()
        if linea and not _NO_PRODUCTO.search(linea):
            productos.append(re.sub(r"\s+", " ", linea))
    descripcion = " + ".join(productos) if productos else DESCRIPCION_GENERICA
    return descripcion[:300], total


def cotizacion_pagada(texto: str) -> bool:
    """True si el vendedor marcó la cotización como PAGADO en la línea del total."""
    return bool(texto) and bool(_PAGADO.search(_INVISIBLES.sub("", _sin_prefijo(texto))))


def es_mensaje_vendedor(contenido: str) -> bool:
    return contenido.startswith(PREFIJO_VENDEDOR)


def es_mensaje_del_agente(mensaje: dict) -> bool:
    """Mensaje del asistente que escribió el agente (no un vendedor ni una campaña)."""
    if mensaje.get("role") != "assistant":
        return False
    contenido = mensaje.get("content") or ""
    return not contenido.startswith(PREFIJO_VENDEDOR) and not contenido.startswith(PREFIJO_CAMPANA)


def buscar_ultima_cotizacion(
    historial: list[dict], ahora: datetime, ventana_horas: int = 48
) -> dict | None:
    """
    Busca la cotización de vendedor más reciente dentro de la ventana.
    `historial` viene de memory.obtener_historial (orden cronológico, timestamps
    UTC sin zona). Retorna {"descripcion", "total", "timestamp", "pagado"} o None.
    """
    desde = ahora - timedelta(hours=ventana_horas)
    ultima = None
    for msg in reversed(historial):
        ts = msg.get("timestamp")
        if ts is not None and ts < desde:
            break
        contenido = msg.get("content") or ""
        if msg.get("role") != "assistant" or not es_mensaje_vendedor(contenido):
            continue
        cotizacion = extraer_cotizacion(contenido)
        if not cotizacion:
            continue
        if ultima is None:
            ultima = {
                "descripcion": cotizacion[0],
                "total": cotizacion[1],
                "timestamp": ts,
                "pagado": cotizacion_pagada(contenido),
            }
        # El mensaje del link solo trae el monto: el producto sale de la cotización anterior
        if ultima["descripcion"] != DESCRIPCION_GENERICA:
            return ultima
        ultima["descripcion"] = cotizacion[0]
    return ultima


def atencion_mixta(
    historial: list[dict], cerrada_por: str, ahora: datetime, ventana_horas: int = 48
) -> bool:
    """
    ¿También atendió el otro en las últimas `ventana_horas`?
    - cerrada_por="vendedor": True si el agente habló en la ventana.
    - cerrada_por="bot": True si un vendedor escribió en la ventana.
    """
    desde = ahora - timedelta(hours=ventana_horas)
    recientes = [m for m in historial if m.get("timestamp") is None or m["timestamp"] >= desde]
    if cerrada_por == "vendedor":
        return any(es_mensaje_del_agente(m) for m in recientes)
    return any(
        m.get("role") == "assistant" and es_mensaje_vendedor(m.get("content") or "")
        for m in recientes
    )


# ── Datos del cliente tras una venta de vendedor ─────────────────────────────
# El vendedor pide "Nombre, Número, documento, Dirección, Correo, Fecha de
# nacimiento" después del pago y el cliente los manda en uno o varios mensajes.
# main.py espera hasta 10 minutos, Haiku los lee (brain.extraer_datos_cliente)
# y la venta entra a Supabase (o a tu sistema de ventas, si hay uno conectado) con esos datos.

CAMPOS_DATOS_CLIENTE = ("nombre", "telefono", "documento", "direccion", "zona", "correo", "cumpleanos")


def textos_del_cliente_desde(historial: list[dict], desde: datetime | None) -> list[tuple[datetime | None, str]]:
    """Mensajes del cliente (role user) desde `desde` (UTC sin zona), con su hora."""
    salida = []
    for msg in historial:
        if msg.get("role") != "user":
            continue
        ts = msg.get("timestamp")
        if desde is not None and ts is not None and ts < desde:
            continue
        texto = (msg.get("content") or "").strip()
        if texto:
            salida.append((ts, texto))
    return salida


def normalizar_telefono_local(texto: str | None) -> str | None:
    """Celular escrito por el cliente → formato WhatsApp (ver business.yaml → telefono:). None si no se reconoce."""
    return negocio.normalizar_telefono_local(texto)


def datos_completos(datos: dict | None) -> bool:
    """¿Ya mandó lo necesario para despachar? (nombre + forma de contacto/documento + dirección)."""
    if not datos:
        return False
    return bool(datos.get("nombre")) and bool(datos.get("telefono") or datos.get("documento")) and bool(datos.get("direccion"))


def hay_algun_dato(datos: dict | None) -> bool:
    return bool(datos) and any(datos.get(c) for c in CAMPOS_DATOS_CLIENTE)
