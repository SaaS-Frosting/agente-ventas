# agent/brain.py — Cerebro del agente: conexión con Claude API

"""
Lógica de IA del agente. Lee el system prompt de prompts.yaml
y genera respuestas usando la API de Anthropic Claude.
"""

import json
import os
import re
import time
import yaml
import logging
from datetime import date, datetime, timezone, timedelta
from anthropic import AsyncAnthropic, APIStatusError
from dotenv import load_dotenv

from agent import negocio

load_dotenv()
logger = logging.getLogger("agente_ventas")

MODELO_PRINCIPAL = os.getenv("CLAUDE_MODEL", "claude-sonnet-5")
MODELO_FALLBACK = "claude-haiku-4-5"

# Sonnet 5 trae "adaptive thinking" activado por defecto: devolvería un bloque
# de razonamiento (facturado como salida) antes del texto. Para un bot de
# WhatsApp queremos respuestas cortas y baratas, así que lo desactivamos y el
# modelo se comporta como Sonnet 4.6 (solo texto), pero con tarifa más baja
# ($2/$10 por 1M vs $3/$15).
THINKING_DESACTIVADO = {"type": "disabled"}

# Caché del system prompt (~20k tokens) por 1 hora en vez de los 5 min por
# defecto. Los clientes suelen tardar más de 5 min en contestar y cada vez que
# la caché expiraba se volvía a escribir el prompt entero: en una auditoría de
# costos era ~3/4 del gasto. Escribir con TTL 1h cuesta 2x la entrada (vs 1.25x),
# pero se reescribe ~10 veces menos.
CACHE_SYSTEM_PROMPT = {"type": "ephemeral", "ttl": "1h"}

# Zona horaria del negocio (calendario.zona_horaria en business.yaml). Se fija
# al arrancar: si la cambias, reinicia el contenedor. Requiere el paquete
# `tzdata` (está en requirements.txt) porque la imagen slim no trae la base IANA.
TZ_NEGOCIO = negocio.zona_horaria()
_DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]

# max_retries=3 → 4 intentos totales antes de caer al fallback
client = AsyncAnthropic(
    api_key=os.getenv("ANTHROPIC_API_KEY"),
    max_retries=3,
)

# Ruta de prompts.yaml (se puede cambiar con PROMPTS_CONFIG, igual que BUSINESS_CONFIG)
RUTA_PROMPTS = os.getenv("PROMPTS_CONFIG") or "config/prompts.yaml"

# Caché del config en memoria — se recarga del disco cada 10 minutos
_config_cache: dict = {}
_cache_timestamp: float = 0.0
_CACHE_TTL = 600  # segundos

# Ventana del seguimiento automático (mismas variables y defaults que main.py),
# para decirle al modelo cuánto tiempo pasó en formato humano.
SEGUIMIENTO_MIN_MINUTOS = int(os.getenv("SEGUIMIENTO_MIN_MINUTOS", "60"))
SEGUIMIENTO_MAX_MINUTOS = int(os.getenv("SEGUIMIENTO_MAX_MINUTOS", "120"))


def extraer_texto(response) -> str:
    """
    Devuelve el texto de la respuesta de Claude uniendo todos los bloques de
    tipo 'text'. Ignora bloques 'thinking' u otros — así el código no se rompe
    si un modelo devuelve razonamiento antes del texto.
    """
    partes = [b.text for b in response.content if getattr(b, "type", None) == "text"]
    return "".join(partes)


# Prefijos con que el webhook guarda los mensajes salientes que NO escribió el agente:
#   [CAMPAÑA dd/mm/aaaa]         difusión masiva (ej. desde una herramienta de difusión)
#   [VENDEDOR dd/mm/aaaa HH:MM]  mensaje que un asesor humano tipeó desde el teléfono
# Antes los del vendedor se guardaban sin marca y el agente creía haberlos
# escrito él: al ver "sus" links de pago o entregas en el día (cosas que su
# prompt le prohíbe) llegó a decirle a una clienta que esos mensajes "no eran
# válidos" (caso real).
_RE_CAMPANA = re.compile(r"^\[CAMPAÑA (\d{2})/(\d{2})/(\d{4})\] ")
_RE_VENDEDOR = re.compile(r"^\[VENDEDOR (\d{2})/(\d{2})/(\d{4}) (\d{2}):(\d{2})\] ")

# Las ofertas (precio especial, descuento, envío gratis) que hizo un vendedor
# valen durante este tiempo desde que las escribió (por defecto 3 días).
OFERTA_VENDEDOR_VIGENCIA_HORAS = int(os.getenv("OFERTA_VENDEDOR_VIGENCIA_HORAS", "72"))
# Si entre dos mensajes pasaron al menos estos días, lo anterior se marca como
# una conversación pasada (ya terminada) para que el agente no retome pedidos,
# pagos o entregas viejas como si estuvieran pendientes.
CONVERSACION_NUEVA_DIAS = int(os.getenv("CONVERSACION_NUEVA_DIAS", "3"))


def _hace(delta: timedelta) -> str:
    """'hace 5 horas', 'hace 2 días'… (para que el modelo no tenga que restar fechas)."""
    horas = int(delta.total_seconds() // 3600)
    if horas < 1:
        return "hace menos de 1 hora"
    if horas < 24:
        return "hace 1 hora" if horas == 1 else f"hace {horas} horas"
    dias = horas // 24
    return "hace 1 día" if dias == 1 else f"hace {dias} días"


def _momento_local(msg: dict) -> datetime | None:
    """
    Momento del mensaje en hora local del negocio, o None si no se conoce.
    - "timestamp": datetime UTC sin tz (así lo guarda memory.py)
    - "fecha": texto "dd/mm/aaaa HH:MM" en hora local (escenarios de evals)
    """
    ts = msg.get("timestamp")
    if isinstance(ts, datetime):
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return ts.astimezone(TZ_NEGOCIO)
    fecha = msg.get("fecha")
    if isinstance(fecha, str):
        try:
            return datetime.strptime(fecha.strip(), "%d/%m/%Y %H:%M").replace(tzinfo=TZ_NEGOCIO)
        except ValueError:
            return None
    return None


def anotar_antiguedad_campanas(
    historial: list[dict], hoy: date | None = None, ahora: datetime | None = None
) -> list[dict]:
    """
    Anota la antigüedad de los mensajes que no escribió el agente, para que el
    modelo solo tenga que leer (calcula mal diferencias de fechas):
    - "[CAMPAÑA dd/mm/aaaa] …" → "[CAMPAÑA dd/mm/aaaa · enviada hace N días] …"
      (vigencia 7 días por defecto, ver prompts.yaml).
    - "[VENDEDOR dd/mm/aaaa HH:MM] …" → "[VENDEDOR dd/mm/aaaa HH:MM · hace 5 horas ·
      ofertas vigentes] …" (o "ofertas vencidas" pasadas OFERTA_VENDEDOR_VIGENCIA_HORAS).
    Solo cambia lo que se le manda a Claude — en la base queda la fecha sola.
    Devuelve dicts con role y content (sin timestamp).
    """
    if ahora is None:
        ahora = datetime.combine(hoy, datetime.min.time().replace(hour=12), TZ_NEGOCIO) if hoy else datetime.now(TZ_NEGOCIO)
    hoy = ahora.date()
    resultado = []
    for msg in historial:
        contenido = msg["content"]
        if msg["role"] == "assistant" and isinstance(contenido, str):
            m = _RE_CAMPANA.match(contenido)
            if m:
                try:
                    dias = (hoy - date(int(m.group(3)), int(m.group(2)), int(m.group(1)))).days
                    cuando = "hoy" if dias <= 0 else ("hace 1 día" if dias == 1 else f"hace {dias} días")
                    contenido = f"[CAMPAÑA {m.group(1)}/{m.group(2)}/{m.group(3)} · enviada {cuando}] " + contenido[m.end():]
                except ValueError:
                    pass  # fecha inválida: se deja tal cual
            m = _RE_VENDEDOR.match(contenido)
            if m:
                try:
                    escrito = datetime(int(m.group(3)), int(m.group(2)), int(m.group(1)),
                                       int(m.group(4)), int(m.group(5)), tzinfo=TZ_NEGOCIO)
                    delta = max(ahora - escrito, timedelta(0))
                    vigencia = "ofertas vigentes" if delta < timedelta(hours=OFERTA_VENDEDOR_VIGENCIA_HORAS) else "ofertas vencidas"
                    contenido = (f"[VENDEDOR {m.group(1)}/{m.group(2)}/{m.group(3)} {m.group(4)}:{m.group(5)}"
                                 f" · {_hace(delta)} · {vigencia}] " + contenido[m.end():])
                except ValueError:
                    pass
        resultado.append({"role": msg["role"], "content": contenido})
    return resultado


def _aviso_conversacion_anterior(anterior: datetime, siguiente: datetime) -> str:
    dias = (siguiente - anterior).days
    return (
        f"[Aviso interno del sistema, no lo escribió el cliente: pasaron {dias} días sin mensajes. "
        f"Todo lo anterior (hasta el {anterior:%d/%m/%Y}) es una conversación pasada que ya terminó: "
        f"sus precios, totales y promos ya NO valen; si repite un pedido, cotízalo con los precios de hoy.]\n"
    )


def preparar_historial(historial: list[dict], ahora: datetime | None = None) -> tuple[list[dict], str]:
    """
    Arma el historial tal como se le manda a Claude:
    1. Quita duplicados consecutivos exactos del agente (bug viejo del eco que
       guardaba cada respuesta dos veces).
    2. Anota antigüedad de campañas y mensajes del vendedor.
    3. Donde entre dos mensajes pasaron >= CONVERSACION_NUEVA_DIAS, antepone al
       mensaje siguiente un aviso de que lo anterior es una conversación pasada.
    Retorna (mensajes, aviso_para_el_mensaje_actual): el segundo es "" salvo que
    el ÚLTIMO mensaje del historial sea viejo — entonces el llamador lo antepone
    al mensaje nuevo del cliente.
    """
    ahora = ahora or datetime.now(TZ_NEGOCIO)
    limpio = []
    for msg in historial:
        previo = limpio[-1] if limpio else None
        if (previo and msg["role"] == "assistant" and previo["role"] == "assistant"
                and msg["content"] == previo["content"]):
            continue
        limpio.append(msg)

    anotados = anotar_antiguedad_campanas(limpio, ahora=ahora)
    corte = timedelta(days=CONVERSACION_NUEVA_DIAS)
    anterior = None
    for original, anotado in zip(limpio, anotados):
        momento = _momento_local(original)
        if momento and anterior and momento - anterior >= corte and isinstance(anotado["content"], str):
            anotado["content"] = _aviso_conversacion_anterior(anterior, momento) + anotado["content"]
        if momento:
            anterior = momento

    aviso_actual = ""
    if anterior and ahora - anterior >= corte:
        aviso_actual = _aviso_conversacion_anterior(anterior, ahora)
    return anotados, aviso_actual


def construir_mensajes(historial: list[dict], contenido_usuario, ahora: datetime | None = None) -> list[dict]:
    """
    Historial preparado + mensaje nuevo del cliente (texto, o lista de bloques
    si trae imagen). Lo usan generar_respuesta y la batería de evals, para que
    ambos le manden a Claude exactamente lo mismo.
    """
    mensajes, aviso = preparar_historial(historial, ahora)
    if aviso:
        if isinstance(contenido_usuario, list):
            contenido_usuario = [{"type": "text", "text": aviso.strip()}, *contenido_usuario]
        else:
            contenido_usuario = aviso + contenido_usuario
    mensajes.append({"role": "user", "content": contenido_usuario})
    return mensajes


def _resumen_tokens(usage) -> str:
    """Tokens de la llamada, incluyendo caché (input_tokens NO incluye lo leído de caché)."""
    leidos = getattr(usage, "cache_read_input_tokens", 0) or 0
    escritos = getattr(usage, "cache_creation_input_tokens", 0) or 0
    return (
        f"tokens: {usage.input_tokens} entrada + {leidos} caché leída + "
        f"{escritos} caché escrita / {usage.output_tokens} salida"
    )


def cargar_config_prompts() -> dict:
    """
    Lee prompts.yaml (RUTA_PROMPTS) con caché en memoria (TTL 10 minutos).

    Si el archivo no se puede leer o tiene un error de formato YAML, se conserva
    la última versión válida en caché (un error al editar no debe dejar al agente
    sin guion). Si nunca hubo una versión válida, se devuelve {} y cada función
    usa sus textos por defecto.
    """
    global _config_cache, _cache_timestamp
    ahora = time.time()
    if not _config_cache or (ahora - _cache_timestamp) > _CACHE_TTL:
        try:
            with open(RUTA_PROMPTS, "r", encoding="utf-8") as f:
                nuevo = yaml.safe_load(f) or {}
            if not isinstance(nuevo, dict):
                raise yaml.YAMLError(f"se esperaba un diccionario y llegó {type(nuevo).__name__}")
            _config_cache = nuevo
        except FileNotFoundError:
            if _config_cache:
                logger.error(f"{RUTA_PROMPTS} no encontrado — se mantiene la versión anterior")
            else:
                logger.error(f"{RUTA_PROMPTS} no encontrado — se usan los textos por defecto")
        except (yaml.YAMLError, OSError, UnicodeDecodeError) as e:
            if _config_cache:
                logger.error(f"prompts.yaml inválido, se mantiene la versión anterior ({RUTA_PROMPTS}): {e}")
            else:
                logger.error(f"prompts.yaml inválido y no hay una versión anterior válida — se usan los textos por defecto ({RUTA_PROMPTS}): {e}")
        # Se marca la hora también si falló: así no se relee el archivo roto en
        # cada mensaje, se reintenta en el siguiente ciclo de 10 minutos.
        _cache_timestamp = ahora
    return _config_cache


def cargar_system_prompt() -> str:
    """Lee el system prompt desde prompts.yaml (RUTA_PROMPTS, default config/prompts.yaml)."""
    config = cargar_config_prompts()
    return config.get(
        "system_prompt",
        f"Eres {negocio.nombre_agente()}, asistente de ventas de {negocio.nombre_negocio()}. Responde en español.",
    )


def obtener_mensaje_error() -> str:
    """Retorna el mensaje de error configurado en prompts.yaml."""
    config = cargar_config_prompts()
    return config.get(
        "error_message",
        f"Ups, tuve un problema técnico en {negocio.nombre_negocio()}. Intenta de nuevo en un momento 🙏",
    )


def obtener_mensaje_fallback() -> str:
    """Retorna el mensaje de fallback configurado en prompts.yaml."""
    config = cargar_config_prompts()
    return config.get("fallback_message", "Hmm, no entendí bien eso 😅 ¿Me lo puedes explicar de otra forma?")


def cargar_feriados() -> set[date]:
    """Feriados / días sin despacho desde calendario.feriados de business.yaml (editable sin rebuild)."""
    return negocio.feriados()


def es_dia_habil(dia: date, feriados: set[date], dias_despacho: set[int] | None = None) -> bool:
    """Día de despacho (calendario.dias_despacho, por defecto L-V) que no sea feriado."""
    if dias_despacho is None:
        dias_despacho = negocio.dias_despacho()
    return dia.weekday() in dias_despacho and dia not in feriados


def siguiente_dia_habil(desde: date, feriados: set[date], dias_despacho: set[int] | None = None) -> date:
    """Primer día de despacho DESPUÉS de `desde` (el plazo de entrega de un pago confirmado ese día)."""
    if dias_despacho is None:
        dias_despacho = negocio.dias_despacho()
    if not dias_despacho:
        dias_despacho = {0, 1, 2, 3, 4}  # config vacía: evita un bucle infinito
    dia = desde + timedelta(days=1)
    while not es_dia_habil(dia, feriados, dias_despacho):
        dia += timedelta(days=1)
    return dia


def dia_de_entrega(ahora: datetime, feriados: set[date], dias_despacho: set[int] | None = None,
                   hora_corte: int | None = None) -> date:
    """
    Día en que sale un pago confirmado en `ahora`:
    - hoy mismo, si hoy es día de despacho y aún no pasó la hora de corte
      (calendario.hora_corte_despacho);
    - si no (o sin hora de corte configurada), el siguiente día de despacho.
    """
    if dias_despacho is None:
        dias_despacho = negocio.dias_despacho()
    hoy = ahora.date()
    if hora_corte is not None and es_dia_habil(hoy, feriados, dias_despacho) and ahora.hour < hora_corte:
        return hoy
    return siguiente_dia_habil(hoy, feriados, dias_despacho)


def obtener_hora_local(ahora: datetime | None = None) -> str:
    """
    Fecha y hora actual en la zona del negocio + día de entrega ya calculado.
    El modelo calculaba mal el "siguiente día hábil" (un sábado prometió
    entrega "mañana" = domingo), así que se lo damos resuelto.
    """
    ahora = ahora or datetime.now(TZ_NEGOCIO)
    feriados = cargar_feriados()
    dias = negocio.dias_despacho()
    corte = negocio.hora_corte_despacho()
    hoy = ahora.date()
    entrega = dia_de_entrega(ahora, feriados, dias, corte)
    lineas = [f"FECHA Y HORA ACTUAL: {_DIAS[ahora.weekday()]} {ahora.strftime('%d/%m/%Y, %H:%M')} (hora local)"]
    if not es_dia_habil(hoy, feriados, dias):
        motivo = "feriado" if hoy in feriados else "día sin despachos"
        lineas.append(f"HOY NO ES DÍA HÁBIL ({motivo}): no hay despachos hoy.")
    if entrega == hoy:
        texto_entrega = (f"ENTREGA SI EL PAGO SE CONFIRMA HOY: hoy mismo ({_DIAS[hoy.weekday()]} "
                         f"{hoy.strftime('%d/%m')}), porque aún no pasa la hora de corte ({corte}:00).")
    else:
        texto_entrega = f"ENTREGA SI EL PAGO SE CONFIRMA HOY: máximo el {_DIAS[entrega.weekday()]} {entrega.strftime('%d/%m')}"
        if entrega == hoy + timedelta(days=1):
            texto_entrega += " (es mañana)."
        else:
            texto_entrega += f" — NO es mañana: nunca digas \"mañana\", di \"el {_DIAS[entrega.weekday()]}\"."
    lineas.append(texto_entrega)
    return "\n".join(lineas)


def construir_contexto_cliente(cliente: dict) -> str:
    """
    Indica al agente qué sabemos del cliente sin revelar sus datos reales
    (solo booleanos derivados de qué campos del perfil están llenos).

    Solo afirma lo que de verdad existe: en un caso real, una fila con
    es_frecuente=true pero sin nombre, documento ni dirección hizo que el agente
    ofreciera "tu dirección de siempre" sin tener ninguna, y el pedido quedó sin
    dirección. Ahora la dirección y el nombre/documento se tratan por separado.
    """
    doc = negocio.documento_identidad()
    zona = negocio.division_envio()
    falta_email = not cliente.get("email")
    falta_cumpleanos = not cliente.get("cumpleanos")
    falta_celular_contacto = not cliente.get("celular_contacto")
    tiene_direccion = bool((cliente.get("direccion") or "").strip())
    tiene_nombre = bool((cliente.get("nombre") or "").strip())
    tiene_documento = bool((cliente.get("documento") or "").strip())

    if tiene_direccion and tiene_nombre and tiene_documento:
        # Perfil completo: texto probado en evals (cambiarlo hizo que el agente
        # volviera a preguntar por la dirección después del pago)
        partes = [
            "---",
            "CONTEXTO DEL CLIENTE:",
            "Este cliente es frecuente y tiene sus datos registrados en el sistema.",
            "",
            "INSTRUCCIONES:",
            f"- NO pidas nombre, {doc} ni dirección de nuevo. Ya los tenemos registrados.",
            "- Si necesita envío, confirma con algo como: '¿Enviamos a tu dirección de siempre?'",
            "- Si el cliente indica una dirección diferente, acepta la nueva sin problema.",
        ]
    else:
        # Perfil incompleto: solo se afirma lo que existe
        if tiene_direccion or tiene_nombre or tiene_documento:
            encabezado = "Este cliente ya nos compró antes, pero su perfil está incompleto."
        else:
            encabezado = (
                f"Este cliente ya nos escribió antes, pero NO tenemos registrados su nombre, {doc} ni dirección: "
                "para esos datos trátalo como cliente nuevo."
            )
        partes = ["---", "CONTEXTO DEL CLIENTE:", encabezado, "", "INSTRUCCIONES:"]
        if tiene_direccion:
            partes.append("- Ya tenemos su dirección: no la pidas de nuevo. Si necesita envío, confirma con algo como: '¿Enviamos a tu dirección de siempre?'. Si indica otra, acéptala.")
        else:
            partes.append(
                f"- NO tenemos su dirección registrada: si necesita envío, pídele dirección y {zona} como a un cliente nuevo. "
                "No hables de una dirección \"de siempre\" ni des por hecho que la conocemos."
            )
        if tiene_nombre and tiene_documento:
            partes.append(f"- Ya tenemos su nombre y {doc}: no pidas nombre ni {doc} de nuevo.")
        elif tiene_nombre:
            partes.append(f"- Ya tenemos su nombre, pero falta su {doc}: pídelo al confirmar el pago (paso 10).")
        elif tiene_documento:
            partes.append(f"- Ya tenemos su {doc}, pero falta su nombre completo: pídelo al confirmar el pago (paso 10).")
        else:
            partes.append(f"- No tenemos su nombre y {doc}: pídelos al confirmar el pago con la lista del paso 10.")

    # Qué datos opcionales se piden (business.yaml → cliente.pedir_*; default: todos)
    if not negocio.pedir_celular_contacto():
        pass  # el negocio no pide celular de contacto: no se menciona
    elif falta_celular_contacto:
        partes.append("- No tenemos su celular de contacto para coordinar la entrega (llamada o mensaje el día de la entrega). Es un dato obligatorio, no opcional — pídeselo una vez. Si dice 'el mismo número' o 'el de WhatsApp' sin escribir los dígitos, explica que por los cambios recientes de WhatsApp la plataforma ya no puede ver el número de quien escribe, así que necesitas que lo mande escrito. Si aun así no lo da después de pedirlo una vez, no insistas más — sigue con normalidad.")
    else:
        partes.append("- Ya tenemos su celular de contacto registrado, no lo vuelvas a pedir.")
    if not negocio.pedir_email():
        pass  # el negocio no pide correo
    elif falta_email:
        partes.append("- No tenemos su correo registrado. Puedes pedírselo una vez, de forma opcional; si no responde o no quiere darlo, sigue sin problema.")
    else:
        partes.append("- Ya tenemos su correo registrado, no lo vuelvas a pedir.")
    if not negocio.pedir_cumpleanos():
        pass  # el negocio no pide cumpleaños
    elif falta_cumpleanos:
        partes.append("- No tenemos su fecha de cumpleaños. Puedes preguntarla de forma opcional; si no responde, sigue sin problema.")
    else:
        partes.append("- Ya tenemos su fecha de cumpleaños registrada, no la vuelvas a pedir.")
    partes.append("- Trátalo como cliente conocido desde el primer mensaje.")
    partes.append("- Si el cliente te da un dato nuevo o corregido (ej. su email), incluye el tag [CLIENTE:{...}] solo con los campos que cambiaron, no hace falta repetir todos.")
    partes.append("---")
    return "\n".join(partes)


async def generar_respuesta(
    mensaje: str,
    historial: list[dict],
    cliente: dict | None = None,
    imagen_base64: str | None = None,
    imagen_mediatype: str | None = None,
) -> str:
    """
    Genera una respuesta usando Claude API.

    Args:
        mensaje: El mensaje nuevo del usuario
        historial: Lista de mensajes anteriores [{"role": "user/assistant", "content": "..."}]
        cliente: Perfil del cliente desde Supabase (opcional)
        imagen_base64: Imagen en base64 enviada por el cliente (opcional)
        imagen_mediatype: MIME type de la imagen (ej: "image/jpeg")

    Returns:
        La respuesta generada por Claude
    """
    # Solo si el mensaje viene vacío y sin imagen se usa el fallback. Antes se
    # cortaba todo lo de < 2 caracteres, y un emoji suelto (🫶, 👍, 😊) cuenta
    # como 1 → el cliente recibía "no entendí" sin que Claude lo viera
    # (caso real). Claude entiende perfecto un emoji o un "ok".
    if not imagen_base64 and (not mensaje or not mensaje.strip()):
        return obtener_mensaje_fallback()

    system_prompt = cargar_system_prompt()

    # Perfil del cliente en un bloque APARTE (sin caché): si se pegara al system
    # prompt, cada combinación de perfil crearía su propia copia en caché del
    # prompt completo (~16k tokens) en vez de reutilizar una sola.
    contexto_cliente = construir_contexto_cliente(cliente) if cliente else ""

    # Construir el contenido del mensaje actual — con imagen si la hay
    if imagen_base64:
        contenido_usuario = [
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": imagen_mediatype or "image/jpeg",
                    "data": imagen_base64,
                },
            },
            {"type": "text", "text": mensaje},
        ]
    else:
        contenido_usuario = mensaje

    # Historial + mensaje actual. Las campañas y mensajes del vendedor llevan su
    # antigüedad y las conversaciones pasadas quedan marcadas (ver preparar_historial).
    mensajes = construir_mensajes(historial, contenido_usuario)

    contexto_hora = obtener_hora_local()

    kwargs = dict(
        max_tokens=1024,
        thinking=THINKING_DESACTIVADO,
        system=[
            {"type": "text", "text": system_prompt, "cache_control": CACHE_SYSTEM_PROMPT},
            *([{"type": "text", "text": contexto_cliente}] if contexto_cliente else []),
            {"type": "text", "text": contexto_hora},
        ],
        messages=mensajes,
    )

    try:
        response = await client.messages.create(model=MODELO_PRINCIPAL, **kwargs)
        respuesta = extraer_texto(response)
        logger.info(f"Respuesta generada ({MODELO_PRINCIPAL}) — {_resumen_tokens(response.usage)}")
        return respuesta

    except APIStatusError as e:
        if e.status_code == 529:
            # Sonnet sobrecargado → intentar con Haiku (sin cache_control, sin retries extra)
            logger.warning(f"Sonnet sobrecargado (529) — fallback a {MODELO_FALLBACK}")
            try:
                # Haiku 4.5 no piensa por defecto — no se pasa 'thinking'
                kwargs_fallback = dict(
                    max_tokens=1024,
                    system="\n\n".join(p for p in (system_prompt, contexto_cliente, contexto_hora) if p),  # Haiku no necesita cache_control
                    messages=mensajes,
                )
                response = await client.messages.create(
                    model=MODELO_FALLBACK,
                    **kwargs_fallback
                )
                respuesta = extraer_texto(response)
                logger.info(
                    f"Respuesta generada ({MODELO_FALLBACK} fallback) — "
                    f"tokens: {response.usage.input_tokens} entrada / {response.usage.output_tokens} salida"
                )
                return respuesta
            except Exception as e2:
                logger.error(f"Error también en fallback Haiku: {e2}")
                return obtener_mensaje_error()
        else:
            logger.error(f"Error Claude API ({e.status_code}): {e}")
            return obtener_mensaje_error()

    except Exception as e:
        logger.error(f"Error Claude API: {e}")
        return obtener_mensaje_error()


def _rango_seguimiento_humano(minimo: int, maximo: int) -> str:
    """
    Ventana del seguimiento en formato humano:
    (60, 120) → 'entre 1 y 2 horas'; (30, 90) → 'entre 30 y 90 minutos'.
    """
    if minimo > 0 and minimo % 60 == 0 and maximo % 60 == 0:
        return f"entre {minimo // 60} y {maximo // 60} horas"
    return f"entre {minimo} y {maximo} minutos"


def _directiva_seguimiento() -> str:
    """Instrucción interna para el mensaje de seguimiento (usa el nombre del agente de business.yaml)."""
    agente = negocio.nombre_agente()
    rango = _rango_seguimiento_humano(SEGUIMIENTO_MIN_MINUTOS, SEGUIMIENTO_MAX_MINUTOS)
    return (
        f"[Instrucción interna — NO es un mensaje del cliente. Han pasado {rango} "
        "desde el último mensaje de esta conversación y el cliente no ha vuelto a escribir. "
        "PRIMERO evalúa si de verdad corresponde un seguimiento: revisa TODA la conversación de "
        "arriba, incluyendo mensajes de un vendedor humano si los hay (ej. coordinando entrega, "
        "enviando voucher de pago). Si ya se ve una venta cerrada/entregada, el cliente ya "
        "agradeció, se despidió, o por cualquier otra razón no queda nada pendiente, responde "
        "ÚNICAMENTE con el texto exacto NO_APLICA (sin comillas, sin nada más) — NO redactes un "
        "mensaje inventando un pendiente que ya no existe. "
        f"Si SÍ corresponde, genera TÚ, como {agente}, un mensaje de seguimiento breve, cálido y de "
        "baja presión para retomar el contacto. Adáptalo EXACTAMENTE a lo que pasó arriba: si "
        "había un pedido en curso sin cerrar, ofrece ayuda a cerrarlo; si el cliente solo saludó o "
        "preguntó algo simple sin llegar a nada concreto, NO asumas que quedó un pedido pendiente "
        "— retoma la conversación de forma natural según lo que sí se habló. No repitas preguntas "
        "ya respondidas ni inventes información que no esté arriba. Máximo 2-3 líneas, con tu "
        "tono de siempre. No incluyas ningún tag interno ([VENTA:], [CLIENTE:], [TRANSFERIR]) "
        "— este mensaje no responde a nada, lo inicias tú.]"
    )


async def generar_mensaje_seguimiento(historial: list[dict]) -> str | None:
    """
    Genera un mensaje de seguimiento PROACTIVO (el agente inicia el contacto, no
    responde a un mensaje nuevo) para conversaciones inactivas, adaptado al
    contexto real de la conversación — no asume que hubo un pedido en curso si
    el cliente solo saludó o preguntó algo simple.

    Retorna None si falla — el llamador debe omitir el envío ese ciclo (nunca
    usar un mensaje genérico de respaldo, precisamente para evitar el problema
    que esto reemplaza: un texto fijo que puede ser inexacto).
    """
    if not historial:
        return None

    system_prompt = cargar_system_prompt()
    mensajes, _ = preparar_historial(historial)
    mensajes.append({"role": "user", "content": _directiva_seguimiento()})

    try:
        response = await client.messages.create(
            model=MODELO_PRINCIPAL,
            max_tokens=300,
            thinking=THINKING_DESACTIVADO,
            system=[{"type": "text", "text": system_prompt, "cache_control": CACHE_SYSTEM_PROMPT}],
            messages=mensajes,
        )
        texto = extraer_texto(response).strip()
        logger.info(f"Mensaje de seguimiento generado — {_resumen_tokens(response.usage)}")
        if not texto or texto.strip().upper() == "NO_APLICA":
            logger.info("Seguimiento omitido — Claude determinó que la conversación ya está resuelta")
            return None
        return texto
    except Exception as e:
        logger.error(f"Error generando mensaje de seguimiento: {e}")
        return None


# Formatos de imagen que acepta la API de Claude. Los stickers de WhatsApp son
# casi siempre image/webp; los animados nuevos (Lottie, "application/was") no
# son imagen y se quedan con el descriptor genérico.
_MEDIATYPES_VISION = {"image/webp", "image/png", "image/jpeg", "image/gif"}

def _prompt_sticker() -> str:
    return (
        f"Esto es un sticker que un cliente mandó por WhatsApp a una {negocio.rubro()}. "
        "Describe en español, en UNA frase corta (máx. 15 palabras), qué muestra y qué "
        "emoción o intención transmite (ej. agradecimiento, risa, saludo, ok, tristeza). "
        "Si tiene texto, cítalo entre comillas. Solo la descripción, sin preámbulo."
    )


def _prompt_comprobante() -> str:
    """Prompt de verificación: los métodos de pago y la moneda salen de business.yaml."""
    metodos = ", ".join(negocio.metodos_pago())
    return (
        f"¿Esta imagen es un comprobante de un pago ya realizado ({metodos}, voucher o constancia "
        f"de operación)? Fotos de productos, direcciones, documentos de identidad ({negocio.documento_identidad()}), "
        "capturas de chat y códigos QR para pagar NO son comprobantes. "
        'Responde solo con JSON: {"es_comprobante": true o false, '
        f'"monto": número en {negocio.nombre_moneda()} o null}}.'
    )


async def verificar_comprobante(imagen_base64: str, mediatype: str) -> dict | None:
    """
    Le pregunta a Haiku si la imagen es un comprobante de pago y por cuánto.
    Retorna {"es_comprobante": bool, "monto": float | None}, o None si no se
    pudo verificar (el llamador decide qué hacer).
    """
    mediatype = (mediatype or "").split(";")[0].strip().lower()
    if mediatype not in _MEDIATYPES_VISION:
        return None
    try:
        response = await client.messages.create(
            model=MODELO_FALLBACK,  # Haiku: clasificar una imagen no necesita Sonnet
            max_tokens=60,
            messages=[{
                "role": "user",
                "content": [
                    {"type": "image", "source": {"type": "base64", "media_type": mediatype, "data": imagen_base64}},
                    {"type": "text", "text": _prompt_comprobante()},
                ],
            }],
        )
        logger.info(f"Comprobante verificado ({MODELO_FALLBACK}) — {_resumen_tokens(response.usage)}")
        match = re.search(r"\{.*\}", extraer_texto(response), re.DOTALL)
        datos = json.loads(match.group(0))
        monto = datos.get("monto")
        return {
            "es_comprobante": datos.get("es_comprobante") is True,
            "monto": float(monto) if isinstance(monto, (int, float)) else None,
        }
    except Exception as e:
        logger.warning(f"No se pudo verificar el comprobante: {e}")
        return None



def _prompt_datos_cliente() -> str:
    """Prompt de extracción: rubro, documentos y división de envío salen de business.yaml."""
    documentos = negocio.documento_identidad()
    if negocio.documento_empresa():
        documentos += f" o {negocio.documento_empresa()}"
    return (
        f"Estos son mensajes que un cliente de una {negocio.rubro()} le escribió por WhatsApp al vendedor, "
        "después de pagar su pedido. Extrae SOLO los datos que el cliente escribió de forma explícita "
        "(no inventes nada). Responde solo con JSON con estas claves (null si no aparece):\n"
        f'{{"nombre": "nombre y apellido", "telefono": "celular tal cual", "documento": "{documentos}", '
        f'"direccion": "dirección de entrega con referencia si la dio", "zona": "{negocio.division_envio()}", '
        '"correo": "email", "cumpleanos": "fecha de nacimiento AAAA-MM-DD"}\n\nMensajes:\n'
    )


async def extraer_datos_cliente(textos: list[str]) -> dict | None:
    """
    Le pide a Haiku los datos de entrega que el cliente escribió.
    Retorna un dict con las claves de ventas.CAMPOS_DATOS_CLIENTE (valores str
    o None), o None si la llamada falló (el llamador sigue sin datos).
    """
    if not textos:
        return None
    try:
        cuerpo = "\n".join(f"- {t[:500]}" for t in textos[-15:])
        response = await client.messages.create(
            model=MODELO_FALLBACK,  # Haiku: leer un formulario corto no necesita Sonnet
            max_tokens=250,
            messages=[{"role": "user", "content": _prompt_datos_cliente() + cuerpo}],
        )
        logger.info(f"Datos del cliente extraídos ({MODELO_FALLBACK}) — {_resumen_tokens(response.usage)}")
        match = re.search(r"\{.*\}", extraer_texto(response), re.DOTALL)
        datos = json.loads(match.group(0))
        # Compatibilidad: si el modelo responde con las claves antiguas, se mapean
        if "documento" not in datos and "dni" in datos:
            datos["documento"] = datos["dni"]
        if "zona" not in datos and "distrito" in datos:
            datos["zona"] = datos["distrito"]
        claves = ("nombre", "telefono", "documento", "direccion", "zona", "correo", "cumpleanos")
        return {
            k: (str(datos.get(k)).strip() if datos.get(k) not in (None, "", "null") else None)
            for k in claves
        }
    except Exception as e:
        logger.warning(f"No se pudieron extraer los datos del cliente: {e}")
        return None


async def describir_sticker(sticker_base64: str, mediatype: str) -> str | None:
    """
    Convierte un sticker en una frase de texto usando Haiku (rápido y barato).
    Se describe en texto en vez de pasarle la imagen al agente para que:
      - quede en el historial (las imágenes no se guardan),
      - nunca se confunda con un comprobante de pago ni se reenvíe al grupo de pagos.
    Retorna None si falla → el llamador usa el descriptor genérico.
    """
    mediatype = (mediatype or "").split(";")[0].strip().lower()
    if mediatype not in _MEDIATYPES_VISION:
        logger.info(f"Sticker con formato no compatible ({mediatype}) — se usa descriptor genérico")
        return None
    try:
        response = await client.messages.create(
            model=MODELO_FALLBACK,  # Haiku: describir un sticker no necesita Sonnet
            max_tokens=60,
            messages=[{
                "role": "user",
                "content": [
                    {"type": "image", "source": {"type": "base64", "media_type": mediatype, "data": sticker_base64}},
                    {"type": "text", "text": _prompt_sticker()},
                ],
            }],
        )
        descripcion = extraer_texto(response).strip().strip('"').rstrip(".")
        logger.info(f"Sticker descrito ({MODELO_FALLBACK}) — {_resumen_tokens(response.usage)}: {descripcion}")
        return descripcion or None
    except Exception as e:
        logger.warning(f"No se pudo describir el sticker (fallback a descriptor genérico): {e}")
        return None
