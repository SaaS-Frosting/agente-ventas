# agent/negocio.py — Datos estructurados del negocio (config/business.yaml)

"""
Único punto de lectura de config/business.yaml.

Todo el código que necesita un dato del negocio (nombre, moneda, zona horaria,
días de despacho, bandera, imágenes, etc.) lo pide aquí. El archivo se lee con
caché en memoria y se recarga solo cada 10 minutos (igual que prompts.yaml en
brain.py): editarlo NO requiere reconstruir la imagen ni reiniciar.

Excepción: la zona horaria se fija al arrancar (TZ_NEGOCIO en brain.py). Si la
cambias, reinicia el contenedor.

Si falta una clave, cada función devuelve un valor por defecto razonable para
que el agente siga funcionando.
"""

import logging
import os
import re
import time
from datetime import date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

logger = logging.getLogger("agente_ventas")

# Ruta del archivo (se puede cambiar con BUSINESS_CONFIG, útil para tests)
RUTA_BUSINESS = os.getenv("BUSINESS_CONFIG", "config/business.yaml")

_cache: dict = {}
_cache_timestamp: float = 0.0
_CACHE_TTL = 600  # segundos (10 minutos)


def cargar_negocio() -> dict:
    """Lee config/business.yaml con caché en memoria (TTL 10 minutos)."""
    global _cache, _cache_timestamp
    ahora = time.time()
    if not _cache or (ahora - _cache_timestamp) > _CACHE_TTL:
        try:
            with open(RUTA_BUSINESS, "r", encoding="utf-8") as f:
                _cache = yaml.safe_load(f) or {}
        except FileNotFoundError:
            logger.error(f"{RUTA_BUSINESS} no encontrado — se usan valores por defecto")
            _cache = {}
        except yaml.YAMLError as e:
            # Un error de sintaxis no debe tumbar al agente: se usan los defaults
            logger.error(f"{RUTA_BUSINESS} tiene un error de formato: {e}")
            _cache = {}
        _cache_timestamp = ahora
    return _cache


def valor(ruta: str, por_defecto=None):
    """
    Devuelve un valor por ruta con puntos, ej. valor("agente.nombre", "Asistente").
    Si la clave no existe o está vacía (None), devuelve `por_defecto`.
    """
    actual = cargar_negocio()
    for parte in ruta.split("."):
        if not isinstance(actual, dict) or parte not in actual:
            return por_defecto
        actual = actual[parte]
    return por_defecto if actual is None else actual


# ── Identidad ────────────────────────────────────────────────────────────────
def nombre_negocio() -> str:
    return str(valor("negocio.nombre", "nuestra tienda"))


def nombre_agente() -> str:
    return str(valor("agente.nombre", "Asistente"))


def rubro() -> str:
    """Frase corta para prompts internos: 'una <rubro>'."""
    return str(valor("negocio.rubro", "tienda"))


def bandera() -> str:
    """Única bandera permitida en los mensajes ("" = no se corrige nada)."""
    return str(valor("negocio.bandera", "") or "")


def emoji_pausa() -> str:
    """Emoji con el que un vendedor pausa/reactiva al agente en un chat."""
    return str(valor("agente.emoji_pausa", "\U0001F440") or "\U0001F440")  # 👀


# ── Moneda y pagos ───────────────────────────────────────────────────────────
def simbolo_moneda() -> str:
    return str(valor("moneda.simbolo", "$"))


def nombre_moneda() -> str:
    return str(valor("moneda.nombre", "moneda local"))


def metodos_pago() -> list[str]:
    metodos = valor("pagos.metodos", None)
    if isinstance(metodos, list) and metodos:
        return [str(m) for m in metodos]
    return ["transferencia bancaria", "tarjeta"]


def formatear_monto(monto) -> str:
    """'S/' + 289.0 → 'S/289'. Acepta número o texto ya formateado."""
    if isinstance(monto, (int, float)):
        monto = f"{monto:g}"
    return f"{simbolo_moneda()}{monto}"


# ── Cliente ──────────────────────────────────────────────────────────────────
def documento_identidad() -> str:
    return str(valor("cliente.documento_identidad", "documento de identidad"))


def documento_empresa() -> str:
    return str(valor("cliente.documento_empresa", "") or "")


def division_envio() -> str:
    return str(valor("cliente.division_envio", "zona"))


def _bandera_si_no(ruta: str, por_defecto: bool = True) -> bool:
    """Lee un sí/no de business.yaml. Acepta true/false o textos como "no"/"sí"."""
    v = valor(ruta, por_defecto)
    if isinstance(v, bool):
        return v
    texto = str(v).strip().lower()
    if texto in ("false", "no", "0", "off"):
        return False
    if texto in ("true", "si", "sí", "yes", "1", "on"):
        return True
    return por_defecto


def pedir_celular_contacto() -> bool:
    """¿El agente pide un celular de contacto para la entrega? (cliente.pedir_celular_contacto, default true)"""
    return _bandera_si_no("cliente.pedir_celular_contacto", True)


def pedir_email() -> bool:
    """¿El agente pide (opcionalmente) el correo? (cliente.pedir_email, default true)"""
    return _bandera_si_no("cliente.pedir_email", True)


def pedir_cumpleanos() -> bool:
    """¿El agente pregunta (opcionalmente) el cumpleaños? (cliente.pedir_cumpleanos, default true)"""
    return _bandera_si_no("cliente.pedir_cumpleanos", True)


# ── Teléfonos ────────────────────────────────────────────────────────────────
def normalizar_telefono_local(texto: str | None) -> str | None:
    """
    Convierte un celular escrito por el cliente al formato internacional sin '+'
    (como lo usa WhatsApp), según la sección `telefono:` de business.yaml:
        codigo_pais: "51", largo_nacional: 9, prefijo_celular: "9"
        '999 888 777' / '+51 999888777' → '51999888777'
    Retorna None si no parece un celular de ese país.
    """
    digitos = re.sub(r"\D", "", texto or "")
    codigo = str(valor("telefono.codigo_pais", "") or "")
    largo = int(valor("telefono.largo_nacional", 0) or 0)
    prefijo = str(valor("telefono.prefijo_celular", "") or "")
    if not digitos or not codigo or not largo:
        return None
    if len(digitos) == largo and digitos.startswith(prefijo):
        return codigo + digitos
    if len(digitos) == len(codigo) + largo and digitos.startswith(codigo + prefijo):
        return digitos
    return None


# ── Calendario ───────────────────────────────────────────────────────────────
def zona_horaria() -> ZoneInfo:
    nombre = str(valor("calendario.zona_horaria", "UTC"))
    try:
        return ZoneInfo(nombre)
    except (ZoneInfoNotFoundError, ValueError):
        logger.error(f"Zona horaria inválida en business.yaml: {nombre!r} — se usa UTC")
        return ZoneInfo("UTC")


def dias_despacho() -> set[int]:
    """Días con despacho (0=lunes … 6=domingo). Por defecto lunes a viernes."""
    dias = valor("calendario.dias_despacho", None)
    if isinstance(dias, list) and dias:
        try:
            return {int(d) for d in dias if 0 <= int(d) <= 6}
        except (TypeError, ValueError):
            logger.warning(f"calendario.dias_despacho inválido: {dias!r} — se usa lunes a viernes")
    return {0, 1, 2, 3, 4}


def hora_corte_despacho() -> int | None:
    """Hora (0-23) hasta la que un pago se despacha el mismo día. None = siempre al día siguiente."""
    hora = valor("calendario.hora_corte_despacho", None)
    try:
        hora = int(hora) if hora is not None and str(hora).strip() != "" else None
    except (TypeError, ValueError):
        return None
    return hora if hora is not None and 0 <= hora <= 24 else None


def feriados() -> set[date]:
    """
    Feriados / días sin despacho desde calendario.feriados.
    YAML convierte 2026-12-25 en date; también se acepta texto "dd/mm/aaaa".
    """
    resultado = set()
    for f in valor("calendario.feriados", None) or []:
        if isinstance(f, date):
            resultado.add(f)
            continue
        texto = str(f).strip()
        for formato in ("%Y-%m-%d", "%d/%m/%Y"):
            try:
                resultado.add(datetime.strptime(texto, formato).date())
                break
            except ValueError:
                continue
        else:
            logger.warning(f"Feriado con formato inválido en business.yaml: {f!r}")
    return resultado


# ── Imágenes enviables ───────────────────────────────────────────────────────
def imagenes() -> dict[str, str]:
    """clave → ruta del archivo (las que el agente pide con [IMAGEN:clave])."""
    datos = valor("imagenes", None)
    if not isinstance(datos, dict):
        return {}
    return {str(k).strip().lower(): str(v) for k, v in datos.items() if v}
