# agent/main.py — Servidor FastAPI + Webhook de WhatsApp

"""
Servidor principal del Agente de ventas WhatsApp.
Recibe mensajes de WhatsApp via Evolution API y genera respuestas con Claude.
Los datos del negocio (nombre, moneda, bandera, emoji de pausa…) salen de
config/business.yaml a través de agent/negocio.py.
"""

import os
import re
import hmac
import json
import time
import asyncio
import functools
import logging
import httpx
from datetime import datetime, timedelta, timezone
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, HTTPException
from dotenv import load_dotenv

# Cliente HTTP compartido — se inicializa en lifespan y se reutiliza en todas las llamadas
_http_client: httpx.AsyncClient | None = None


def get_http_client() -> httpx.AsyncClient:
    if _http_client is None:
        raise RuntimeError("Cliente HTTP no inicializado")
    return _http_client

from agent.brain import (
    generar_respuesta, generar_mensaje_seguimiento, verificar_comprobante, extraer_datos_cliente, TZ_NEGOCIO,
)
from agent import negocio
from agent.memory import (
    inicializar_db, guardar_mensaje, obtener_historial,
    pausar_chat, reactivar_chat, verificar_pausa, actualizar_actividad_vendedor,
    pausar_bot_global, activar_bot_global, bot_esta_pausado,
    obtener_conversaciones_inactivas, registrar_seguimiento_abandono,
    obtener_ultimo_seguimiento, obtener_registro_seguimiento, contar_seguimientos_ultimas_24h,
    guardar_mapeo_lid, resolver_lid_cacheado, unificar_historial_lid,
    marcar_ultimo_mensaje_como_campana,
    guardar_venta_vendedor_pendiente, obtener_venta_vendedor_chat, actualizar_cotizacion_pendiente,
    marcar_venta_vendedor_registrada, descartar_venta_vendedor, listar_ventas_vendedor_pendientes,
    EstadoChat,
)
from agent.providers import obtener_proveedor
from agent.tools import obtener_ruta_imagen
from agent.lid_resolver import (
    resolver_lid_en_evolution, obtener_origen_chat, cerrar_pool as cerrar_pool_evolution,
)
from agent.ventas import (
    buscar_ultima_cotizacion, atencion_mixta, cotizacion_pagada,
    textos_del_cliente_desde, normalizar_telefono_local, datos_completos, hay_algun_dato, a_float,
)

load_dotenv()

# Configuración de logging
ENVIRONMENT = os.getenv("ENVIRONMENT", "development")
log_level = logging.DEBUG if ENVIRONMENT == "development" else logging.INFO
logging.basicConfig(
    level=log_level,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s"
)
logger = logging.getLogger("agente_ventas")

# Inicializar el proveedor de WhatsApp (Evolution API)
proveedor = obtener_proveedor()
PORT = int(os.getenv("PORT", 8000))

# Número del vendedor principal (código de país, sin +). Opcional: solo se usa
# como valor por defecto de ADMIN_NUMBERS. Vacío = nadie puede usar !pausa/!activa
# salvo que se configure ADMIN_NUMBERS.
NUMERO_VENDEDOR = os.getenv("NUMERO_VENDEDOR", "").strip()
TIMEOUT_TRANSFERENCIA_SEGUNDOS = 86400  # 24 horas

def _leer_admin_numbers() -> set[str]:
    """
    Números autorizados para !pausa / !activa. Se usa `or` (y no el default de
    getenv) para que una línea `ADMIN_NUMBERS=` vacía en el .env caiga al
    default NUMERO_VENDEDOR en vez de dejar al negocio sin ningún admin.
    """
    crudo = os.getenv("ADMIN_NUMBERS") or NUMERO_VENDEDOR
    return {n.strip() for n in crudo.split(",") if n.strip()}


# Números autorizados para comandos de control global (!pausa / !activa)
ADMIN_NUMBERS = _leer_admin_numbers()


def _emoji_handoff() -> str:
    """Emoji con el que un vendedor pausa/reactiva al agente (business.yaml → agente.emoji_pausa)."""
    return negocio.emoji_pausa()


# Números bloqueados — el agente nunca les responde (solo los atiende el vendedor humano)
# Lista fija en .env: BLOCKED_NUMBERS=51999...,51888... (código de país, sin +, separados por coma)
BLOCKED_NUMBERS = set(
    n.strip() for n in os.getenv("BLOCKED_NUMBERS", "").split(",") if n.strip()
)

# Supabase — registro de ventas
SUPABASE_URL = os.getenv("SUPABASE_URL", "")
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "")

# ── Seguimiento automático de conversaciones sin cerrar (PILOTO) ─────────────
# Le escribe una sola vez a clientes que dejaron de responder sin comprar.
# Interruptor de emergencia: SEGUIMIENTO_ABANDONO_HABILITADO=false en .env +
# `docker compose up -d` (sin rebuild) lo apaga al instante si algo sale mal.
# (`docker restart` NO sirve: no vuelve a leer el env_file.)
SEGUIMIENTO_ABANDONO_HABILITADO = os.getenv("SEGUIMIENTO_ABANDONO_HABILITADO", "true").strip().lower() == "true"
SEGUIMIENTO_INTERVALO_SEGUNDOS = int(os.getenv("SEGUIMIENTO_INTERVALO_SEGUNDOS", "900"))  # cada 15 min
SEGUIMIENTO_MIN_MINUTOS = int(os.getenv("SEGUIMIENTO_MIN_MINUTOS", "60"))
SEGUIMIENTO_MAX_MINUTOS = int(os.getenv("SEGUIMIENTO_MAX_MINUTOS", "120"))
SEGUIMIENTO_TOPE_24H = int(os.getenv("SEGUIMIENTO_TOPE_24H", "100"))  # tope del piloto
# Ventana fija de silencio tras actividad de un vendedor humano (ej. coordinando
# entrega). A diferencia del guard normal (que compara contra el ÚLTIMO mensaje
# de la conversación), esta ventana NO se reabre con mensajes posteriores como
# un "gracias" del cliente o la respuesta automática del agente a ese "gracias"
# — bug real: esos mensajes reabrían la elegibilidad antes de
# que la gestión del vendedor terminara de verdad (ej. entrega vía courier que
# toma más de un día). Ver _revisar_conversaciones_abandonadas.
SEGUIMIENTO_SILENCIO_VENDEDOR_HORAS = int(os.getenv("SEGUIMIENTO_SILENCIO_VENDEDOR_HORAS", "72"))
# Horario de silencio (hora local) — nunca se manda un seguimiento proactivo en
# este rango, la gente duerme. hora >= SILENCIO_DESDE o hora < SILENCIO_HASTA.
SEGUIMIENTO_SILENCIO_DESDE_HORA = int(os.getenv("SEGUIMIENTO_SILENCIO_DESDE_HORA", "23"))
SEGUIMIENTO_SILENCIO_HASTA_HORA = int(os.getenv("SEGUIMIENTO_SILENCIO_HASTA_HORA", "8"))
# Ventana de "catch-up": en las horas siguientes al fin del silencio, además del
# rango normal (60-120 min) también se revisa a quien quedó inactivo DURANTE
# toda la noche — si no, esos clientes nunca caerían en la ventana de 120 min
# porque para cuando amanece ya pasó mucho más tiempo desde su último mensaje.
SEGUIMIENTO_CATCHUP_HASTA_HORA = int(os.getenv("SEGUIMIENTO_CATCHUP_HASTA_HORA", "12"))

# Deduplicación de ventas: evita registrar la misma venta múltiples veces
# si Claude emite el tag [VENTA:] en mensajes posteriores al comprobante
_ventas_recientes: dict[str, float] = {}  # telefono_limpio → timestamp Unix
DEDUP_VENTA_SEGUNDOS = 86400  # 24 horas entre ventas del mismo número

# ── Ventas cerradas por vendedores humanos ───────────────────────────────────
# Registra en `ventas` las ventas que cierra un vendedor desde el teléfono:
# su cotización "… Total - <símbolo> X" + una señal de pago (comprobante del cliente
# verificado con Haiku, o "PAGADO" en la línea del total). Ver agent/ventas.py.
# Interruptor: VENTAS_VENDEDOR_HABILITADO=false en .env + `docker compose up -d`.
VENTAS_VENDEDOR_HABILITADO = os.getenv("VENTAS_VENDEDOR_HABILITADO", "true").strip().lower() == "true"
# Una cotización vale como "pendiente de pago" hasta estas horas después de enviada
VENTA_VENDEDOR_VENTANA_HORAS = int(os.getenv("VENTA_VENDEDOR_VENTANA_HORAS", "48"))
# Las ventas de vendedor pueden pasar de Supabase a tu sistema de ventas. Como el
# cliente paga primero y manda sus datos después (y ese sistema no suele actualizar
# un pedido ya creado), la venta se guarda en Supabase cuando llegan los datos
# o, como máximo, a los 10 minutos con lo que haya. 0 = guardar al instante.
VENTA_VENDEDOR_ESPERA_DATOS_SEGUNDOS = int(os.getenv("VENTA_VENDEDOR_ESPERA_DATOS_SEGUNDOS", "600"))
VENTA_VENDEDOR_REVISION_SEGUNDOS = 30   # cada cuánto se mira si ya llegaron los datos
VENTA_VENDEDOR_SILENCIO_SEGUNDOS = 40   # se leen cuando el cliente deja de escribir
_tareas_espera_datos: dict[str, asyncio.Task] = {}

# Debounce: agrupa mensajes seguidos del mismo cliente antes de responder
# Espera corta: si el cliente sigue escribiendo mientras Claude genera, se rehace la respuesta.
DEBOUNCE_SEGUNDOS = float(os.getenv("DEBOUNCE_SEGUNDOS", "3"))
MAX_REGENERACIONES = 2
_pending_tasks: dict[str, asyncio.Task] = {}
_pending_messages: dict[str, list[str]] = {}
# lista de (base64|None, mediatype|None, mensaje_id) por número — acumula
# TODAS las imágenes del batch de debounce (una entrada por imagen entrante,
# incluso si la descarga falló → base64 None). Reenvío de comprobantes las
# procesa todas; el análisis de visión usa la última que tenga base64.
_pending_imagen: dict[str, list[tuple[str | None, str | None, str]]] = {}
# Nombre visible en WhatsApp del remitente — fallback para notificar a un admin
# cuando el destinatario es un contacto @lid sin número real (ver más abajo)
_pending_pushname: dict[str, str] = {}
# Números que están AHORA MISMO dentro de _procesar_mensaje_cliente (generando
# respuesta con Claude). Mientras un número esté aquí, un mensaje nuevo NO cancela
# el procesamiento en curso — se encola y se procesa al terminar (evita perder
# mensajes a medio procesar, que causaba que el agente "olvidara" lo recién dicho).
_procesando: set[str] = set()

# Deduplicación por ID de mensaje: Evolution API (Baileys) puede reenviar el mismo
# evento messages.upsert más de una vez para el mismo mensaje (ej. al actualizar su
# estado a "entregado"), lo que sin este control causaba respuestas duplicadas.
_mensajes_procesados: dict[str, float] = {}  # mensaje_id → timestamp Unix
DEDUP_MENSAJE_ID_SEGUNDOS = 600  # 10 minutos — suficiente para filtrar reenvíos del webhook


# ── Seguridad del webhook ─────────────────────────────────────────────────────
# Evolution nos llama por la red interna de Docker (http://agente-ventas:8000),
# nunca por internet. Cualquier POST /webhook que pase por Traefik (trae los
# headers X-Forwarded-*) viene de afuera: alguien podría inventar "clientes" y
# hacer que el número del negocio le escriba a quien quiera (y gastar tokens).
# Interruptor: WEBHOOK_SOLO_RED_INTERNA=false en .env lo desactiva sin rebuild.
WEBHOOK_SOLO_RED_INTERNA = os.getenv("WEBHOOK_SOLO_RED_INTERNA", "true").strip().lower() == "true"


def _viene_de_internet(request: Request) -> bool:
    """True si la petición pasó por el proxy público (Traefik agrega estos headers)."""
    return any(h in request.headers for h in ("x-forwarded-for", "x-forwarded-host", "x-real-ip"))


# WEBHOOK_SOLO_RED_INTERNA solo reconoce lo que pasa por Traefik (headers
# X-Forwarded-*). Si publicas el puerto 8000 sin Traefik, una petición directa
# desde internet NO trae esos headers y pasaría. Para ese caso existe un token
# opcional: si WEBHOOK_TOKEN está definido, /webhook exige el mismo valor en
# el parámetro ?token=... de la URL o en la cabecera X-Webhook-Token.
# Vacío = no se exige token (comportamiento de siempre).
WEBHOOK_TOKEN = os.getenv("WEBHOOK_TOKEN", "").strip()


def _verificar_token_webhook(request: Request) -> None:
    """
    Si WEBHOOK_TOKEN está configurado, exige que la petición lo traiga.
    - Sin token → 401 (no autenticado).
    - Token distinto → 403 (prohibido).
    La comparación usa hmac.compare_digest para no filtrar el token por tiempos.
    """
    if not WEBHOOK_TOKEN:
        return
    recibido = request.query_params.get("token") or request.headers.get("x-webhook-token") or ""
    if not recibido:
        logger.warning("Webhook rechazado — falta el token (WEBHOOK_TOKEN está configurado)")
        raise HTTPException(status_code=401, detail="unauthorized")
    if not hmac.compare_digest(recibido.encode("utf-8"), WEBHOOK_TOKEN.encode("utf-8")):
        logger.warning("Webhook rechazado — token inválido")
        raise HTTPException(status_code=403, detail="forbidden")


# ── Detección de difusiones masivas (campañas enviadas por herramientas externas) ─
# Un mensaje saliente que NO escribió el agente se trataba siempre como
# "vendedor atendiendo" → pausaba al bot 24h en ese chat. Con las campañas
# masivas eso pausaba a cientos de clientes a la vez (caso real), justo los que
# después respondían a la campaña. Medido en producción: las difusiones llegan
# a decenas de chats en 5 min; las plantillas que un vendedor manda 1 a 1, a pocos.
# Regla: el MISMO texto saliente en >= DIFUSION_UMBRAL_CHATS chats distintos
# dentro de DIFUSION_VENTANA_SEGUNDOS = difusión → no pausa, y se guarda en el
# historial con el prefijo [CAMPAÑA dd/mm/aaaa] para que el agente sepa qué se
# le ofreció y desde cuándo.
# Los primeros chats (antes de llegar al umbral) se corrigen hacia atrás.
DIFUSION_UMBRAL_CHATS = int(os.getenv("DIFUSION_UMBRAL_CHATS", "10"))
DIFUSION_VENTANA_SEGUNDOS = int(os.getenv("DIFUSION_VENTANA_SEGUNDOS", "300"))
DIFUSION_RECORDAR_SEGUNDOS = 3 * 3600  # una vez detectada, el texto sigue contando como campaña 3h


def _prefijo_campana() -> str:
    """Prefijo con la fecha de envío (hora local), ej. "[CAMPAÑA 22/09/2026] ".
    La fecha le permite al agente calcular la vigencia de la campaña (ver
    prompts.yaml)."""
    return f"[CAMPAÑA {datetime.now(TZ_NEGOCIO):%d/%m/%Y}] "


def _texto_de_vendedor(texto: str) -> str:
    """
    Cómo se guarda un mensaje que un vendedor humano tipeó desde el teléfono:
    "[VENDEDOR dd/mm/aaaa HH:MM] texto" (hora local). Sin esta marca el agente
    creía haberlo escrito él y, al ver "sus" links de pago o entregas en el día,
    llegó a decirle a una clienta que esos mensajes no eran válidos (caso real).
    La hora permite saber si una oferta del vendedor sigue vigente (brain.py).
    Los adjuntos salientes llegan descritos como "[El cliente envió …]": se
    corrige a "[El vendedor envió …]".
    """
    texto = (texto or "").replace("[El cliente envió", "[El vendedor envió", 1)
    return f"[VENDEDOR {datetime.now(TZ_NEGOCIO):%d/%m/%Y %H:%M}] {texto}"

# texto → lista de (timestamp, telefono, pausa_creada_por_este_mensaje)
_salientes_humanos: dict[str, list[tuple[float, str, bool]]] = {}
# texto → timestamp de cuándo se detectó como difusión
_difusiones_detectadas: dict[str, float] = {}


def _texto_normalizado(texto: str) -> str:
    return " ".join((texto or "").split())


def _es_texto_de_difusion(texto: str) -> bool:
    """True si este texto ya fue detectado como difusión recientemente."""
    ts = _difusiones_detectadas.get(_texto_normalizado(texto))
    return ts is not None and time.time() - ts < DIFUSION_RECORDAR_SEGUNDOS


def _registrar_saliente_humano(telefono: str, texto: str, pausa_creada: bool) -> list[tuple[str, bool]] | None:
    """
    Registra un mensaje saliente no escrito por el agente. Si con este mensaje el
    texto alcanza el umbral de difusión, lo marca como difusión y retorna la
    lista de chats ANTERIORES (telefono, pausa_creada) que hay que corregir.
    Si no, retorna None.
    """
    ahora = time.time()
    clave = _texto_normalizado(texto)
    # Limpieza perezosa
    for k in [k for k, ts in _difusiones_detectadas.items() if ahora - ts > DIFUSION_RECORDAR_SEGUNDOS]:
        _difusiones_detectadas.pop(k, None)
    for k in list(_salientes_humanos):
        _salientes_humanos[k] = [e for e in _salientes_humanos[k] if ahora - e[0] <= DIFUSION_VENTANA_SEGUNDOS]
        if not _salientes_humanos[k]:
            _salientes_humanos.pop(k, None)

    entradas = _salientes_humanos.setdefault(clave, [])
    entradas.append((ahora, telefono, pausa_creada))
    if len({e[1] for e in entradas}) >= DIFUSION_UMBRAL_CHATS:
        _difusiones_detectadas[clave] = ahora
        _salientes_humanos.pop(clave, None)
        return [(tel, pausa) for _, tel, pausa in entradas if tel != telefono]
    return None


def _mensaje_ya_procesado(mensaje_id: str) -> bool:
    """Marca el mensaje como procesado y retorna True si ya se había visto antes."""
    if not mensaje_id:
        return False
    ahora = time.time()
    # Limpieza perezosa de IDs viejos para no crecer indefinidamente
    vencidos = [mid for mid, ts in _mensajes_procesados.items() if ahora - ts > DEDUP_MENSAJE_ID_SEGUNDOS]
    for mid in vencidos:
        _mensajes_procesados.pop(mid, None)
    if mensaje_id in _mensajes_procesados:
        return True
    _mensajes_procesados[mensaje_id] = ahora
    return False

# Grupo de WhatsApp para notificaciones de ventas (JID del grupo)
GRUPO_VENTAS_ID = os.getenv("GRUPO_VENTAS_ID", "")

# Grupo de WhatsApp de pagos (quien valida los cobros) — reenvío automático
# de comprobantes de pago. Vacío = no se reenvían.
GRUPO_PAGOS_ID = os.getenv("GRUPO_PAGOS_ID", "")

# Dedup de reenvíos de comprobantes: si el cliente reenvía la MISMA imagen
# (mismo mensaje_id), no la mandamos dos veces al grupo. Un comprobante nuevo
# (otro mensaje_id) sí se reenvía — cubre pagos en partes.
_comprobantes_reenviados: dict[str, float] = {}
DEDUP_COMPROBANTE_SEGUNDOS = 86400  # 24 h


def _comprobante_ya_reenviado(mensaje_id: str) -> bool:
    """Marca el comprobante como reenviado y retorna True si ya se había reenviado.

    Se marca el id ANTES de confirmar el envío a propósito (spec: "reenvío
    idéntico se omite") — no lo "arregles" para marcar solo tras éxito.
    """
    if not mensaje_id:
        return False
    ahora = time.time()
    vencidos = [k for k, ts in _comprobantes_reenviados.items() if ahora - ts > DEDUP_COMPROBANTE_SEGUNDOS]
    for k in vencidos:
        _comprobantes_reenviados.pop(k, None)
    if mensaje_id in _comprobantes_reenviados:
        return True
    _comprobantes_reenviados[mensaje_id] = ahora
    return False


def _normalizar_numero(jid: str) -> str:
    """Extrae el número limpio de un JID de WhatsApp (ej: '519..@s.whatsapp.net' → '519...')."""
    return jid.split("@")[0]


async def _notificar_admins(mensaje: str):
    """Envía una alerta al grupo de notificaciones."""
    if not GRUPO_VENTAS_ID:
        return
    try:
        await proveedor.enviar_mensaje(GRUPO_VENTAS_ID, mensaje)
    except Exception as e:
        logger.warning(f"No se pudo notificar al grupo: {e}")


async def _consultar_cliente_supabase(telefono: str) -> dict | None:
    """Consulta el perfil del cliente en Supabase por número de teléfono."""
    if not SUPABASE_URL or not SUPABASE_KEY:
        return None
    try:
        numero = _normalizar_numero(telefono)
        headers = {"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}"}
        client = get_http_client()
        r = await client.get(
            f"{SUPABASE_URL}/rest/v1/clientes",
            params={"telefono": f"eq.{numero}", "limit": "1"},
            headers=headers,
        )
        if r.status_code == 200:
            data = r.json()
            return data[0] if data else None
        return None
    except Exception as e:
        logger.error(f"Error consultando cliente Supabase: {e}")
        return None


async def _upsert_cliente_supabase(telefono: str, datos: dict) -> bool:
    """Crea o actualiza el perfil del cliente en Supabase (upsert por teléfono)."""
    if not SUPABASE_URL or not SUPABASE_KEY:
        return False
    try:
        numero = _normalizar_numero(telefono)
        datos["telefono"] = numero
        headers = {
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
            "Content-Type": "application/json",
            "Prefer": "resolution=merge-duplicates,return=minimal",
        }
        client = get_http_client()
        # on_conflict=telefono: sin esto PostgREST resuelve el conflicto por la
        # llave primaria (id) y, como telefono es UNIQUE, el segundo upsert del
        # mismo cliente fallaba con 409 en vez de actualizar su fila.
        r = await client.post(
            f"{SUPABASE_URL}/rest/v1/clientes",
            params={"on_conflict": "telefono"},
            json=datos,
            headers=headers,
        )
        if r.status_code not in (200, 201):
            logger.error(f"Error upsert cliente Supabase {r.status_code}: {r.text}")
        return r.status_code in (200, 201)
    except Exception as e:
        logger.error(f"Error guardando cliente Supabase: {e}")
        return False


# Campos que acepta el tag [CLIENTE:{...}] (= columnas de la tabla clientes)
_CAMPOS_CLIENTE_VALIDOS = {"nombre", "documento", "direccion", "zona", "celular_contacto", "email", "cumpleanos"}
# Nombres alternativos que el modelo puede usar → campo real
_ALIAS_CAMPOS_CLIENTE = {"dni": "documento", "ruc": "documento", "distrito": "zona"}


def _extraer_tag_cliente(respuesta: str) -> tuple[dict | None, str]:
    """
    Busca [CLIENTE:{"nombre": "...", "documento": "...", ...}] en la respuesta del agente.
    Formato JSON (no pipes) para evitar corrupción de datos si algún valor
    (ej. una dirección) contiene "|" o "]" de forma natural.
    Todos los campos son opcionales dentro del JSON — los obligatorios los
    define la regla de negocio (ver prompts.yaml), no el parser.
    Alias aceptados: "dni"/"ruc" → documento, "distrito" → zona.
    Retorna (datos_dict o None, respuesta_sin_tag).
    """
    idx = respuesta.find("[CLIENTE:")
    if idx == -1:
        return None, respuesta

    inicio_json = respuesta.find("{", idx)
    if inicio_json == -1:
        return None, respuesta

    # Recorre el texto contando llaves, respetando comillas/escapes, para
    # encontrar el cierre exacto del objeto JSON aunque contenga texto libre.
    profundidad = 0
    en_string = False
    escape = False
    fin_json = None
    for i in range(inicio_json, len(respuesta)):
        c = respuesta[i]
        if en_string:
            if escape:
                escape = False
            elif c == "\\":
                escape = True
            elif c == '"':
                en_string = False
        else:
            if c == '"':
                en_string = True
            elif c == "{":
                profundidad += 1
            elif c == "}":
                profundidad -= 1
                if profundidad == 0:
                    fin_json = i
                    break
    if fin_json is None:
        return None, respuesta

    resto = respuesta[fin_json + 1:]
    cierre = re.match(r"\s*\]", resto)
    if not cierre:
        return None, respuesta
    fin_tag = fin_json + 1 + cierre.end()

    json_str = respuesta[inicio_json:fin_json + 1]
    try:
        datos_raw = json.loads(json_str)
    except json.JSONDecodeError:
        logger.warning(f"Tag [CLIENTE:] con JSON inválido, se ignora: {json_str[:200]}")
        return None, respuesta

    datos = {}
    for k, v in datos_raw.items():
        k = _ALIAS_CAMPOS_CLIENTE.get(k, k)
        if k in _CAMPOS_CLIENTE_VALIDOS and v is not None and str(v).strip() and k not in datos:
            datos[k] = str(v).strip()
    respuesta_limpia = (respuesta[:idx] + respuesta[fin_tag:]).strip()
    return (datos if datos else None), respuesta_limpia


def _extraer_tag_transferir(respuesta: str) -> tuple[bool, str]:
    """
    Busca [TRANSFERIR] en la respuesta del agente.
    Retorna (encontrado, respuesta_sin_tag).
    """
    encontrado = bool(re.search(r'\[TRANSFERIR\]', respuesta, re.IGNORECASE))
    respuesta_limpia = re.sub(r'\[TRANSFERIR\]\s*', '', respuesta, flags=re.IGNORECASE).strip()
    return encontrado, respuesta_limpia


def _extraer_tag_imagen(respuesta: str) -> tuple[str | None, str]:
    """
    Busca [IMAGEN:clave] en la respuesta del agente (ej. [IMAGEN:catalogo]).
    Retorna (clave o None, respuesta_sin_tag). Si hay varios, usa el primero.
    El tag es invisible para el cliente — siempre se quita del texto.
    """
    match = re.search(r'\[IMAGEN:\s*([a-z0-9_]+)\s*\]', respuesta, re.IGNORECASE)
    clave = match.group(1).lower() if match else None
    respuesta_limpia = re.sub(r'\[IMAGEN:[^\]]*\]\s*', '', respuesta, flags=re.IGNORECASE).strip()
    return clave, respuesta_limpia


def _extraer_tag_comprobante(respuesta: str) -> tuple[bool, str]:
    """
    Busca [COMPROBANTE] en la respuesta del agente (case-insensitive, tolera
    espacios: [ comprobante ]). Lo emite cuando la imagen que mandó el cliente
    es un comprobante de pago. El tag es invisible para el cliente — siempre se
    quita del texto. Retorna (encontrado, respuesta_sin_tag).
    """
    encontrado = bool(re.search(r'\[\s*COMPROBANTE\s*\]', respuesta, re.IGNORECASE))
    respuesta_limpia = re.sub(r'\[\s*COMPROBANTE\s*\]\s*', '', respuesta, flags=re.IGNORECASE).strip()
    return encontrado, respuesta_limpia


# Una bandera emoji son 2 "letras indicadoras regionales" (ej. 🇲 + 🇽 = 🇲🇽).
# El modelo a veces se equivoca de letra (sobre todo pegada a otro emoji) y
# sale la bandera de otro país. Si business.yaml define negocio.bandera, se
# corrige cualquier otra bandera por esa; si está vacía, no se toca nada.
_PATRON_BANDERA = re.compile(r'[\U0001F1E6-\U0001F1FF]{2}')


@functools.lru_cache(maxsize=8)
def _patron_autocorreccion_bandera(bandera: str) -> re.Pattern:
    """
    Si el agente se "autocorrigió" ("🇯🇵... digo 🇲🇽"), tras normalizar quedaría
    "🇲🇽... digo 🇲🇽" — se colapsa a una sola bandera. Tolera un emoji pegado
    antes de la segunda bandera ("🎉🇲🇽 digo, 🎉🇲🇽").
    """
    b = re.escape(bandera)
    return re.compile(
        rf'({b})\s*(?:\.{{2,}}|…|,)?\s*(?:digo|perd[oó]n|mejor dicho),?\s*(?:[^\s\w]\s*)?{b}',
        re.IGNORECASE,
    )


def _normalizar_banderas(respuesta: str) -> str:
    """Reemplaza cualquier bandera distinta de negocio.bandera por esa (si está configurada)."""
    bandera = negocio.bandera()
    if not bandera:
        return respuesta
    respuesta = _PATRON_BANDERA.sub(bandera, respuesta)
    return _patron_autocorreccion_bandera(bandera).sub(r'\1', respuesta)


def _extraer_tag_venta(respuesta: str) -> tuple[str | None, str | None, str]:
    """
    Busca [VENTA: descripción | total] en la respuesta de Claude.
    El total puede llevar el símbolo de moneda delante o no:
    "[VENTA: 2x Producto A | S/120]", "[VENTA: 2x Producto A | $ 1,200.50]",
    "[VENTA: 2x Producto A | 120]".
    Retorna (descripcion, total_str, respuesta_sin_tag).
    """
    match = re.search(r'\[VENTA:\s*(.+?)\s*\|\s*[^\d\]|\n]{0,8}?\s*(\d[\d.,]*)\s*\]', respuesta)
    if match:
        descripcion = match.group(1).strip()
        total = match.group(2).strip()
        respuesta_limpia = re.sub(r'\[VENTA:[^\]]*\]\s*', '', respuesta).strip()
        return descripcion, total, respuesta_limpia
    return None, None, respuesta


# Columnas de atribución. Si la tabla de Supabase aún no las tiene (esquema
# viejo), el insert se reintenta sin ellas para no perder la venta.
_COLUMNAS_ATRIBUCION = ("cerrada_por", "atencion_mixta", "origen", "origen_ad_id", "origen_ad_titulo")


async def _registrar_venta_supabase(
    telefono: str,
    descripcion: str,
    total: float,
    nombre: str | None = None,
    direccion: str | None = None,
    zona: str | None = None,
    cerrada_por: str | None = None,
    atencion_mixta: bool | None = None,
    notas: str | None = None,
    origen: dict | None = None,
) -> bool:
    """Inserta la venta en la tabla ventas de Supabase.

    cerrada_por: "bot" | "vendedor".
    atencion_mixta: True si el otro (agente o vendedor) también atendió en las últimas 48h.
    notas: aviso para revisión (comprobante sin verificar o con otro monto).
    origen: {"origen", "origen_ad_id", "origen_ad_titulo"} desde Evolution (puede ser {}).
    """
    if not SUPABASE_URL or not SUPABASE_KEY:
        logger.warning("SUPABASE_URL/KEY no configurados — venta no registrada")
        return False
    try:
        headers = {
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
            "Content-Type": "application/json",
            "Prefer": "return=minimal",
        }
        data = {"telefono": _normalizar_numero(telefono), "descripcion": descripcion, "total": total}
        if nombre:
            data["nombre"] = nombre
        if direccion:
            data["direccion"] = direccion
        if zona:
            data["zona"] = zona
        if cerrada_por:
            data["cerrada_por"] = cerrada_por
        if atencion_mixta is not None:
            data["atencion_mixta"] = atencion_mixta
        if notas:
            data["notas"] = notas
        for clave, valor in (origen or {}).items():
            if valor:
                data[clave] = valor
        client = get_http_client()
        r = await client.post(f"{SUPABASE_URL}/rest/v1/ventas", json=data, headers=headers)
        if r.status_code == 400 and any(c in data for c in _COLUMNAS_ATRIBUCION):
            # Probable: columnas nuevas aún no creadas → reintentar sin ellas
            logger.warning(f"Insert de venta con atribución falló ({r.text[:200]}) — reintento sin columnas nuevas")
            data = {k: v for k, v in data.items() if k not in _COLUMNAS_ATRIBUCION}
            r = await client.post(f"{SUPABASE_URL}/rest/v1/ventas", json=data, headers=headers)
        if r.status_code == 201:
            logger.info(f"Venta registrada en Supabase: {descripcion} | {negocio.formatear_monto(total)} | {cerrada_por or '-'}")
            return True
        logger.error(f"Error Supabase {r.status_code}: {r.text}")
        return False
    except Exception as e:
        logger.error(f"Error registrando venta en Supabase: {e}")
        return False


async def _tiene_venta_reciente_supabase(telefono: str, desde_horas: int = 24) -> bool:
    """
    True si el cliente registró una venta en Supabase dentro de la ventana dada.
    Fail-safe: si Supabase no responde o falla, asume que SÍ compró (bloquea el
    seguimiento) — es preferible omitir un caso elegible a molestar a alguien
    que ya pagó por un error de red.
    """
    if not SUPABASE_URL or not SUPABASE_KEY:
        return False
    try:
        numero = _normalizar_numero(telefono)
        desde = (datetime.now(timezone.utc) - timedelta(hours=desde_horas)).isoformat()
        headers = {"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}"}
        client = get_http_client()
        r = await client.get(
            f"{SUPABASE_URL}/rest/v1/ventas",
            params={"telefono": f"eq.{numero}", "registrada_en": f"gte.{desde}", "limit": "1"},
            headers=headers,
        )
        if r.status_code == 200:
            return len(r.json()) > 0
        logger.warning(f"Chequeo de venta reciente falló ({r.status_code}) para {numero} — se omite por seguridad")
        return True
    except Exception as e:
        logger.warning(f"Error chequeando venta reciente de {telefono}: {e} — se omite por seguridad")
        return True


def _etiqueta_cierre(cerrada_por: str) -> str:
    """Quién cerró la venta, para el aviso al grupo."""
    return {"bot": f"{negocio.nombre_agente()} 🤖", "vendedor": "vendedor 🙋"}.get(cerrada_por, cerrada_por)


async def _notificar_grupo_venta(telefono: str, descripcion: str, total: str, cerrada_por: str = "bot"):
    """Envía notificación al grupo de WhatsApp cuando se cierra una venta."""
    if not GRUPO_VENTAS_ID:
        return
    numero_limpio = _normalizar_numero(telefono)
    mensaje = (
        f"🎉 *Nueva venta confirmada*\n\n"
        f"👤 Cliente: +{numero_limpio}\n"
        f"📦 Pedido: {descripcion}\n"
        f"💰 Total: {negocio.formatear_monto(total)}\n"
        f"🏁 Cerrada por: {_etiqueta_cierre(cerrada_por)}"
    )
    if _es_venta_domicilio_por_cotizar(descripcion):
        # El agente cobró solo los productos: el total aún no incluye el envío
        mensaje += "\n⚠️ Falta cotizar el envío: súmalo cuando el asesor lo cotice"
    if cerrada_por != "bot":
        mensaje += "\n\n_Registrada automáticamente desde la cotización del vendedor._"
    try:
        await proveedor.enviar_mensaje(GRUPO_VENTAS_ID, mensaje)
    except Exception as e:
        logger.warning(f"No se pudo notificar al grupo de ventas: {e}")


async def _registrar_venta_completa(
    telefono: str,
    descripcion: str,
    total_float: float,
    cerrada_por: str,
    mixta: bool,
    perfil: dict | None = None,
    notas: str | None = None,
    notificar_grupo: bool = True,
) -> bool:
    """
    Registro común de una venta (agente o vendedor): dedup 24h por número,
    insert en `ventas` con atribución + origen, aviso al grupo y actualización
    del perfil del cliente. Retorna True si se registró.
    """
    # Registrar con el número real aunque el chat llegue como @lid (caso real:
    # una venta quedó con el ID interno y no se podía cruzar con nada).
    telefono = await _numero_visible(telefono)
    telefono_limpio = _normalizar_numero(telefono)
    ahora = time.time()
    ultima = _ventas_recientes.get(telefono_limpio, 0)
    if ahora - ultima < DEDUP_VENTA_SEGUNDOS:
        logger.warning(
            f"Venta duplicada ignorada — {telefono_limpio} ya registró "
            f"hace {int(ahora - ultima)}s (ventana: {DEDUP_VENTA_SEGUNDOS}s)"
        )
        return False
    _ventas_recientes[telefono_limpio] = ahora

    perfil = perfil or {}
    origen = await obtener_origen_chat(telefono_limpio)
    registrada = await _registrar_venta_supabase(
        telefono, descripcion, total_float,
        nombre=perfil.get("nombre"),
        direccion=perfil.get("direccion"),
        zona=perfil.get("zona"),
        cerrada_por=cerrada_por,
        atencion_mixta=mixta,
        notas=notas,
        origen=origen,
    )
    if not registrada:
        # Sin esto la venta se anunciaba al grupo aunque no quedara en el reporte
        _ventas_recientes.pop(telefono_limpio, None)
        await _notificar_admins(
            f"⚠️ *No se pudo registrar una venta*\n\n"
            f"👤 +{telefono_limpio}\n📦 {descripcion}\n💰 {negocio.formatear_monto(total_float)}\nRevisar logs del agente."
        )
        return False
    total_txt = f"{total_float:g}"
    if notificar_grupo:  # en ventas de vendedor el aviso ya salió al detectar el pago
        await _notificar_grupo_venta(telefono, descripcion, total_txt, cerrada_por)
    actualizacion_venta = {
        "ultima_compra": datetime.now(timezone.utc).isoformat(),
        "ultimo_producto": descripcion[:200],
        "es_frecuente": True,
    }
    await _upsert_cliente_supabase(telefono, actualizacion_venta)
    logger.info(f"Venta registrada — {descripcion} | {negocio.formatear_monto(total_txt)} | {cerrada_por} — {telefono}")
    return True


async def _ultima_venta_supabase(telefono: str, desde_horas: int = 24) -> dict | None:
    """
    Última venta del número en las últimas `desde_horas` ({id, total,
    cerrada_por, registrada_en, descripcion}) o None. Si Supabase falla también retorna None (se prefiere
    arriesgar un duplicado a perder la venta; el dedup en memoria igual aplica).
    """
    if not SUPABASE_URL or not SUPABASE_KEY:
        return None
    try:
        desde = (datetime.now(timezone.utc) - timedelta(hours=desde_horas)).isoformat()
        headers = {"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}"}
        r = await get_http_client().get(
            f"{SUPABASE_URL}/rest/v1/ventas",
            params={
                "telefono": f"eq.{_normalizar_numero(telefono)}",
                "registrada_en": f"gte.{desde}",
                "select": "id,total,cerrada_por,registrada_en,descripcion",
                "order": "registrada_en.desc",
                "limit": "1",
            },
            headers=headers,
        )
        if r.status_code == 200 and r.json():
            return r.json()[0]
    except Exception as e:
        logger.warning(f"No se pudo consultar la última venta de {telefono}: {e}")
    return None


def _es_venta_domicilio_por_cotizar(descripcion: str | None) -> bool:
    """
    ¿La venta la cerró el agente con el envío aún por cotizar? (el prompt puede
    pedirle que ponga, por ejemplo, "ENVÍO POR COTIZAR" en la descripción del
    [VENTA:] cuando el costo de envío lo calcula después un asesor).
    Se busca solo "POR COTIZAR" para tolerar tildes o mayúsculas.
    """
    return "POR COTIZAR" in (descripcion or "").upper()


def _es_misma_venta(previa: dict, cotizacion_ts: datetime | None, ahora: datetime) -> bool:
    """
    ¿La venta ya registrada corresponde al pedido de esta cotización?
    - Se registró DESPUÉS de enviar la cotización → la cotización ya se usó
      (ej. el cliente manda otra imagen al día siguiente).
    - Se registró hace menos de 24h → la cotización nueva es una revisión.
    `cotizacion_ts` y `ahora` son UTC sin zona (como memory.py).
    """
    try:
        registrada = datetime.fromisoformat(str(previa.get("registrada_en")).replace("Z", "+00:00"))
        registrada = registrada.astimezone(timezone.utc).replace(tzinfo=None)
    except (TypeError, ValueError):
        return True  # sin fecha legible → no arriesgar un duplicado
    if cotizacion_ts is not None and registrada >= cotizacion_ts:
        return True
    return ahora - registrada < timedelta(hours=24)


async def _detectar_cierre_vendedor(
    telefono: str,
    disparador: str,
    imagen_base64: str | None = None,
    imagen_mediatype: str | None = None,
    imagen_mensaje_id: str = "",
) -> bool:
    """
    Registra la venta de un vendedor humano si hay una cotización suya
    ("… Total - <símbolo> X") en las últimas VENTA_VENDEDOR_VENTANA_HORAS y llegó una
    señal de pago:
      - disparador="imagen": el cliente mandó un comprobante. Haiku lo verifica:
        si no es comprobante no se registra; si no se pudo verificar se registra
        con una nota, porque es peor perder una venta real.
      - disparador="pagado": la cotización trae "PAGADO" en la línea del total.
    Si ya hay una venta del número que corresponde a esta misma cotización
    (registrada después de enviarla) o de las últimas 24h (cotización revisada),
    no se duplica. Si el total cambió, se avisa al grupo para corregirla a mano
    (la llave del agente no necesita permiso de UPDATE en `ventas`, a propósito).
    Nunca lanza: un error aquí no debe afectar al webhook.
    """
    if not VENTAS_VENDEDOR_HABILITADO:
        return False
    try:
        ahora = datetime.utcnow()
        historial = await obtener_historial(telefono, limite=200)
        cotizacion = buscar_ultima_cotizacion(historial, ahora, VENTA_VENDEDOR_VENTANA_HORAS)
        if not cotizacion:
            return False
        if disparador == "pagado" and not cotizacion["pagado"]:
            return False

        # Venta de este chat ya detectada (esperando datos o guardada con el
        # número que escribió el cliente, que no es el del chat) → no duplicar
        local = await obtener_venta_vendedor_chat(telefono)
        if local and _es_misma_venta(
            {"registrada_en": local["creada_en"].isoformat() + "+00:00"}, cotizacion["timestamp"], ahora
        ):
            mismo_total = abs(float(local["total"]) - cotizacion["total"]) < 0.01
            if local["estado"] == "pendiente":
                if not mismo_total:
                    # Aún no está en Supabase: se corrige sola antes de guardarse
                    await actualizar_cotizacion_pendiente(telefono, cotizacion["descripcion"], cotizacion["total"])
                    logger.info(f"Venta pendiente actualizada a {negocio.formatear_monto(cotizacion['total'])} — {telefono}")
                else:
                    logger.info(f"Venta de vendedor ya detectada, esperando datos — {telefono}, no se duplica")
                return False
            if not mismo_total:
                await _notificar_admins(
                    f"✏️ *Revisar venta registrada*\n\n"
                    f"👤 {await _identificacion_cliente(telefono, None)}\n"
                    f"Registrada: {negocio.formatear_monto(float(local['total']))} → nueva cotización: {negocio.formatear_monto(cotizacion['total'])}\n"
                    f"Corregir en Supabase o tu sistema de ventas (tabla ventas) si corresponde."
                )
            logger.info(f"Cierre de vendedor ya registrado en este chat — {telefono}, no se duplica")
            return False

        previa = await _ultima_venta_supabase(telefono, desde_horas=VENTA_VENDEDOR_VENTANA_HORAS)
        if previa and _es_misma_venta(previa, cotizacion["timestamp"], ahora):
            total_previo = float(previa.get("total") or 0)
            mismo_total = abs(total_previo - cotizacion["total"]) < 0.01
            if not mismo_total and _es_venta_domicilio_por_cotizar(previa.get("descripcion")):
                # Envío por cotizar: el agente cobró solo los productos y el
                # asesor ahora cobra el envío. No es un error de la venta: se avisa
                # para sumar el envío en Supabase o tu sistema de ventas, sin el "Revisar venta registrada".
                await _notificar_admins(
                    f"🚚 *Envío a domicilio cobrado*\n\n"
                    f"👤 +{_normalizar_numero(telefono)}\n"
                    f"Venta de {negocio.nombre_agente()} (solo productos): {negocio.formatear_monto(total_previo)}\n"
                    f"Cotización del asesor: {negocio.formatear_monto(cotizacion['total'])}\n"
                    f"Si corresponde, suma el envío a esa venta en Supabase o tu sistema de ventas (id {previa.get('id')})."
                )
                logger.info(f"Envío a domicilio cobrado sobre la venta {previa.get('id')} — {telefono}, no se duplica")
                return False
            if not mismo_total:
                logger.warning(
                    f"Cotización cambió tras registrar la venta {previa.get('id')} — {telefono}: "
                    f"{negocio.formatear_monto(total_previo)} → {negocio.formatear_monto(cotizacion['total'])} (revisar a mano)"
                )
                await _notificar_admins(
                    f"✏️ *Revisar venta registrada*\n\n"
                    f"👤 +{_normalizar_numero(telefono)}\n"
                    f"Registrada: {negocio.formatear_monto(total_previo)} → nueva cotización: {negocio.formatear_monto(cotizacion['total'])}\n"
                    f"Corregir en Supabase (tabla ventas, id {previa.get('id')}) si corresponde."
                )
                return False
            logger.info(f"Cierre de vendedor ya registrado para esta cotización — {telefono}, no se duplica")
            return False

        notas = None
        if disparador == "imagen":
            verificacion = None
            if imagen_base64:
                # Con caché: el reenvío al grupo de pagos reutiliza este mismo resultado
                verificacion = await _verificar_imagen(imagen_mensaje_id, imagen_base64, imagen_mediatype)
            if verificacion is None:
                notas = "Comprobante no verificado"
            elif not verificacion["es_comprobante"]:
                logger.info(f"Imagen tras cotización no es comprobante — {telefono}, no se registra")
                return False
            elif verificacion["monto"] and abs(verificacion["monto"] - cotizacion["total"]) > 1:
                notas = (f"Comprobante por {negocio.formatear_monto(verificacion['monto'])}, "
                         f"cotización {negocio.formatear_monto(cotizacion['total'])}")
                await _notificar_admins(
                    f"✏️ *Revisar monto de venta*\n\n👤 +{_normalizar_numero(telefono)}\n{notas}"
                )

        mixta = atencion_mixta(historial, "vendedor", ahora, VENTA_VENDEDOR_VENTANA_HORAS)
        if VENTA_VENDEDOR_ESPERA_DATOS_SEGUNDOS > 0:
            # El aviso al grupo sale ya; la venta se guarda en Supabase con los datos del cliente
            await guardar_venta_vendedor_pendiente(
                telefono, cotizacion["descripcion"], cotizacion["total"], mixta, notas, cotizacion["timestamp"],
            )
            await _notificar_grupo_venta(telefono, cotizacion["descripcion"], f"{cotizacion['total']:g}", "vendedor")
            _programar_espera_datos(telefono)
            logger.info(
                f"Cierre de vendedor detectado ({disparador}) — {telefono}: {negocio.formatear_monto(cotizacion['total'])} "
                f"— esperando datos del cliente hasta {VENTA_VENDEDOR_ESPERA_DATOS_SEGUNDOS // 60} min"
            )
            return True
        cliente = await _consultar_cliente_supabase(telefono)
        registrada = await _registrar_venta_completa(
            telefono, cotizacion["descripcion"], cotizacion["total"], "vendedor", mixta, cliente, notas,
        )
        if registrada:
            logger.info(f"Cierre de vendedor detectado ({disparador}) — {telefono}: {negocio.formatear_monto(cotizacion['total'])}")
        return registrada
    except Exception as e:
        logger.error(f"Error detectando cierre de vendedor para {telefono}: {e}", exc_info=True)
        return False


def _programar_espera_datos(chat: str):
    """Lanza (una sola vez por chat) la espera de los datos del cliente."""
    tarea = _tareas_espera_datos.get(chat)
    if tarea is not None and not tarea.done():
        return
    _tareas_espera_datos[chat] = asyncio.create_task(_esperar_datos_y_registrar(chat))


async def _esperar_datos_y_registrar(chat: str):
    """
    Espera hasta VENTA_VENDEDOR_ESPERA_DATOS_SEGUNDOS (desde el pago) a que el
    cliente mande sus datos. Cada vez que escribe algo nuevo y se queda callado
    un momento, Haiku lee lo que escribió desde la cotización. Si ya están
    nombre + número/documento + dirección se guarda al toque; si no, al vencer el
    plazo se guarda con lo que haya. Nunca lanza.
    """
    datos = None
    try:
        venta = await obtener_venta_vendedor_chat(chat)
        if not venta or venta["estado"] != "pendiente":
            return
        limite = venta["creada_en"] + timedelta(seconds=VENTA_VENDEDOR_ESPERA_DATOS_SEGUNDOS)
        desde = venta["cotizacion_en"] or venta["creada_en"]
        leidos = 0
        while True:
            ahora = datetime.utcnow()
            vencido = ahora >= limite
            textos = textos_del_cliente_desde(await obtener_historial(chat, limite=200), desde)
            if len(textos) > leidos:
                ultimo_ts = textos[-1][0]
                callado = ultimo_ts is None or (ahora - ultimo_ts).total_seconds() >= VENTA_VENDEDOR_SILENCIO_SEGUNDOS
                if callado or vencido:
                    extraidos = await extraer_datos_cliente([t for _, t in textos])
                    leidos = len(textos)
                    if extraidos is not None:
                        datos = extraidos
                    if datos_completos(datos):
                        break
            if vencido:
                break
            espera = min(VENTA_VENDEDOR_REVISION_SEGUNDOS, max(0.05, (limite - ahora).total_seconds()))
            await asyncio.sleep(espera)
    except asyncio.CancelledError:
        raise  # apagado del contenedor: queda 'pendiente' y se retoma al arrancar
    except Exception as e:
        logger.error(f"Error esperando datos del cliente {chat}: {e}", exc_info=True)
    try:
        await _finalizar_venta_vendedor(chat, datos)
    except Exception as e:
        logger.error(f"Error guardando la venta de vendedor de {chat}: {e}", exc_info=True)
    finally:
        _tareas_espera_datos.pop(chat, None)


async def _finalizar_venta_vendedor(chat: str, datos: dict | None) -> bool:
    """Guarda en Supabase (o tu sistema de ventas) la venta pendiente del chat con los datos del cliente."""
    venta = await obtener_venta_vendedor_chat(chat)
    if not venta or venta["estado"] != "pendiente":
        return False
    datos = datos or {}
    minutos = max(1, round(VENTA_VENDEDOR_ESPERA_DATOS_SEGUNDOS / 60))
    notas = [venta["notas"]] if venta["notas"] else []

    # Número del pedido: el real del chat; si WhatsApp solo da el ID interno
    # (@lid sin resolver, caso real), el que escribió el cliente.
    numero_chat = await _numero_visible(chat)
    escrito = normalizar_telefono_local(datos.get("telefono"))
    if numero_chat.endswith("@lid") and escrito:
        telefono_venta = f"{escrito}@s.whatsapp.net"
    else:
        telefono_venta = numero_chat
        if escrito and escrito != _normalizar_numero(numero_chat):
            notas.append(f"Teléfono de contacto: +{escrito}")
    if datos.get("telefono") and not escrito:
        notas.append(f"Teléfono escrito: {datos['telefono']}")

    perfil = dict(await _consultar_cliente_supabase(telefono_venta) or {})
    for campo in ("nombre", "direccion", "zona"):
        if datos.get(campo):
            perfil[campo] = datos[campo]
    if datos.get("documento"):
        notas.append(f"{negocio.documento_identidad()}: {datos['documento']}")
    if datos.get("correo"):
        notas.append(f"Correo: {datos['correo']}")
    if not hay_algun_dato(datos):
        aviso = f"El cliente no entregó datos hasta {minutos} min después de la venta"
        if perfil.get("nombre") or perfil.get("direccion"):
            aviso += " (se usaron los de su perfil)"
        notas.append(aviso)
    elif not datos_completos(datos):
        faltan = [n for c, n in (("nombre", "nombre"), ("direccion", "dirección")) if not datos.get(c)]
        if not (datos.get("telefono") or datos.get("documento")):
            faltan.append(f"número o {negocio.documento_identidad()}")
        notas.append(f"Datos incompletos a los {minutos} min (falta: {', '.join(faltan)})")

    registrada = await _registrar_venta_completa(
        telefono_venta, venta["descripcion"], float(venta["total"]), "vendedor", bool(venta["mixta"]),
        perfil, " · ".join(notas) or None, notificar_grupo=False,
    )
    if not registrada:
        # _registrar_venta_completa ya avisó al grupo; sin la fila, un nuevo comprobante puede reintentar
        await descartar_venta_vendedor(chat)
        return False
    await marcar_venta_vendedor_registrada(chat)

    # Guardar los datos en el perfil del cliente para la próxima compra
    actualizacion = {campo: datos[campo] for campo in ("nombre", "direccion", "zona", "documento") if datos.get(campo)}
    if datos.get("correo"):
        actualizacion["email"] = datos["correo"]
    if datos.get("cumpleanos"):
        actualizacion["cumpleanos"] = datos["cumpleanos"]
    if escrito and escrito != _normalizar_numero(telefono_venta):
        actualizacion["celular_contacto"] = escrito
    if actualizacion:
        await _upsert_cliente_supabase(telefono_venta, actualizacion)
    logger.info(f"Venta de vendedor guardada con datos del cliente — {chat} → {telefono_venta}")
    return True


async def _retomar_ventas_pendientes():
    """Al arrancar: retoma las ventas de vendedor que quedaron esperando datos."""
    try:
        for chat in await listar_ventas_vendedor_pendientes():
            logger.info(f"Retomando venta de vendedor pendiente — {chat}")
            _programar_espera_datos(chat)
    except Exception as e:
        logger.error(f"No se pudieron retomar las ventas pendientes: {e}", exc_info=True)


async def _numero_visible(telefono: str) -> str:
    """
    Devuelve el JID con el número real del cliente, resolviendo el @lid en este
    mismo momento si hace falta (mapeo ya aprendido → base de Evolution).

    ¿Por qué? En un caso real el comprobante de un cliente se reenvió y su venta
    se registró con el ID interno del @lid: su número recién se conoció minutos
    después. Reintentar justo antes de reenviar/registrar recupera la mayoría de
    esos casos. Si no se puede resolver, devuelve el @lid tal cual (nunca lanza).
    """
    if not telefono.endswith("@lid"):
        return telefono
    try:
        numero = await resolver_lid_cacheado(telefono)
        if not numero:
            numero = await resolver_lid_en_evolution(telefono)
            if numero:
                await guardar_mapeo_lid(telefono, numero)
        return numero or telefono
    except Exception as e:
        logger.warning(f"No se pudo resolver el número real de {telefono}: {e}")
        return telefono


async def _identificacion_cliente(telefono: str, pushname: str | None) -> str:
    """Línea '👤 +número — nombre' para los grupos internos (con aviso si es un @lid sin número)."""
    jid = await _numero_visible(telefono)
    nombre = pushname or "sin nombre"
    if jid.endswith("@lid"):
        # El grupo de pagos no puede buscar un ID interno: avisarlo explícitamente
        return f"👤 {nombre} — ⚠️ sin número visible (ID WhatsApp {_normalizar_numero(jid)})"
    return f"👤 +{_normalizar_numero(jid)} — {nombre}"


# ── Verificación de imágenes con Haiku (con caché por mensaje_id) ──
# La misma imagen puede necesitar verificarse en dos lugares (registro de la
# venta del vendedor y reenvío al grupo de pagos): la caché evita pagar dos veces.
_verificaciones_imagen: dict[str, tuple[float, dict]] = {}
CACHE_VERIFICACION_SEGUNDOS = 3600


async def _verificar_imagen(mensaje_id: str, imagen_base64: str | None, imagen_mediatype: str | None) -> dict | None:
    """
    ¿La imagen es un comprobante de pago? → {"es_comprobante", "monto"} o None
    si no se pudo verificar (sin imagen descargada o Haiku falló). Solo se
    cachean los resultados válidos, así un fallo puntual se puede reintentar.
    """
    if not imagen_base64:
        return None
    ahora = time.time()
    vencidas = [k for k, (ts, _) in _verificaciones_imagen.items() if ahora - ts > CACHE_VERIFICACION_SEGUNDOS]
    for k in vencidas:
        _verificaciones_imagen.pop(k, None)
    if mensaje_id and mensaje_id in _verificaciones_imagen:
        return _verificaciones_imagen[mensaje_id][1]
    resultado = await verificar_comprobante(imagen_base64, imagen_mediatype or "image/jpeg")
    if mensaje_id and resultado is not None:
        _verificaciones_imagen[mensaje_id] = (ahora, resultado)
    return resultado


async def _reenviar_comprobante(
    telefono: str,
    imagen_base64: str | None,
    imagen_mediatype: str | None,
    imagen_mensaje_id: str,
    pushname: str | None,
    verificado: bool = True,
    monto: float | None = None,
) -> bool:
    """
    Reenvía el comprobante de pago del cliente al grupo de pagos (GRUPO_PAGOS_ID).

    - Con imagen descargada → manda la foto con un caption de identificación
      (número + nombre en WhatsApp) y, si se conoce, el monto leído del
      comprobante (`monto`, o el de una verificación ya hecha de esa imagen).
    - Sin imagen (la descarga falló o el modelo marcó el tag sin imagen) →
      manda un aviso de texto al mismo grupo pidiendo revisión manual.
    - `verificado=False` → nadie pudo confirmar que sea un comprobante (chat
      pausado y Haiku falló): se reenvía igual, marcado "posible comprobante",
      porque es peor que el grupo de pagos pierda un pago.
    - Dedup por mensaje_id de la imagen (reenvío idéntico se omite).
    - Grupo sin configurar → log y no-op.

    Retorna True si es un comprobante NUEVO que se intentó reenviar (False si
    era un duplicado o el grupo no está configurado).
    """
    if not GRUPO_PAGOS_ID:
        logger.info("GRUPO_PAGOS_ID sin configurar — comprobante no reenviado")
        return False

    if _comprobante_ya_reenviado(imagen_mensaje_id):
        logger.info(f"Comprobante duplicado ignorado — ya reenviado: {imagen_mensaje_id} ({telefono})")
        return False

    quien = await _identificacion_cliente(telefono, pushname)
    numero = _normalizar_numero(telefono)

    if imagen_base64:
        titulo = "🧾 Comprobante de pago" if verificado else "🧾 Posible comprobante de pago (no se pudo verificar)"
        caption = f"{titulo}\n{quien}"
        # Monto leído por Haiku: el que se pasó o el de la caché de verificación
        if monto is None and imagen_mensaje_id in _verificaciones_imagen:
            monto = _verificaciones_imagen[imagen_mensaje_id][1].get("monto")
        if monto:
            caption += f"\n💵 Monto leído: {negocio.formatear_monto(monto)}"
        try:
            ok = await proveedor.enviar_imagen(
                GRUPO_PAGOS_ID,
                caption=caption,
                media_base64=imagen_base64,
                mimetype=imagen_mediatype or "image/jpeg",
            )
            logger.info(f"Comprobante de +{numero} {'reenviado' if ok else 'FALLÓ al reenviar'} al grupo de pagos")
        except Exception as e:
            logger.warning(f"No se pudo reenviar el comprobante de +{numero} al grupo de pagos: {e}")
    else:
        aviso = (
            "⚠️ Comprobante recibido pero no pudimos descargar la imagen, "
            "revisar de forma manual por favor.\n"
            f"{quien}"
        )
        try:
            await proveedor.enviar_mensaje(GRUPO_PAGOS_ID, aviso)
            logger.warning(f"Comprobante de +{numero} sin imagen descargable — aviso de texto enviado al grupo de pagos")
        except Exception as e:
            logger.warning(f"No se pudo enviar el aviso de comprobante de +{numero} al grupo de pagos: {e}")
    return True


async def _alertar_si_pago_sin_venta(telefono: str, pushname: str | None, monto: float | None = None):
    """
    Llegó un comprobante y NO hay venta registrada del cliente en las últimas
    24h → avisar al grupo de ventas para registrarla a mano. Es la red de
    seguridad para "marcar todas las ventas": cubre cotizaciones del vendedor
    con un formato que no reconocemos, montos que no cuadran, etc.
    Nunca lanza.
    """
    try:
        jid = await _numero_visible(telefono)
        local = await obtener_venta_vendedor_chat(telefono)
        if local and (local["estado"] == "pendiente" or datetime.utcnow() - local["creada_en"] < timedelta(hours=24)):
            return  # venta de vendedor ya detectada (esperando datos o guardada con otro número)
        if await _ultima_venta_supabase(jid, desde_horas=24):
            return
        quien = await _identificacion_cliente(jid, pushname)
        linea_monto = f"\n💵 Monto del comprobante: {negocio.formatear_monto(monto)}" if monto else ""
        await _notificar_admins(
            f"💰 *Pago recibido sin venta registrada*\n\n{quien}{linea_monto}\n\n"
            f"El comprobante ya se reenvió al grupo de pagos. "
            f"Por favor registra la venta a mano si corresponde."
        )
        logger.warning(f"Comprobante sin venta registrada en 24h — alerta enviada ({telefono})")
    except Exception as e:
        logger.warning(f"No se pudo revisar si el pago de {telefono} tiene venta: {e}")


async def _reenviar_si_comprobante(
    telefono: str,
    imagen_base64: str | None,
    imagen_mediatype: str | None,
    imagen_mensaje_id: str,
    pushname: str | None,
):
    """
    Imagen que el agente NO va a ver (chat atendido por un vendedor o bot
    pausado): Haiku decide si es un comprobante y, si lo es, se reenvía al
    grupo de pagos igual que cuando la atiende el agente.
    Caso real: un cliente le pagó a un vendedor y el grupo de pagos nunca
    recibió el comprobante. Nunca lanza.
    """
    try:
        if not imagen_base64:
            # Sin imagen no hay forma de saber si era un pago (la venta del
            # vendedor, si había cotización, igual se registra con nota).
            logger.warning(f"Imagen sin descarga en chat sin el agente — no se puede verificar si es comprobante ({telefono})")
            return
        verificacion = await _verificar_imagen(imagen_mensaje_id, imagen_base64, imagen_mediatype)
        if verificacion is not None and not verificacion["es_comprobante"]:
            return
        nuevo = await _reenviar_comprobante(
            telefono, imagen_base64, imagen_mediatype, imagen_mensaje_id, pushname,
            verificado=verificacion is not None,
            monto=(verificacion or {}).get("monto"),
        )
        if nuevo:
            logger.info(f"Comprobante en chat sin el agente reenviado al grupo de pagos ({telefono})")
            await _alertar_si_pago_sin_venta(telefono, pushname, (verificacion or {}).get("monto"))
    except Exception as e:
        logger.error(f"Error revisando comprobante en chat sin el agente ({telefono}): {e}", exc_info=True)


# ── Deduplicación del eco SEND_MESSAGE de los mensajes del propio bot ──
# Cada mensaje que el bot envía vuelve al webhook como evento SEND_MESSAGE
# (necesario para el handoff con el emoji de pausa). Como _procesar_mensaje_cliente YA guardó
# esa respuesta en el historial, volver a guardarla desde el eco la duplicaba,
# corrompiendo la alternancia usuario/asistente y confundiendo al modelo.
# Registramos la firma de cada respuesta enviada; cuando llega su eco, lo
# reconocemos y NO lo guardamos de nuevo. Un mensaje tipeado por un vendedor
# humano no coincide con ninguna firma, así que sí se guarda.
_bot_enviados: dict[str, float] = {}  # firma → timestamp Unix
DEDUP_ECO_SEGUNDOS = 120  # ventana para emparejar un envío con su eco


def _firma_bot(telefono: str, texto: str) -> str:
    return f"{_normalizar_numero(telefono)}|{(texto or '').strip()}"


def _registrar_envio_bot(telefono: str, texto: str):
    """Registra que el bot envió este texto, para reconocer su eco después."""
    ahora = time.time()
    vencidas = [k for k, ts in _bot_enviados.items() if ahora - ts > DEDUP_ECO_SEGUNDOS]
    for k in vencidas:
        _bot_enviados.pop(k, None)
    _bot_enviados[_firma_bot(telefono, texto)] = ahora


def _es_eco_de_bot(telefono: str, texto: str) -> bool:
    """
    True si este mensaje saliente es el eco de una respuesta que el bot ya guardó.
    Consume la firma (un eco por envío), así un mensaje humano idéntico posterior
    sí se registraría.
    """
    firma = _firma_bot(telefono, texto)
    ts = _bot_enviados.get(firma)
    if ts is None:
        return False
    if time.time() - ts > DEDUP_ECO_SEGUNDOS:
        _bot_enviados.pop(firma, None)
        return False
    _bot_enviados.pop(firma, None)
    return True


async def _procesar_mensaje_cliente(
    telefono: str,
    texto_combinado: str,
    imagen_base64: str | None = None,
    imagen_mediatype: str | None = None,
    imagenes_comprobante: list[tuple[str | None, str | None, str]] | None = None,
    pushname: str | None = None,
):
    """Procesa uno o varios mensajes acumulados de un cliente y genera respuesta.

    `imagen_base64` / `imagen_mediatype` son solo para visión (`generar_respuesta`).
    `imagenes_comprobante` es la lista COMPLETA de imágenes del batch de debounce
    (base64 puede ser None si la descarga falló) — se usa solo para el reenvío al
    grupo de pagos cuando el agente emite [COMPROBANTE].
    """
    # El mensaje pasó el chequeo de pausa al llegar por webhook, pero entre
    # ese momento y ahora hubo una espera de debounce (y puede seguir habiendo
    # otra mientras Claude genera la respuesta). Si el vendedor mandó el emoji
    # de pausa en ese intervalo, el chat quedó pausado DESPUÉS de encolar este
    # mensaje — hay que volver a chequear antes de gastar una llamada a Claude
    # o de responder, si no el bot pisa el handoff (bug real).
    if await verificar_pausa(telefono) == EstadoChat.PAUSADO:
        logger.info(f"Mensaje descartado — chat se pausó mientras esperaba en cola: {telefono}")
        # El agente no responde, pero el mensaje queda en el historial para que al
        # retomar sepa qué dijo el cliente mientras lo atendía el vendedor.
        await guardar_mensaje(telefono, "user", texto_combinado)
        # Si entre esos mensajes venía un comprobante, el grupo de pagos igual lo recibe
        for b64, mt, mid in imagenes_comprobante or []:
            await _reenviar_si_comprobante(telefono, b64, mt, mid, pushname)
        return

    if imagen_base64:
        logger.info(f"Mensaje con imagen de {telefono}: {texto_combinado[:80]}")
    else:
        logger.info(f"Mensaje de {telefono}: {texto_combinado[:80]}")

    cliente = await _consultar_cliente_supabase(telefono)
    if cliente:
        logger.info(f"Cliente reconocido: {telefono} — {cliente.get('nombre', 'sin nombre')}")

    historial = await obtener_historial(telefono)
    respuesta = await generar_respuesta(
        texto_combinado,
        historial,
        cliente=cliente,
        imagen_base64=imagen_base64,
        imagen_mediatype=imagen_mediatype,
    )

    # ¿El cliente siguió escribiendo mientras Claude generaba? Todavía no se envió
    # ni guardó nada: rehacer la respuesta con todo junto evita contestar dos veces.
    for _ in range(MAX_REGENERACIONES):
        nuevos = _pending_messages.pop(telefono, None)
        if not nuevos:
            break
        texto_combinado = "\n".join([texto_combinado, *nuevos])
        nuevas_imagenes = _pending_imagen.pop(telefono, [])
        imagenes_comprobante = [*(imagenes_comprobante or []), *nuevas_imagenes]
        img_vision = next((i for i in reversed(nuevas_imagenes) if i[0]), None)
        if img_vision:
            imagen_base64, imagen_mediatype = img_vision[0], img_vision[1]
        pushname = _pending_pushname.pop(telefono, pushname)
        logger.info(f"Cliente siguió escribiendo — se rehace la respuesta: {telefono}")
        respuesta = await generar_respuesta(
            texto_combinado,
            historial,
            cliente=cliente,
            imagen_base64=imagen_base64,
            imagen_mediatype=imagen_mediatype,
        )

    transferir, respuesta = _extraer_tag_transferir(respuesta)
    if transferir:
        await pausar_chat(telefono, timeout_segundos=TIMEOUT_TRANSFERENCIA_SEGUNDOS)
        await _notificar_admins(
            f"🤝 *Transferencia solicitada por {negocio.nombre_agente()}*\n\n"
            f"👤 Cliente: +{_normalizar_numero(telefono)}\n"
            f"💬 Último mensaje: {texto_combinado[:100]}\n\n"
            f"El bot está pausado por 24h para este cliente.\n"
            f"Envía {_emoji_handoff()} en el chat para retomar manualmente."
        )
        logger.info(f"Transferencia automática — chat pausado 24h: {telefono}")

    datos_cliente, respuesta = _extraer_tag_cliente(respuesta)
    if datos_cliente:
        await _upsert_cliente_supabase(telefono, datos_cliente)
        logger.info(f"Perfil de cliente guardado: {telefono} — {datos_cliente}")

    descripcion, total, respuesta = _extraer_tag_venta(respuesta)

    # Solo la bandera del negocio, si está configurada (antes de guardar y de enviar)
    respuesta = _normalizar_banderas(respuesta)

    # El agente puede pedir el envío de una foto de producto con [IMAGEN:clave].
    # `respuesta_cliente` va sin el tag (invisible para el cliente); en el
    # historial SÍ guardamos la versión con el tag, para que en el siguiente
    # turno el agente sepa que ya mandó esa foto y no la repita.
    clave_imagen, respuesta_cliente = _extraer_tag_imagen(respuesta)

    # ¿El agente clasificó la imagen entrante como comprobante de pago?
    es_comprobante, respuesta_cliente = _extraer_tag_comprobante(respuesta_cliente)

    await guardar_mensaje(telefono, "user", texto_combinado)
    await guardar_mensaje(telefono, "assistant", respuesta)

    # Registrar la firma ANTES de enviar: cuando Evolution devuelva el eco
    # SEND_MESSAGE de este mismo texto, el webhook lo reconocerá y no lo
    # guardará de nuevo (ya quedó guardado en la línea anterior).
    # Si la respuesta quedó vacía (era solo un tag, ej. "[COMPROBANTE]"), no
    # mandamos un WhatsApp en blanco al cliente — el historial y el reenvío
    # del comprobante sí siguen su curso.
    enviado = False
    if respuesta_cliente:
        _registrar_envio_bot(telefono, respuesta_cliente)
        enviado = await proveedor.enviar_mensaje(telefono, respuesta_cliente)

    # Enviar la foto de producto si el agente la pidió (después del texto, sin
    # caption). El eco saliente de esta imagen lo ignora el webhook en la rama
    # `msg.es_imagen` — no pausa el chat ni duplica historial.
    if clave_imagen:
        ruta_imagen = obtener_ruta_imagen(clave_imagen)
        if ruta_imagen:
            ok_img = await proveedor.enviar_imagen(telefono, ruta_imagen)
            logger.info(
                f"Imagen '{clave_imagen}' {'enviada' if ok_img else 'FALLÓ'} a {telefono}"
            )

    # Reenviar el comprobante al grupo de pagos si corresponde. Va
    # DESPUÉS de responderle al cliente para que su confirmación no dependa
    # de que el reenvío al grupo funcione.
    hubo_comprobante_nuevo = False
    monto_comprobante = None
    if es_comprobante:
        lote = imagenes_comprobante or []
        if not lote:
            # [COMPROBANTE] en un turno sin imagen (ej. el agente lo re-emite en un
            # turno de solo texto) — no hay nada que reenviar.
            logger.info(f"[COMPROBANTE] sin imagen en el turno — nada que reenviar ({telefono})")
        for b64, mt, mid in lote:
            if await _reenviar_comprobante(telefono, b64, mt, mid, pushname):
                hubo_comprobante_nuevo = True
    elif imagenes_comprobante:
        # Respaldo: el agente NO marcó [COMPROBANTE]. Caso real: a una clienta
        # le respondió "¡Recibido! ✅ pago confirmado" sin el tag y el
        # comprobante nunca llegó al grupo de pagos. Haiku revisa cada imagen
        # descargada; solo se reenvía si confirma que es un comprobante.
        for b64, mt, mid in imagenes_comprobante:
            if not b64:
                continue
            verificacion = await _verificar_imagen(mid, b64, mt)
            if verificacion and verificacion["es_comprobante"]:
                logger.warning(f"El agente no marcó [COMPROBANTE] pero Haiku lo reconoce — se reenvía ({telefono})")
                if await _reenviar_comprobante(telefono, b64, mt, mid, pushname, monto=verificacion.get("monto")):
                    hubo_comprobante_nuevo = True
                    monto_comprobante = verificacion.get("monto")

    if descripcion and total:
        # "1,200.50" / "1200,50" / "290" → float (misma lógica que las cotizaciones)
        total_float = a_float(total) or 0.0
        # Combinar datos del perfil guardado + los recién capturados en este mensaje
        perfil = {**(cliente or {}), **(datos_cliente or {})}
        # El tag [VENTA:] siempre lo emite el agente; mixta si un vendedor también escribió en 48h
        historial_cierre = await obtener_historial(telefono, limite=200)
        mixta = atencion_mixta(historial_cierre, "bot", datetime.utcnow(), VENTA_VENDEDOR_VENTANA_HORAS)
        await _registrar_venta_completa(telefono, descripcion, total_float, "bot", mixta, perfil)
    elif hubo_comprobante_nuevo:
        # Llegó un pago y el agente no cerró la venta en este turno (monto que no
        # cuadra, pedido no claro, etc.) → si tampoco hay una venta reciente,
        # avisar para registrarla a mano. Ninguna venta debe quedar sin marcar.
        await _alertar_si_pago_sin_venta(telefono, pushname, monto_comprobante)

    if not respuesta_cliente:
        # La respuesta del agente era solo tags (ej. "[COMPROBANTE]") — no había
        # nada que mandarle al cliente. NO es un fallo de envío: no disparar la
        # alerta @lid de "no se pudo responder".
        logger.info(f"Respuesta sin texto para el cliente (solo tags) — no se envía nada a {telefono}")
    elif enviado:
        logger.info(f"Respuesta enviada a {telefono}: {respuesta[:80]}")
    else:
        logger.warning(f"No se pudo enviar respuesta a {telefono}")
        # Contactos @lid (WhatsApp sin número real expuesto) son el caso nuevo con
        # más riesgo de fallar el envío. Si pasa, avisar de inmediato para que un
        # vendedor lo busque manualmente en el teléfono — sin esto, el cliente
        # quedaría en silencio total sin que nadie se entere.
        if telefono.endswith("@lid"):
            nombre_visible = pushname or "sin nombre visible"
            await _notificar_admins(
                f"⚠️ *No se pudo responder automáticamente*\n\n"
                f"Este contacto usa el nuevo sistema de identidad de WhatsApp (@lid) "
                f"y no tenemos su número de teléfono real.\n"
                f"👤 Nombre en WhatsApp: {nombre_visible}\n"
                f"🆔 ID interno: {_normalizar_numero(telefono)}\n\n"
                f"Por favor contáctalo manualmente desde el chat en el teléfono del negocio."
            )


async def _debounce_y_procesar(telefono: str):
    """
    Espera DEBOUNCE_SEGUNDOS y luego procesa los mensajes acumulados.

    La espera (sleep) es la ÚNICA fase cancelable: si llega otro mensaje durante
    esos segundos, esta tarea se cancela y otra la reemplaza. Los mensajes quedan
    intactos en _pending_messages, así que no se pierde nada.

    El procesamiento NUNCA se cancela. Se hace en un bucle que drena la cola: si
    llegan mensajes mientras Claude genera la respuesta, se procesan en la siguiente
    vuelta en vez de descartarse. Antes esto se cancelaba a media ejecución y el
    mensaje del cliente (y su respuesta) nunca llegaban a guardarse en el historial,
    por lo que el agente "olvidaba" lo que el cliente acababa de decir.
    """
    try:
        await asyncio.sleep(DEBOUNCE_SEGUNDOS)
    except asyncio.CancelledError:
        return  # Llegó otro mensaje durante la espera — la nueva tarea procesará todo

    # Un solo worker por número drena la cola. Si ya hay uno activo, este sale
    # (el activo tomará los mensajes nuevos en su propio bucle).
    if telefono in _procesando:
        return
    _procesando.add(telefono)
    try:
        while _pending_messages.get(telefono):
            mensajes = _pending_messages.pop(telefono, [])
            imagenes = _pending_imagen.pop(telefono, [])
            pushname = _pending_pushname.pop(telefono, None)
            if not mensajes:
                break
            texto_combinado = "\n".join(mensajes)
            # para visión: la última imagen del batch que sí se descargó
            img_vision = next((i for i in reversed(imagenes) if i[0]), None)
            imagen_base64, imagen_mediatype = (img_vision[0], img_vision[1]) if img_vision else (None, None)
            try:
                await _procesar_mensaje_cliente(
                    telefono,
                    texto_combinado,
                    imagen_base64=imagen_base64,
                    imagen_mediatype=imagen_mediatype,
                    imagenes_comprobante=imagenes,
                    pushname=pushname,
                )
            except Exception as e:
                logger.error(f"Error procesando mensajes de {telefono}: {e}", exc_info=True)
    finally:
        _procesando.discard(telefono)


def _encolar_mensaje(
    telefono: str,
    texto: str,
    imagen_base64: str | None = None,
    imagen_mediatype: str | None = None,
    imagen_mensaje_id: str = "",
    es_imagen: bool = False,
    pushname: str | None = None,
):
    """Acumula el mensaje y (re)arma el timer de debounce para ese número."""
    _pending_messages.setdefault(telefono, []).append(texto)

    # Acumula la imagen aunque la descarga haya fallado (base64 None): así el
    # reenvío puede mandar el aviso de "revisar manual" y dedupear por mensaje_id.
    if es_imagen:
        _pending_imagen.setdefault(telefono, []).append(
            (imagen_base64, imagen_mediatype or "image/jpeg", imagen_mensaje_id or "")
        )

    # Guardar el nombre visible más reciente (fallback si el envío a un @lid falla)
    if pushname:
        _pending_pushname[telefono] = pushname

    # Si ya hay un worker procesando este número, NO cancelamos nada: el mensaje
    # queda en la cola y el worker en curso lo tomará al terminar su batch actual.
    # Cancelar aquí abortaría la generación en curso y perdería el mensaje.
    if telefono in _procesando:
        return

    # En fase de espera solo puede haber una tarea (el sleep). Cancelarla es seguro
    # porque todavía no tocó la cola. La reemplazamos para reiniciar el debounce.
    tarea = _pending_tasks.get(telefono)
    if tarea and not tarea.done():
        tarea.cancel()

    _pending_tasks[telefono] = asyncio.create_task(_debounce_y_procesar(telefono))


def _calcular_ventana_seguimiento(ahora_local: datetime) -> tuple[datetime, datetime] | None:
    """
    Calcula el rango [desde, hasta] (datetimes naive UTC) de "último mensaje"
    elegible para esta pasada. Retorna None si estamos en horario de silencio
    (23:00-08:00 hora local, configurable) — nadie recibe un seguimiento en ese rango.

    Caso normal: ventana relativa de siempre (60-120 min atrás de ahora).

    Caso catch-up (08:00-12:00 hora local, las horas siguientes al fin del
    silencio): además del rango normal, el límite inferior retrocede hasta el
    inicio del silencio nocturno más reciente (23:00 de ayer), para no perder a
    quien quedó inactivo durante toda la noche — si no, esos mensajes ya
    tendrían más de 120 minutos de antigüedad para cuando amanece y nunca
    calificarían.
    """
    hora = ahora_local.hour
    if hora >= SEGUIMIENTO_SILENCIO_DESDE_HORA or hora < SEGUIMIENTO_SILENCIO_HASTA_HORA:
        return None

    ahora_utc = ahora_local.astimezone(timezone.utc).replace(tzinfo=None)
    hasta = ahora_utc - timedelta(minutes=SEGUIMIENTO_MIN_MINUTOS)

    if hora < SEGUIMIENTO_CATCHUP_HASTA_HORA:
        inicio_silencio_local = (
            ahora_local.replace(hour=SEGUIMIENTO_SILENCIO_DESDE_HORA, minute=0, second=0, microsecond=0)
            - timedelta(days=1)
        )
        desde = inicio_silencio_local.astimezone(timezone.utc).replace(tzinfo=None)
    else:
        desde = ahora_utc - timedelta(minutes=SEGUIMIENTO_MAX_MINUTOS)

    return desde, hasta


async def _revisar_conversaciones_abandonadas(ahora_local: datetime | None = None):
    """
    Un ciclo de revisión: busca candidatos, filtra, genera el mensaje y envía a
    los que califican. `ahora_local` es inyectable (default: hora real) para que
    los tests puedan fijar una hora de día segura sin depender de a qué hora
    real corran (evita falsos negativos si el test cae en horario de silencio).
    """
    ahora_local = ahora_local or datetime.now(TZ_NEGOCIO)
    ahora_utc = ahora_local.astimezone(timezone.utc).replace(tzinfo=None)
    ventana = _calcular_ventana_seguimiento(ahora_local)
    if ventana is None:
        logger.info(f"Seguimiento de abandono: horario de silencio (hora local {ahora_local.hour}:00) — omitido este ciclo")
        return
    desde, hasta = ventana

    # Bot pausado para todos (!pausa): el equipo está atendiendo a mano, así que
    # tampoco se mandan seguimientos automáticos hasta el !activa.
    if await bot_esta_pausado():
        logger.info("Seguimiento de abandono: bot pausado globalmente (!pausa) — omitido este ciclo")
        return

    candidatos = await obtener_conversaciones_inactivas(desde, hasta)
    if not candidatos:
        return

    enviados_previos_24h = await contar_seguimientos_ultimas_24h()
    cupo_restante = max(0, SEGUIMIENTO_TOPE_24H - enviados_previos_24h)
    if cupo_restante == 0:
        logger.info(
            f"Seguimiento de abandono: tope diario alcanzado "
            f"({enviados_previos_24h}/{SEGUIMIENTO_TOPE_24H} en 24h) — "
            f"{len(candidatos)} candidatos sin procesar este ciclo"
        )
        return

    enviados_este_ciclo = 0
    for candidato in candidatos:
        if enviados_este_ciclo >= cupo_restante:
            logger.info("Seguimiento de abandono: tope diario alcanzado durante el ciclo — resto queda para el próximo ciclo")
            break

        telefono = candidato["telefono"]
        ultimo_mensaje = candidato["ultimo_mensaje"]
        numero = _normalizar_numero(telefono)

        if numero in BLOCKED_NUMBERS or numero in ADMIN_NUMBERS:
            continue

        # Guard de duplicados/silencio — depende de QUIÉN generó el último
        # registro:
        # - origen="vendedor": ventana FIJA de SEGUIMIENTO_SILENCIO_VENDEDOR_HORAS
        #   desde la actividad del vendedor, sin importar mensajes posteriores.
        #   Un "gracias" del cliente o la respuesta automática del agente a ese
        #   "gracias" NO deben reabrir la elegibilidad mientras el vendedor
        #   sigue gestionando algo (ej. entrega vía courier de varios días).
        # - origen="bot" (o sin registro): guard de siempre — no reenviar
        #   mientras no haya un mensaje nuevo desde ese envío.
        registro = await obtener_registro_seguimiento(telefono)
        if registro:
            if registro.origen == "vendedor":
                silencio_hasta = registro.enviado_en + timedelta(hours=SEGUIMIENTO_SILENCIO_VENDEDOR_HORAS)
                if ahora_utc < silencio_hasta:
                    continue
            elif registro.enviado_en >= ultimo_mensaje:
                continue

        # Transferido a un humano o pausado por el vendedor — no interrumpir
        if await verificar_pausa(telefono) != EstadoChat.ACTIVO:
            continue

        if await _tiene_venta_reciente_supabase(telefono):
            continue

        historial = await obtener_historial(telefono)
        mensaje = await generar_mensaje_seguimiento(historial)
        if not mensaje:
            logger.warning(f"Seguimiento de abandono: no se pudo generar mensaje para {telefono} — se reintenta en el próximo ciclo")
            continue

        _registrar_envio_bot(telefono, mensaje)
        enviado = await proveedor.enviar_mensaje(telefono, mensaje)
        if not enviado:
            logger.warning(f"Seguimiento de abandono: no se pudo enviar a {telefono}")
            continue

        await guardar_mensaje(telefono, "assistant", mensaje)
        await registrar_seguimiento_abandono(telefono)
        enviados_este_ciclo += 1
        total_24h = enviados_previos_24h + enviados_este_ciclo
        logger.info(f"Seguimiento de abandono enviado a {telefono} ({total_24h}/{SEGUIMIENTO_TOPE_24H} en 24h)")
        await _notificar_admins(
            f"🔔 *Seguimiento automático de abandono* (piloto)\n\n"
            f"👤 Cliente: +{numero}\n"
            f"⏱️ Sin actividad desde: {ultimo_mensaje.strftime('%d/%m %H:%M')} UTC\n"
            f"💬 \"{mensaje}\"\n\n"
            f"{total_24h}/{SEGUIMIENTO_TOPE_24H} enviados en las últimas 24h."
        )


async def _ciclo_seguimientos_abandono():
    """
    Cada SEGUIMIENTO_INTERVALO_SEGUNDOS revisa conversaciones inactivas (fuera
    del horario de silencio) sin venta registrada, genera con Claude un mensaje
    de seguimiento adaptado al contexto real, y lo manda una sola vez —
    respetando el tope de 24h.
    """
    if not SEGUIMIENTO_ABANDONO_HABILITADO:
        logger.info("Seguimiento de abandono deshabilitado (SEGUIMIENTO_ABANDONO_HABILITADO=false)")
        return
    logger.info(
        f"Seguimiento de abandono activo — reviso cada {SEGUIMIENTO_INTERVALO_SEGUNDOS}s, "
        f"ventana {SEGUIMIENTO_MIN_MINUTOS}-{SEGUIMIENTO_MAX_MINUTOS}min, "
        f"silencio {SEGUIMIENTO_SILENCIO_DESDE_HORA}:00-{SEGUIMIENTO_SILENCIO_HASTA_HORA}:00 hora local, "
        f"tope {SEGUIMIENTO_TOPE_24H}/24h"
    )
    while True:
        try:
            await asyncio.sleep(SEGUIMIENTO_INTERVALO_SEGUNDOS)
            await _revisar_conversaciones_abandonadas()
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Error en ciclo de seguimiento de abandono: {e}", exc_info=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Inicializa recursos al arrancar el servidor y los libera al apagar."""
    global _http_client
    _http_client = httpx.AsyncClient(timeout=15.0)
    await inicializar_db()
    logger.info("Base de datos SQLite inicializada")
    logger.info("Cliente HTTP compartido inicializado")
    logger.info(f"Proveedor de WhatsApp: {proveedor.__class__.__name__}")
    logger.info(f"Instancia Evolution: {os.getenv('EVOLUTION_INSTANCE', 'agente-ventas')}")
    logger.info(f"Agente de ventas de {negocio.nombre_negocio()} corriendo en puerto {PORT} — entorno: {ENVIRONMENT}")
    tarea_seguimientos = asyncio.create_task(_ciclo_seguimientos_abandono())
    await _retomar_ventas_pendientes()
    yield
    tarea_seguimientos.cancel()
    for tarea in list(_tareas_espera_datos.values()):
        tarea.cancel()  # quedan 'pendiente' en SQLite y se retoman al volver
    await cerrar_pool_evolution()
    await _http_client.aclose()
    logger.info("Cliente HTTP compartido cerrado")


app = FastAPI(
    title=f"Agente de ventas WhatsApp — {negocio.nombre_negocio()}",
    version="1.0.0",
    lifespan=lifespan
)

# Página para asesores humanos: redactar mensajes con la voz del agente (/asesor).
# Se desactiva sola (404) si ASESORES está vacío en .env.
from agent.asesor import router as router_asesor  # noqa: E402
app.include_router(router_asesor)


@app.get("/")
async def health_check():
    """Endpoint de salud para monitoreo."""
    return {
        "status": "ok",
        "agente": negocio.nombre_agente(),
        "negocio": negocio.nombre_negocio(),
        "proveedor": proveedor.__class__.__name__,
    }


@app.post("/webhook")
async def webhook_handler(request: Request):
    """
    Recibe mensajes de WhatsApp via Evolution API.
    Mensajes salientes propios → lógica de handoff con el emoji de pausa (business.yaml)
    Mensajes entrantes → responde con Claude si el chat no está pausado
    """
    # ── Seguridad: solo aceptar webhooks desde la red interna de Docker ──
    if WEBHOOK_SOLO_RED_INTERNA and _viene_de_internet(request):
        origen = request.headers.get("x-forwarded-for", "desconocido")
        logger.warning(f"Webhook rechazado — llegó desde internet (X-Forwarded-For: {origen})")
        raise HTTPException(status_code=403, detail="forbidden")
    # ── Seguridad: token compartido (opcional, para despliegues sin Traefik) ──
    _verificar_token_webhook(request)

    try:
        mensajes = await proveedor.parsear_webhook(request)

        for msg in mensajes:
            if not msg.texto:
                continue

            # ── Mapeo @lid ↔ número real ──
            # Evolution reemplaza el @lid por el número ANTES de mandarnos el
            # webhook cuando lo conoce; si llega un @lid crudo es porque en ese
            # momento no lo conocía. Orden: 1) mapeo ya aprendido, 2) buscarlo en
            # la base de Evolution (ver agent/lid_resolver.py) y, la primera vez,
            # unificar el historial que quedó guardado bajo el @lid.
            if msg.jid_lid:
                if msg.telefono != msg.jid_lid:
                    # Este evento SÍ trajo remoteJidAlt — aprender el mapeo.
                    await guardar_mapeo_lid(msg.jid_lid, msg.telefono)
                else:
                    numero_cacheado = await resolver_lid_cacheado(msg.jid_lid)
                    if not numero_cacheado:
                        numero_cacheado = await resolver_lid_en_evolution(msg.jid_lid)
                        if numero_cacheado:
                            await guardar_mapeo_lid(msg.jid_lid, numero_cacheado)
                            movidos = await unificar_historial_lid(msg.jid_lid, numero_cacheado)
                            logger.info(
                                f"Historial @lid unificado: {msg.jid_lid} → {numero_cacheado} "
                                f"({movidos} mensajes movidos)"
                            )
                    if numero_cacheado:
                        msg.telefono = numero_cacheado

            # ── Deduplicación por ID de mensaje (Evolution puede reenviar el mismo evento) ──
            if _mensaje_ya_procesado(msg.mensaje_id):
                logger.info(f"Mensaje duplicado ignorado — ya procesado: {msg.mensaje_id} ({msg.telefono})")
                continue

            # ── Mensajes salientes (del vendedor) ──
            if msg.es_propio:
                if _emoji_handoff() in msg.texto:
                    estado = await verificar_pausa(msg.telefono)
                    if estado == EstadoChat.PAUSADO:
                        # Estaba pausado → reactivar manualmente
                        await reactivar_chat(msg.telefono)
                        await _notificar_admins(f"▶️ Chat reactivado: {msg.telefono}")
                        logger.info(f"Chat reactivado manualmente: {msg.telefono}")
                    else:
                        # Estaba activo (o expirado) → pausar
                        await pausar_chat(msg.telefono)
                        await _notificar_admins(f"⏸ Chat pausado: {msg.telefono} — reactivación automática en 24h")
                        logger.info(f"Chat pausado: {msg.telefono}")
                elif msg.es_imagen:
                    # Envío saliente con imagen (ej. campaña/broadcast masivo a
                    # muchos contactos) — NUNCA es un vendedor coordinando 1 a 1
                    # (en la operación real eso nunca lleva imagen). Tratarlo
                    # como vendedor real pausaba al agente 24h y silenciaba el
                    # seguimiento en cada cliente que recibía la campaña — bug
                    # real detectado el mismo día que se agregó la auto-pausa. Se ignora sin guardar, sin silenciar, sin
                    # pausar — no toca el estado de la conversación.
                    logger.info(f"Imagen saliente ignorada (probable envío masivo): {msg.telefono}")
                else:
                    # Mensaje saliente sin emoji de pausa y sin imagen. Puede ser:
                    #  (a) el eco de una respuesta que el propio bot ya guardó →
                    #      NO reguardar (evitaría duplicar el historial) y NO
                    #      pausar — si no, el bot se pausaría a sí mismo después
                    #      de cada respuesta que manda y dejaría de contestar.
                    #  (b) un mensaje que un vendedor humano tipeó desde el
                    #      teléfono → SÍ guardar, para que el agente tenga ese
                    #      contexto al retomar, Y pausar al bot — cualquier
                    #      mensaje normal del vendedor detiene al agente igual
                    #      que el emoji de pausa (evita que el bot le responda
                    #      al cliente en paralelo mientras el vendedor gestiona
                    #      algo). La reactivación SIGUE siendo solo con el emoji.
                    # OJO: _es_eco_de_bot CONSUME la firma — llamarlo una sola vez.
                    es_eco = _es_eco_de_bot(msg.telefono, msg.texto)
                    if not es_eco and _es_texto_de_difusion(msg.texto):
                        # (c) parte de una difusión ya detectada (campaña masiva):
                        # queda como contexto para el agente, pero NO pausa al bot —
                        # si el cliente responde a la campaña, el agente lo atiende.
                        await guardar_mensaje(msg.telefono, "assistant", _prefijo_campana() + msg.texto)
                        logger.info(f"Mensaje de campaña guardado (sin pausar): {msg.telefono}")
                    elif not es_eco:
                        await guardar_mensaje(msg.telefono, "assistant", _texto_de_vendedor(msg.texto))
                        # Cotización marcada "PAGADO" → registrar la venta del vendedor
                        if cotizacion_pagada(msg.texto):
                            await _detectar_cierre_vendedor(msg.telefono, "pagado")
                        # Silenciar el auto-seguimiento de abandono para esta
                        # conversación (ver _revisar_conversaciones_abandonadas:
                        # origen="vendedor" usa una ventana fija de silencio, no
                        # el guard normal contra el último mensaje). origen=
                        # "vendedor" también evita que esto consuma el tope de
                        # 24h de envíos reales del bot (bug real: mensajes
                        # normales de vendedores inflaban el conteo y
                        # auto-bloqueaban el ciclo real).
                        await registrar_seguimiento_abandono(msg.telefono, origen="vendedor")
                        pausa_creada = False
                        if await verificar_pausa(msg.telefono) == EstadoChat.PAUSADO:
                            await actualizar_actividad_vendedor(msg.telefono)
                        else:
                            await pausar_chat(msg.telefono)
                            pausa_creada = True
                            await _notificar_admins(
                                f"⏸ Chat pausado automáticamente: {msg.telefono} — "
                                f"mensaje normal del vendedor. Reactivación con {_emoji_handoff()} o automática en 24h."
                            )
                            logger.info(f"Chat pausado automáticamente por mensaje de vendedor: {msg.telefono}")

                        # ¿Con este mensaje el texto llegó al umbral de difusión?
                        # Entonces no era un vendedor: deshacer las pausas que
                        # creó este texto y marcarlo como campaña en esos chats.
                        a_corregir = _registrar_saliente_humano(msg.telefono, msg.texto, pausa_creada)
                        if a_corregir is not None:
                            for tel, pausa in a_corregir + [(msg.telefono, pausa_creada)]:
                                if pausa:
                                    await reactivar_chat(tel)
                                await marcar_ultimo_mensaje_como_campana(tel, msg.texto, _prefijo_campana())
                            logger.info(
                                f"Difusión detectada ({len(a_corregir) + 1} chats en "
                                f"{DIFUSION_VENTANA_SEGUNDOS}s) — pausas revertidas, no se pausará al resto"
                            )
                            await _notificar_admins(
                                f"📣 *Difusión detectada*\n\n"
                                f"💬 \"{_texto_normalizado(msg.texto)[:120]}\"\n\n"
                                f"{negocio.nombre_agente()} NO se pausa en estos chats: si el cliente responde, "
                                f"lo atiende con el contexto de la campaña."
                            )
                    elif await verificar_pausa(msg.telefono) == EstadoChat.PAUSADO:
                        # Eco del propio bot, pero ya había una pausa activa por
                        # otro motivo — renovarla (comportamiento preexistente).
                        await actualizar_actividad_vendedor(msg.telefono)
                continue

            # ── Números bloqueados: solo los atiende el vendedor humano ──
            # Se corta antes del historial, la pausa y Claude → cero tokens.
            # _normalizar_numero ya resuelve LID, así que funciona aunque llegue como @lid.
            if _normalizar_numero(msg.telefono) in BLOCKED_NUMBERS:
                logger.info(f"Mensaje ignorado — número bloqueado: {msg.telefono}")
                continue

            # ── Comandos de control global (desde números autorizados) ──
            if _normalizar_numero(msg.telefono) in ADMIN_NUMBERS:
                texto_cmd = msg.texto.strip().lower()
                if texto_cmd == "!pausa":
                    await pausar_bot_global()
                    await _notificar_admins(
                        f"⏸️ {negocio.nombre_agente()} pausado\n\n"
                        "El bot dejó de responder a clientes. Los vendedores tienen el control.\n\n"
                        f"Enviado por: {_normalizar_numero(msg.telefono)}\n"
                        "Para reactivar escribe: !activa"
                    )
                    logger.info(f"Bot pausado globalmente por: {msg.telefono}")
                    continue
                elif texto_cmd == "!activa":
                    await activar_bot_global()
                    await _notificar_admins(
                        f"▶️ {negocio.nombre_agente()} activo\n\n"
                        "El bot está respondiendo clientes nuevamente.\n\n"
                        f"Enviado por: {_normalizar_numero(msg.telefono)}"
                    )
                    logger.info(f"Bot activado globalmente por: {msg.telefono}")
                    continue

            # ── Comprobante del cliente tras una cotización del vendedor = pago ──
            # Va ANTES de los chequeos de pausa: la mayoría de cierres humanos
            # ocurren con el chat (o el bot entero) pausado.
            if msg.es_imagen:
                await _detectar_cierre_vendedor(
                    msg.telefono, "imagen", msg.imagen_base64, msg.imagen_mediatype,
                    imagen_mensaje_id=msg.mensaje_id,
                )

            # ── Verificar pausa global ──
            if await bot_esta_pausado():
                logger.info(f"Mensaje ignorado — bot pausado globalmente: {msg.telefono}")
                await guardar_mensaje(msg.telefono, "user", msg.texto)  # contexto para cuando se reactive
                if msg.es_imagen:
                    # El agente no la va a ver: el comprobante igual va al grupo de pagos
                    await _reenviar_si_comprobante(
                        msg.telefono, msg.imagen_base64, msg.imagen_mediatype, msg.mensaje_id, msg.pushname,
                    )
                continue

            # ── Mensajes entrantes (del cliente) ──
            estado = await verificar_pausa(msg.telefono)

            if estado == EstadoChat.EXPIRADO:
                # Timeout venció — notificar al vendedor y retomar atención
                await _notificar_admins(f"▶️ Chat reactivado automáticamente: {msg.telefono}")
                logger.info(f"Chat reactivado por timeout: {msg.telefono}")
                # Cae al flujo normal de abajo

            elif estado == EstadoChat.PAUSADO:
                logger.info(f"Mensaje ignorado — chat pausado: {msg.telefono}")
                # Antes se descartaba sin guardar: al retomar, el agente solo veía
                # lo que dijo el vendedor y no lo que respondió el cliente.
                await guardar_mensaje(msg.telefono, "user", msg.texto)
                if msg.es_imagen:
                    # Chat atendido por un vendedor: el comprobante igual va al grupo de pagos
                    await _reenviar_si_comprobante(
                        msg.telefono, msg.imagen_base64, msg.imagen_mediatype, msg.mensaje_id, msg.pushname,
                    )
                continue

            # Flujo normal: acumular mensaje y procesar tras debounce
            # Si el cliente envía varios mensajes seguidos, se esperan DEBOUNCE_SEGUNDOS
            # antes de responder — así el agente responde al contexto completo, no a cada burbuja
            _encolar_mensaje(
                msg.telefono,
                msg.texto,
                imagen_base64=msg.imagen_base64,
                imagen_mediatype=msg.imagen_mediatype,
                imagen_mensaje_id=msg.mensaje_id,
                es_imagen=msg.es_imagen,
                pushname=msg.pushname,
            )

        return {"status": "ok"}

    except Exception as e:
        logger.error(f"Error en webhook: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))
