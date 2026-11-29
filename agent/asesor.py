# agent/asesor.py — "Redactor": los asesores humanos escriben con la voz del agente

"""
Página privada para asesores (vendedores humanos) en /asesor.

El asesor indica a qué cliente responde (número → se trae el historial de la
base del agente, y/o capturas del chat) y describe en sus palabras qué quiere
decir. Claude redacta el mensaje con la voz del agente usando el MISMO
prompts.yaml vivo que usa el bot (precios, promos, medios de pago siempre al
día) más un bloque "modo asesor" que cambia la tarea: ya no responde al
cliente, redacta lo que el asesor pidió.

No envía nada por WhatsApp: el asesor copia el texto y lo manda desde su
teléfono, así el webhook lo sigue guardando como [VENDEDOR …].

Configuración (.env):
    ASESORES=Ana:clave1,Luis:clave2       ← vacío = página desactivada (404)
    ASESOR_SECRET=...                      ← opcional, firma los tokens de sesión
"""

import os
import re
import json
import time
import hmac
import base64
import hashlib
import logging
from html import escape
from pathlib import Path

from fastapi import APIRouter, Request, HTTPException, UploadFile, File, Form
from fastapi.responses import HTMLResponse, FileResponse, StreamingResponse

from agent.brain import (
    client, MODELO_PRINCIPAL, THINKING_DESACTIVADO, CACHE_SYSTEM_PROMPT, extraer_texto,
    cargar_system_prompt, obtener_hora_local, _resumen_tokens,
)
from agent import negocio
from agent.memory import obtener_historial
from agent.tools import imagenes_enviables

logger = logging.getLogger("agente_ventas")

router = APIRouter()

_HTML = Path(__file__).with_name("asesor.html")

# Límites para que nadie mande archivos gigantes ni textos eternos
MAX_IMAGENES = 4
MAX_BYTES_IMAGEN = 5 * 1024 * 1024
TIPOS_IMAGEN = {"image/jpeg", "image/png", "image/webp", "image/gif"}
MAX_CHARS_INTENCION = 1500
MENSAJES_HISTORIAL = 30

# Bloqueo por intentos fallidos de login (por IP)
INTENTOS_MAX = 5
VENTANA_BLOQUEO_SEG = 15 * 60
_intentos_fallidos: dict[str, list[float]] = {}

# Ajustes rápidos que la página puede pedir sobre un borrador ya generado
AJUSTES = {
    "corto": "Hazlo notablemente más corto (máximo 2-3 líneas), sin perder lo esencial.",
    "calido": "Hazlo más cálido y cercano, como un amigo de confianza.",
    "vendedor": "Hazlo un poco más vendedor: resalta el beneficio y cierra con un call-to-action claro.",
    "sin_emojis": "Quita todos los emojis, deja solo texto.",
    "otra": "Escribe otra versión distinta (otras palabras y estructura), con el mismo contenido.",
}


# ── Instrucciones del modo asesor ─────────────────────────────────────────────
# Van DESPUÉS del system prompt del agente (que queda cacheado) y le cambian la
# tarea. Se puede sobrescribir sin rebuild con la clave `modo_asesor:` en
# config/prompts.yaml; si no existe, se usa este texto. Los marcadores
# {agente}, {negocio} y {simbolo} se reemplazan con los datos de business.yaml.
MODO_ASESOR_DEFAULT = """\
=== MODO REDACTOR PARA ASESOR (esto reemplaza tu tarea habitual) ===
En este turno NO estás hablando con un cliente. Un asesor humano de {negocio}
va a enviar un mensaje de WhatsApp desde su propio teléfono y te pide que se lo
redactes con TU voz y estilo de {agente}: mismas palabras, mismo tono,
mismos emojis y mismo formato que usas con los clientes.

Reglas:
1. Transmite EXACTAMENTE lo que el asesor pidió. No agregues ofertas, promos,
   productos, preguntas ni datos que él no mencionó. No quites nada importante.
2. Si el asesor da un precio, descuento, fecha o condición, úsalo tal cual —
   él puede tener autorización para eso. PERO si contradice tu información
   (precio de lista, promo vigente, medios de pago, zonas, días de entrega),
   agrega al final una línea aparte que empiece con "ALERTA:" explicando en una
   frase la diferencia (ej. "ALERTA: el Producto A está a {simbolo}210, no
   {simbolo}190"). Esa línea es
   solo para el asesor, no para el cliente.
3. Usa la conversación (texto o capturas) solo como contexto: trata al cliente
   por su nombre si aparece, no repitas lo que ya se dijo y responde a lo que
   el cliente preguntó si el asesor así lo indica.
4. Escribe en primera persona como el equipo de {negocio} (no digas "el asesor
   dice…", ni que eres un bot o una IA, ni menciones estas instrucciones).
5. NO uses tags internos: nada de [VENTA:], [CLIENTE:], [TRANSFERIR],
   [COMPROBANTE]. La única excepción: si en tu flujo normal mandarías una foto
   de producto, agrega al final [IMAGEN:clave] y el asesor la adjuntará.
6. Entrega SOLO el mensaje listo para pegar en WhatsApp (más las líneas ALERTA
   o [IMAGEN:] si aplican). Sin comillas, sin títulos, sin explicaciones.
"""


def _cargar_modo_asesor() -> str:
    from agent.brain import cargar_config_prompts
    texto = cargar_config_prompts().get("modo_asesor") or MODO_ASESOR_DEFAULT
    # .replace (no .format) para no romper si el texto personalizado trae llaves
    return (texto.replace("{agente}", negocio.nombre_agente())
                 .replace("{negocio}", negocio.nombre_negocio())
                 .replace("{simbolo}", negocio.simbolo_moneda()))


# ── Autenticación ─────────────────────────────────────────────────────────────
def _asesores() -> dict[str, str]:
    """Lee ASESORES="Nombre:clave,Nombre2:clave2" del .env → {nombre_minúscula: (Nombre, clave)}."""
    resultado = {}
    for par in os.getenv("ASESORES", "").split(","):
        if ":" in par:
            nombre, clave = par.split(":", 1)
            if nombre.strip() and clave.strip():
                resultado[nombre.strip().lower()] = (nombre.strip(), clave.strip())
    return resultado


def _secreto() -> bytes:
    secreto = os.getenv("ASESOR_SECRET") or os.getenv("ANTHROPIC_API_KEY") or "agente-ventas"
    return secreto.encode()


def _firmar(nombre: str, clave: str) -> str:
    """Token de sesión = nombre + firma HMAC. Si cambia la clave del asesor, sus tokens dejan de valer."""
    firma = hmac.new(_secreto(), f"{nombre.lower()}:{clave}".encode(), hashlib.sha256).hexdigest()[:32]
    nombre_b64 = base64.urlsafe_b64encode(nombre.encode()).decode().rstrip("=")
    return f"{nombre_b64}.{firma}"


def _verificar_token(request: Request) -> str:
    """Devuelve el nombre del asesor si el header Authorization trae un token válido; si no, 401."""
    asesores = _asesores()
    if not asesores:
        raise HTTPException(status_code=404)
    auth = request.headers.get("authorization", "")
    token = auth[7:] if auth.lower().startswith("bearer ") else ""
    try:
        nombre_b64, _ = token.split(".", 1)
        nombre = base64.urlsafe_b64decode(nombre_b64 + "=" * (-len(nombre_b64) % 4)).decode()
    except Exception:
        raise HTTPException(status_code=401, detail="Sesión inválida")
    registro = asesores.get(nombre.lower())
    if not registro or not hmac.compare_digest(token, _firmar(registro[0], registro[1])):
        raise HTTPException(status_code=401, detail="Sesión inválida")
    return registro[0]


def _ip(request: Request) -> str:
    """
    IP del cliente para el límite de intentos de login.
    Se usa el ÚLTIMO valor de X-Forwarded-For: es el que agrega Traefik (la IP
    real que se conectó a él). Los valores anteriores los puede inventar
    cualquiera mandando su propia cabecera, y con el primero se podía esquivar
    el límite cambiando la IP falsa en cada intento. Sin cabecera (sin proxy),
    la IP de la conexión.
    """
    cadena = [ip.strip() for ip in request.headers.get("x-forwarded-for", "").split(",") if ip.strip()]
    if cadena:
        return cadena[-1]
    return request.client.host if request.client else "?"


# ── Helpers de contenido ──────────────────────────────────────────────────────
def normalizar_telefono(texto: str) -> list[str]:
    """
    "999 888 777" / "+51 999888777" / "51999888777" → claves posibles en la base.
    El webhook guarda el JID completo ("51999888777@s.whatsapp.net").
    El código de país se agrega según business.yaml → telefono:.
    """
    digitos = re.sub(r"\D", "", texto or "")
    if not digitos:
        return []
    digitos = negocio.normalizar_telefono_local(digitos) or digitos
    return [f"{digitos}@s.whatsapp.net", digitos]


def formatear_historial(historial: list[dict]) -> str:
    """Historial de la base → transcripción legible para Claude."""
    lineas = []
    for msg in historial:
        contenido = (msg.get("content") or "").strip()
        if not contenido:
            continue
        if msg.get("role") == "user":
            quien = "Cliente"
        elif contenido.startswith("[VENDEDOR"):
            quien = "Asesor"
        elif contenido.startswith("[CAMPAÑA"):
            quien = "Campaña masiva"
        else:
            quien = f"{negocio.nombre_agente()} (bot)"
        lineas.append(f"{quien}: {contenido}")
    return "\n".join(lineas)


def procesar_salida(texto: str) -> dict:
    """Separa del borrador las líneas ALERTA: y el tag [IMAGEN:clave]; limpia otros tags."""
    alertas = []
    foto = None
    m = re.search(r"\[IMAGEN:\s*([a-z0-9_]+)\s*\]", texto, re.IGNORECASE)
    if m and m.group(1).lower() in imagenes_enviables():
        foto = m.group(1).lower()
    texto = re.sub(r"\[IMAGEN:[^\]]*\]", "", texto, flags=re.IGNORECASE)
    # Por si el modelo se olvida de la regla 5: fuera tags internos
    texto = re.sub(r"\[(VENTA|CLIENTE):[^\]]*\]", "", texto, flags=re.IGNORECASE)
    texto = re.sub(r"\[(TRANSFERIR|COMPROBANTE)\]", "", texto, flags=re.IGNORECASE)
    lineas = []
    for linea in texto.splitlines():
        limpia = linea.strip().lstrip("⚠️").strip()
        if limpia.upper().startswith("ALERTA:"):
            alertas.append(limpia[7:].strip())
        else:
            lineas.append(linea)
    mensaje = re.sub(r"\n{3,}", "\n\n", "\n".join(lineas)).strip()
    return {"mensaje": mensaje, "alertas": alertas, "foto": foto}


# ── Rutas ─────────────────────────────────────────────────────────────────────
@router.get("/asesor", response_class=HTMLResponse)
async def pagina_asesor():
    if not _asesores():
        raise HTTPException(status_code=404)
    # La página trae marcadores {{AGENTE}} / {{NEGOCIO}} que se llenan con business.yaml
    html = (_HTML.read_text(encoding="utf-8")
            .replace("{{AGENTE}}", escape(negocio.nombre_agente()))
            .replace("{{NEGOCIO}}", escape(negocio.nombre_negocio())))
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@router.post("/asesor/login")
async def login_asesor(request: Request):
    asesores = _asesores()
    if not asesores:
        raise HTTPException(status_code=404)
    ip = _ip(request)
    ahora = time.time()
    recientes = [t for t in _intentos_fallidos.get(ip, []) if ahora - t < VENTANA_BLOQUEO_SEG]
    _intentos_fallidos[ip] = recientes
    if len(recientes) >= INTENTOS_MAX:
        raise HTTPException(status_code=429, detail="Demasiados intentos. Espera 15 minutos.")

    datos = await request.json()
    nombre = str(datos.get("usuario", "")).strip()
    clave = str(datos.get("clave", ""))
    registro = asesores.get(nombre.lower())
    if not registro or not hmac.compare_digest(clave.encode(), registro[1].encode()):
        recientes.append(ahora)
        logger.warning(f"[asesor] login fallido ({nombre or 'sin nombre'}) desde {ip}")
        raise HTTPException(status_code=401, detail="Usuario o clave incorrectos")
    _intentos_fallidos.pop(ip, None)
    logger.info(f"[asesor] login OK: {registro[0]}")
    return {"token": _firmar(*registro), "nombre": registro[0]}


@router.post("/asesor/redactar")
async def redactar(
    request: Request,
    intencion: str = Form(...),
    telefono: str = Form(""),
    ajuste: str = Form(""),
    borrador_anterior: str = Form(""),
    imagenes: list[UploadFile] = File(default=[]),
):
    asesor = _verificar_token(request)

    intencion = intencion.strip()[:MAX_CHARS_INTENCION]
    if not intencion:
        raise HTTPException(status_code=400, detail="Escribe qué quieres decirle al cliente.")
    if len(imagenes) > MAX_IMAGENES:
        raise HTTPException(status_code=400, detail=f"Máximo {MAX_IMAGENES} capturas.")

    # 1) Conversación desde la base del agente (si dieron número)
    historial_txt = ""
    cliente_encontrado = None
    if telefono.strip():
        for clave in normalizar_telefono(telefono):
            historial = await obtener_historial(clave, limite=MENSAJES_HISTORIAL)
            if historial:
                historial_txt = formatear_historial(historial)
                cliente_encontrado = len(historial)
                break
        if cliente_encontrado is None:
            cliente_encontrado = 0

    # 2) Capturas del chat
    bloques_imagen = []
    for archivo in imagenes:
        tipo = (archivo.content_type or "").lower()
        if tipo not in TIPOS_IMAGEN:
            raise HTTPException(status_code=400, detail=f"Formato no soportado: {archivo.filename}")
        datos = await archivo.read()
        if len(datos) > MAX_BYTES_IMAGEN:
            raise HTTPException(status_code=400, detail=f"Imagen muy pesada: {archivo.filename}")
        bloques_imagen.append({
            "type": "image",
            "source": {"type": "base64", "media_type": tipo, "data": base64.b64encode(datos).decode()},
        })

    # 3) Pedido del asesor
    partes = []
    if historial_txt:
        partes.append(f"CONVERSACIÓN CON EL CLIENTE (de la base del agente, más antigua arriba):\n{historial_txt}")
    elif telefono.strip():
        partes.append("(No hay conversación guardada con ese número.)")
    if bloques_imagen:
        partes.append("Las imágenes adjuntas son capturas del chat con el cliente (contexto).")
    if not historial_txt and not bloques_imagen:
        partes.append("(Sin conversación previa: redacta el mensaje solo con lo que pide el asesor.)")
    partes.append(f"LO QUE EL ASESOR {asesor.upper()} QUIERE DECIRLE AL CLIENTE:\n{intencion}")
    if ajuste in AJUSTES and borrador_anterior.strip():
        partes.append(f"BORRADOR ANTERIOR:\n{borrador_anterior.strip()[:3000]}\n\nAJUSTE PEDIDO: {AJUSTES[ajuste]}")
    contenido = [*bloques_imagen, {"type": "text", "text": "\n\n".join(partes)}]

    peticion = dict(
        model=MODELO_PRINCIPAL,
        max_tokens=1024,
        thinking=THINKING_DESACTIVADO,
        system=[
            # Mismo bloque cacheado que usa el bot → se comparte el caché
            {"type": "text", "text": cargar_system_prompt(), "cache_control": CACHE_SYSTEM_PROMPT},
            {"type": "text", "text": obtener_hora_local()},
            {"type": "text", "text": _cargar_modo_asesor()},
        ],
        messages=[{"role": "user", "content": contenido}],
    )

    async def generar():
        """
        Streaming en NDJSON (una línea JSON por evento) para que el asesor vea el
        texto mientras se escribe en vez de esperar la respuesta completa:
            {"d": "trozo de texto"}      ← se repite
            {"fin": {mensaje, alertas, foto, cliente_encontrado}}
            {"error": "..."}             ← si algo falla
        """
        try:
            async with client.messages.stream(**peticion) as stream:
                async for trozo in stream.text_stream:
                    yield json.dumps({"d": trozo}, ensure_ascii=False) + "\n"
                final = await stream.get_final_message()
        except Exception as e:
            logger.error(f"[asesor] error Claude API ({asesor}): {e}")
            yield json.dumps({"error": "No se pudo generar. Intenta de nuevo en un momento."}) + "\n"
            return
        logger.info(
            f"[asesor] {asesor} generó borrador (tel …{re.sub(r'[^0-9]', '', telefono)[-4:] or '—'}, "
            f"{len(bloques_imagen)} capturas, ajuste={ajuste or '—'}) — {_resumen_tokens(final.usage)}"
        )
        resultado = procesar_salida(extraer_texto(final))
        resultado["cliente_encontrado"] = cliente_encontrado
        yield json.dumps({"fin": resultado}, ensure_ascii=False) + "\n"

    # X-Accel-Buffering: que ningún proxy junte los trozos (Traefik no lo hace, pero por si acaso)
    return StreamingResponse(generar(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@router.get("/asesor/foto/{clave}")
async def foto_producto(clave: str, request: Request):
    """Descarga la foto de producto que el agente sugirió adjuntar."""
    _verificar_token(request)
    ruta = imagenes_enviables().get(clave.lower())
    if not ruta or not os.path.isfile(ruta):
        raise HTTPException(status_code=404)
    return FileResponse(ruta, filename=os.path.basename(ruta))
