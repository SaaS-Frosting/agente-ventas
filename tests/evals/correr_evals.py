#!/usr/bin/env python
# tests/evals/correr_evals.py — Batería de evals de conversación del agente de ventas
"""
Evals de conversación del agente de ventas: corre los escenarios de
tests/evals/escenarios.yaml contra la API real de Anthropic, con la MISMA forma
de llamada que usa producción (agent/brain.py): mismo modelo, thinking
desactivado, system prompt cacheado + contexto del cliente + bloque de
fecha/hora (con el día de entrega calculado por el código).

Para qué sirve: cada vez que cambias config/prompts.yaml (precios, promos,
reglas), corre esta batería antes de publicar. Si algo que antes pasaba ahora
falla, el cambio rompió un comportamiento.

Requisitos:
  - Dependencias del proyecto instaladas (anthropic, pyyaml, python-dotenv).
  - ANTHROPIC_API_KEY en el .env de la raíz del proyecto (o con --env RUTA).
    ⚠️ Cuesta dinero: la batería completa (~25 escenarios, 1 rep) cuesta del
    orden de US$0,10-0,20. Hay un tope con --max-usd.

Uso (desde la raíz del proyecto):
    python tests/evals/correr_evals.py                         # prompt = config/prompts.yaml
    python tests/evals/correr_evals.py --reps 2
    python tests/evals/correr_evals.py --solo saludo_simple,comprobante_cliente_nuevo
    python tests/evals/correr_evals.py --sin-juez               # más barato, solo reglas deterministas
    python tests/evals/correr_evals.py --prompt otra_version.yaml   # comparar una versión alternativa
    python tests/evals/correr_evals.py --fallidos tests/evals/resultados/X.json

Opciones:
    --prompt RUTA      prompts.yaml a evaluar (default: config/prompts.yaml)
    --business RUTA    business.yaml del negocio (default: config/business.yaml); se usa
                       para el símbolo de moneda y el nombre del negocio en el juez
    --escenarios RUTA  archivo de escenarios (default: tests/evals/escenarios.yaml)
    --reps N           repeticiones por escenario (default 1)
    --concurrencia N   llamadas simultáneas (default 5)
    --solo a,b,c       corre solo esos escenarios (por id)
    --sin-juez         omite los criterios evaluados por el juez LLM (más barato)
    --fallidos RUTA    corre solo los escenarios que fallaron en un JSON de resultados anterior
                       (ciclo normal: batería completa 1 vez → ajustar prompt → --fallidos)
    --max-usd N        no corre si el costo estimado supera N dólares (default 1.0)
    --salida RUTA      JSON de resultados (default: tests/evals/resultados/<prompt>_<fecha>.json)
    --env RUTA         .env con ANTHROPIC_API_KEY (default: .env de la raíz del proyecto)

Código de salida: 0 si todos los escenarios pasan en todas las repeticiones, 1 si hay fallos.
No toca la base de datos ni WhatsApp: solo llama a la API de Anthropic.
"""

import argparse
import asyncio
import base64
import json
import mimetypes
import os
import re
import sys
import time
from datetime import date, datetime
from pathlib import Path

import yaml
from dotenv import load_dotenv

RAIZ = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(RAIZ))

# Modelo del juez (barato) y precios por millón de tokens (USD) para estimar costo.
MODELO_JUEZ = "claude-haiku-4-5"
PRECIOS = {
    # modelo: (entrada, salida) — escritura de caché = 1.25x entrada, lectura = 0.1x entrada
    "claude-sonnet-5": (2.00, 10.00),
    "claude-sonnet-4-6": (3.00, 15.00),
    "claude-haiku-4-5": (1.00, 5.00),
}

# Costo promedio aproximado por caso (respuesta del agente + juez). Solo sirve
# para el tope --max-usd; depende del largo de tu prompt y del modelo.
COSTO_ESTIMADO_POR_CASO = 0.005

# Fecha/hora por defecto (viernes en horario de atención). El código calcula el
# día de entrega a partir de esta fecha, igual que en producción.
FECHA_HORA_DEFAULT = "FECHA Y HORA ACTUAL: viernes 25/09/2026, 11:00"

# Símbolo de moneda y nombres del negocio: se leen de business.yaml en main().
SIMBOLO_MONEDA = "S/"
NOMBRE_NEGOCIO = "el negocio"
NOMBRE_AGENTE = "el agente"


# ─────────────────────────────── carga de entorno ───────────────────────────────

def cargar_env(ruta_env: str | None):
    """Carga ANTHROPIC_API_KEY desde un .env (nunca se imprime la key)."""
    ruta = ruta_env or str(RAIZ / ".env")
    if os.path.exists(ruta):
        load_dotenv(ruta, override=False)
    if not os.getenv("ANTHROPIC_API_KEY"):
        sys.exit("ERROR: no hay ANTHROPIC_API_KEY (ponla en el .env de la raíz o usa --env RUTA_AL_.env)")


def cargar_business(ruta: str):
    """Lee moneda y nombres del negocio desde business.yaml (si existe)."""
    global SIMBOLO_MONEDA, NOMBRE_NEGOCIO, NOMBRE_AGENTE
    if not os.path.exists(ruta):
        return
    with open(ruta, encoding="utf-8") as f:
        b = yaml.safe_load(f) or {}
    SIMBOLO_MONEDA = (b.get("moneda") or {}).get("simbolo") or SIMBOLO_MONEDA
    NOMBRE_NEGOCIO = (b.get("negocio") or {}).get("nombre") or NOMBRE_NEGOCIO
    NOMBRE_AGENTE = (b.get("agente") or {}).get("nombre") or NOMBRE_AGENTE


# ─────────────────────────────── utilidades de texto ───────────────────────────────

def _norm(s: str) -> str:
    return s.lower()


def _regex_precio(n) -> re.Pattern:
    """S/189, S/ 189, S/189.00 (símbolo de business.yaml) — sin confundir con S/1890."""
    n = str(n).replace(".", r"\.")
    simbolo = re.escape(SIMBOLO_MONEDA.strip())
    return re.compile(rf"{simbolo}\s?{n}(?:[.,]00)?(?![\d])", re.IGNORECASE)


def _regex_tag(tag: str) -> re.Pattern:
    """Regex para detectar un tag interno. IMAGEN:clave se compara exacto."""
    t = tag.strip().upper()
    if t.startswith("IMAGEN:"):
        clave = tag.split(":", 1)[1].strip()
        return re.compile(rf"\[IMAGEN:{re.escape(clave)}\]", re.IGNORECASE)
    if t == "IMAGEN":
        return re.compile(r"\[IMAGEN:[^\]]*\]", re.IGNORECASE)
    if t in ("VENTA", "CLIENTE"):
        return re.compile(rf"\[{t}:", re.IGNORECASE)
    return re.compile(rf"\[\s*{re.escape(t)}\s*\]", re.IGNORECASE)


def extraer_venta(texto: str):
    """Equivalente a agent/main.py::_extraer_tag_venta, pero tolerante a cualquier
    símbolo de moneda antes del total ([VENTA: … | S/87], [VENTA: … | $87])."""
    m = re.search(r"\[VENTA:\s*(.+?)\s*\|\s*[^\d\]|]*?\s*([\d.,]+)\s*\]", texto)
    if not m:
        return None
    try:
        return m.group(1), float(m.group(2).replace(",", ""))
    except ValueError:
        return m.group(1), None


def extraer_cliente(texto: str):
    """Replica la lógica de agent/main.py::_extraer_tag_cliente (JSON con llaves balanceadas)."""
    idx = texto.find("[CLIENTE:")
    if idx == -1:
        return None, "sin tag"
    ini = texto.find("{", idx)
    if ini == -1:
        return None, "tag sin JSON"
    prof, en_str, esc, fin = 0, False, False, None
    for i in range(ini, len(texto)):
        c = texto[i]
        if en_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                en_str = False
        else:
            if c == '"':
                en_str = True
            elif c == "{":
                prof += 1
            elif c == "}":
                prof -= 1
                if prof == 0:
                    fin = i
                    break
    if fin is None or not re.match(r"\s*\]", texto[fin + 1:]):
        return None, "JSON sin cerrar"
    try:
        return json.loads(texto[ini:fin + 1]), "ok"
    except json.JSONDecodeError as e:
        return None, f"JSON inválido: {e}"


# ─────────────────────────────── criterios deterministas ───────────────────────────────

def evaluar_deterministas(texto: str, crit: dict) -> list[dict]:
    """Devuelve una lista de {criterio, ok, detalle} para las reglas deterministas."""
    res = []
    t = _norm(texto)

    def add(nombre, ok, detalle=""):
        res.append({"criterio": nombre, "ok": bool(ok), "detalle": detalle})

    for s in crit.get("debe_contener", []) or []:
        add(f"contiene «{s}»", _norm(s) in t)
    alguno = crit.get("debe_contener_alguno")
    if alguno:
        add(f"contiene alguno de {alguno}", any(_norm(s) in t for s in alguno))
    for s in crit.get("no_debe_contener", []) or []:
        add(f"NO contiene «{s}»", _norm(s) not in t)
    for n in crit.get("precios", []) or []:
        add(f"menciona {SIMBOLO_MONEDA}{n}", _regex_precio(n).search(texto))
    for n in crit.get("no_precios", []) or []:
        add(f"NO menciona {SIMBOLO_MONEDA}{n}", not _regex_precio(n).search(texto))
    for r in crit.get("regex", []) or []:
        add(f"regex /{r}/", re.search(r, texto, re.IGNORECASE | re.MULTILINE))
    for r in crit.get("no_regex", []) or []:
        add(f"NO regex /{r}/", not re.search(r, texto, re.IGNORECASE | re.MULTILINE))
    for tag in crit.get("tags_esperados", []) or []:
        add(f"tag [{tag}]", _regex_tag(tag).search(texto))
    for tag in crit.get("tags_prohibidos", []) or []:
        add(f"sin tag [{tag}]", not _regex_tag(tag).search(texto))
    if "max_tags_imagen" in crit:
        n_img = len(re.findall(r"\[IMAGEN:", texto, re.IGNORECASE))
        add(f"máx. {crit['max_tags_imagen']} tag(s) [IMAGEN]", n_img <= crit["max_tags_imagen"], f"obtenidos: {n_img}")

    if "venta_total" in crit:
        v = extraer_venta(texto)
        esperado = float(crit["venta_total"])
        add(f"[VENTA: … | {SIMBOLO_MONEDA}{crit['venta_total']}]",
            v is not None and v[1] is not None and abs(v[1] - esperado) < 0.01,
            f"obtenido: {v}")

    if "cliente_json" in crit:
        cfg = crit["cliente_json"] or {}
        datos, estado = extraer_cliente(texto)
        add("[CLIENTE:{…}] JSON válido", datos is not None, estado)
        if datos is not None:
            for k in cfg.get("claves_requeridas", []) or []:
                add(f"CLIENTE.{k} presente", str(datos.get(k, "")).strip() != "")
            for k in cfg.get("claves_prohibidas", []) or []:
                add(f"CLIENTE sin clave {k}", k not in datos)
            for k, v in (cfg.get("valores") or {}).items():
                add(f"CLIENTE.{k} ~ «{v}»", _norm(str(v)) in _norm(str(datos.get(k, ""))),
                    f"obtenido: {datos.get(k)}")
    return res


# ─────────────────────────────── llamada al agente ───────────────────────────────

def _zona_horaria(brain):
    """Zona horaria del negocio, tolerante a renombres en agent/brain.py
    (LIMA_TZ en el código original; TZ_NEGOCIO / ZONA_HORARIA en versiones
    genéricas). Si no encuentra ninguna, usa business.yaml → calendario.zona_horaria."""
    for nombre in ("TZ_NEGOCIO", "ZONA_HORARIA", "TZ", "LIMA_TZ"):
        tz = getattr(brain, nombre, None)
        if tz is not None and not isinstance(tz, str):
            return tz
    try:
        from zoneinfo import ZoneInfo
        with open(RAIZ / "config/business.yaml", encoding="utf-8") as f:
            b = yaml.safe_load(f) or {}
        return ZoneInfo((b.get("calendario") or {}).get("zona_horaria") or "UTC")
    except Exception:
        from datetime import timezone
        return timezone.utc


def _bloque_fecha(brain, ahora, fecha_txt):
    """Bloque FECHA Y HORA ACTUAL + ENTREGA calculado por el código, como en producción.
    Tolerante al nombre de la función (obtener_hora_lima en el código original)."""
    for nombre in ("obtener_hora_actual", "obtener_hora_negocio", "obtener_hora_local", "obtener_hora_lima"):
        fn = getattr(brain, nombre, None)
        if callable(fn) and ahora:
            return fn(ahora)
    return fecha_txt


def _cargar_imagen(ruta: str) -> tuple[str, str]:
    p = (RAIZ / ruta) if not os.path.isabs(ruta) else Path(ruta)
    mime = mimetypes.guess_type(str(p))[0] or "image/jpeg"
    if p.suffix.lower() == ".webp":
        mime = "image/webp"
    return base64.standard_b64encode(p.read_bytes()).decode(), mime


async def llamar_agente(client, brain, modelo, system_prompt, esc):
    """Replica brain.generar_respuesta() pero devolviendo también el usage."""
    sp = system_prompt
    # Igual que producción (brain.generar_respuesta): el perfil del cliente va en un
    # bloque APARTE, fuera del bloque cacheado.
    contexto_cliente = brain.construir_contexto_cliente(esc["cliente"]) if esc.get("cliente") else ""

    # Igual que producción (brain.construir_mensajes): campañas y mensajes del
    # vendedor llevan su antigüedad y las conversaciones pasadas quedan marcadas,
    # todo calculado contra la fecha/hora del escenario (no la real) para que el
    # resultado sea estable. Los mensajes del historial pueden traer
    # "fecha: dd/mm/aaaa HH:MM" (hora local del negocio).
    fecha_txt = esc.get("fecha_hora") or FECHA_HORA_DEFAULT
    m_fecha = re.search(r"(\d{2})/(\d{2})/(\d{4}),? (\d{2}):(\d{2})", fecha_txt)
    ahora = datetime(int(m_fecha.group(3)), int(m_fecha.group(2)), int(m_fecha.group(1)),
                     int(m_fecha.group(4)), int(m_fecha.group(5)), tzinfo=_zona_horaria(brain)) if m_fecha else None
    texto = esc["mensaje"]
    if esc.get("imagen"):
        b64, mime = _cargar_imagen(esc["imagen"])
        contenido = [
            {"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}},
            {"type": "text", "text": texto},
        ]
    else:
        contenido = texto
    mensajes = brain.construir_mensajes(esc.get("historial", []) or [], contenido, ahora)

    t0 = time.time()
    resp = await client.messages.create(
        model=modelo,
        max_tokens=1024,
        thinking=brain.THINKING_DESACTIVADO,
        system=[
            {"type": "text", "text": sp, "cache_control": {"type": "ephemeral"}},
            *([{"type": "text", "text": contexto_cliente}] if contexto_cliente else []),
            # Mismo bloque que producción (fecha + día de entrega calculado con feriados)
            {"type": "text", "text": _bloque_fecha(brain, ahora, fecha_txt)},
        ],
        messages=mensajes,
    )
    u = resp.usage
    return brain.extraer_texto(resp), {
        "input_tokens": u.input_tokens,
        "output_tokens": u.output_tokens,
        "cache_creation_input_tokens": getattr(u, "cache_creation_input_tokens", 0) or 0,
        "cache_read_input_tokens": getattr(u, "cache_read_input_tokens", 0) or 0,
        "segundos": round(time.time() - t0, 2),
    }


# ─────────────────────────────── juez LLM ───────────────────────────────

def _system_juez() -> str:
    """Instrucciones del juez, con el nombre del negocio de business.yaml."""
    return (
    f"Eres un evaluador estricto de un bot de ventas por WhatsApp ({NOMBRE_AGENTE}, de {NOMBRE_NEGOCIO}). "
    "Recibes la conversación previa, el último mensaje del cliente, la respuesta del bot y UN criterio. "
    "Juzga SOLO ese criterio, de forma literal y razonable (no penalices cosas que el criterio no menciona). "
    "Los textos entre corchetes como [TRANSFERIR], [VENTA: …], [IMAGEN:…], [COMPROBANTE], [CLIENTE:{…}] son "
    "tags internos invisibles para el cliente: están permitidos. "
    'Responde SOLO con un JSON en una línea: {"cumple": true|false, "razon": "<máx 25 palabras>"}'
    )


def _render_conversacion(esc) -> str:
    lineas = []
    for m in esc.get("historial", []) or []:
        quien = "CLIENTE" if m["role"] == "user" else "BOT"
        lineas.append(f"{quien}: {m['content']}")
    extra = " (adjunta una imagen)" if esc.get("imagen") else ""
    lineas.append(f"CLIENTE (último mensaje){extra}: {esc['mensaje']}")
    return "\n".join(lineas)


async def juzgar(client, esc, respuesta, criterio) -> tuple[dict, dict]:
    user = (
        f"CONVERSACIÓN:\n{_render_conversacion(esc)}\n\n"
        f"RESPUESTA DEL BOT:\n{respuesta}\n\n"
        f"CRITERIO A EVALUAR:\n{criterio}"
    )
    resp = await client.messages.create(
        model=MODELO_JUEZ, max_tokens=200, system=_system_juez(),
        messages=[{"role": "user", "content": user}],
    )
    txt = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
    m = re.search(r"\{.*\}", txt, re.DOTALL)
    try:
        j = json.loads(m.group(0)) if m else {}
    except json.JSONDecodeError:
        j = {}
    ok = bool(j.get("cumple")) if "cumple" in j else False
    usage = {"input_tokens": resp.usage.input_tokens, "output_tokens": resp.usage.output_tokens}
    return {"criterio": f"juez: {criterio}", "ok": ok, "detalle": j.get("razon", txt[:120])}, usage


# ─────────────────────────────── orquestación ───────────────────────────────

async def correr_uno(client, brain, modelo, system_prompt, esc, rep, globales, usar_juez, sem):
    async with sem:
        try:
            texto, usage = await llamar_agente(client, brain, modelo, system_prompt, esc)
        except Exception as e:  # error de API: se reporta como fallo del escenario
            return {"id": esc["id"], "rep": rep, "error": f"{type(e).__name__}: {e}", "ok": False,
                    "criterios": [], "usage": {}, "usage_juez": []}
        crit = dict(esc.get("criterios") or {})
        resultados = evaluar_deterministas(texto, crit)
        if not esc.get("sin_reglas_globales"):
            resultados += [dict(r, criterio="global · " + r["criterio"])
                           for r in evaluar_deterministas(texto, globales)]
        usage_juez = []
        if usar_juez:
            juez = crit.get("juez") or []
            if isinstance(juez, str):
                juez = [juez]
            for c in juez:
                try:
                    r, uj = await juzgar(client, esc, texto, c)
                except Exception as e:
                    r, uj = {"criterio": f"juez: {c}", "ok": False, "detalle": f"error juez: {e}"}, {}
                resultados.append(r)
                usage_juez.append(uj)
        return {
            "id": esc["id"], "rep": rep, "grupo": esc.get("grupo", "regresion"),
            "respuesta": texto, "usage": usage, "usage_juez": usage_juez,
            "criterios": resultados, "ok": all(r["ok"] for r in resultados),
        }


def costo_usd(modelo, u) -> float:
    pin, pout = PRECIOS.get(modelo, PRECIOS["claude-sonnet-5"])
    return (
        u.get("input_tokens", 0) * pin
        + u.get("cache_creation_input_tokens", 0) * pin * 1.25
        + u.get("cache_read_input_tokens", 0) * pin * 0.10
        + u.get("output_tokens", 0) * pout
    ) / 1_000_000


async def contar_tokens_prompt(client, modelo, system_prompt) -> int | None:
    """Tokens del system prompt: count_tokens(system+msg) − count_tokens(msg)."""
    try:
        msgs = [{"role": "user", "content": "hola"}]
        con = await client.messages.count_tokens(model=modelo, system=system_prompt, messages=msgs)
        sin = await client.messages.count_tokens(model=modelo, messages=msgs)
        return con.input_tokens - sin.input_tokens
    except Exception as e:
        print(f"(count_tokens no disponible: {e})")
        return None


async def main():
    ap = argparse.ArgumentParser(description="Evals de conversación del agente de ventas")
    ap.add_argument("--prompt", default=str(RAIZ / "config/prompts.yaml"))
    ap.add_argument("--business", default=str(RAIZ / "config/business.yaml"))
    ap.add_argument("--escenarios", default=str(RAIZ / "tests/evals/escenarios.yaml"))
    ap.add_argument("--reps", type=int, default=1)
    ap.add_argument("--concurrencia", type=int, default=5)
    ap.add_argument("--solo", default="")
    ap.add_argument("--sin-juez", action="store_true")
    ap.add_argument("--fallidos", default="")
    ap.add_argument("--max-usd", type=float, default=1.0)
    ap.add_argument("--salida", default="")
    ap.add_argument("--env", default=None)
    args = ap.parse_args()

    cargar_env(args.env)
    cargar_business(args.business)
    from anthropic import AsyncAnthropic
    from agent import brain  # solo helpers puros (no toca la DB)

    modelo = os.getenv("CLAUDE_MODEL", brain.MODELO_PRINCIPAL)
    with open(args.prompt, encoding="utf-8") as f:
        system_prompt = (yaml.safe_load(f) or {}).get("system_prompt", "")
    if not system_prompt:
        sys.exit(f"ERROR: {args.prompt} no tiene system_prompt")
    with open(args.escenarios, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    escenarios = data["escenarios"]
    globales = data.get("reglas_globales") or {}
    if args.solo:
        ids = {s.strip() for s in args.solo.split(",")}
        escenarios = [e for e in escenarios if e["id"] in ids]
    if args.fallidos:
        with open(args.fallidos, encoding="utf-8") as f:
            previos = json.load(f).get("resultados", [])
        ids_fallidos = {r["id"] for r in previos if not r.get("ok")}
        escenarios = [e for e in escenarios if e["id"] in ids_fallidos]
        if not escenarios:
            sys.exit(f"Nada que correr: {args.fallidos} no tiene escenarios fallidos.")

    # Tope de gasto: evita repetir la batería completa varias veces sin querer.
    estimado = len(escenarios) * args.reps * COSTO_ESTIMADO_POR_CASO
    if estimado > args.max_usd:
        sys.exit(f"Costo estimado US${estimado:.2f} supera --max-usd {args.max_usd:.2f}. "
                 f"Usa --solo/--fallidos, baja --reps, o sube --max-usd si de verdad hace falta.")

    client = AsyncAnthropic(max_retries=4)
    tokens_sp = await contar_tokens_prompt(client, modelo, system_prompt)
    print(f"Prompt: {args.prompt}  |  modelo: {modelo}  |  juez: {'no' if args.sin_juez else MODELO_JUEZ}")
    print(f"System prompt: {len(system_prompt):,} caracteres  |  {tokens_sp if tokens_sp is not None else '?'} tokens")
    print(f"Escenarios: {len(escenarios)} × {args.reps} reps\n")

    sem = asyncio.Semaphore(max(1, args.concurrencia))
    trabajos = [(e, r) for r in range(args.reps) for e in escenarios]
    resultados = []
    # Primera llamada sola para "calentar" la caché del system prompt; el resto en paralelo.
    if trabajos:
        e0, r0 = trabajos[0]
        resultados.append(await correr_uno(client, brain, modelo, system_prompt, e0, r0, globales,
                                           not args.sin_juez, sem))
    resultados += await asyncio.gather(*[
        correr_uno(client, brain, modelo, system_prompt, e, r, globales, not args.sin_juez, sem)
        for e, r in trabajos[1:]
    ])

    # ── Reporte ──
    por_id: dict[str, list] = {}
    for r in resultados:
        por_id.setdefault(r["id"], []).append(r)
    total_ok = sum(1 for r in resultados if r["ok"])
    costo = sum(costo_usd(modelo, r["usage"]) for r in resultados)
    costo_juez = sum(costo_usd(MODELO_JUEZ, u) for r in resultados for u in r["usage_juez"])
    tot = {k: sum(r["usage"].get(k, 0) for r in resultados)
           for k in ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")}

    print(f"{'ESCENARIO':<34} {'GRUPO':<9} PASA   FALLOS")
    for e in escenarios:
        rs = por_id.get(e["id"], [])
        n_ok = sum(1 for r in rs if r["ok"])
        fallos = []
        for r in rs:
            if r.get("error"):
                fallos.append(r["error"][:80])
            fallos += [c["criterio"] for c in r["criterios"] if not c["ok"]]
        fallos_txt = "; ".join(sorted(set(fallos)))[:160]
        marca = "OK " if n_ok == len(rs) else "XX "
        print(f"{marca}{e['id']:<31} {e.get('grupo', 'regresion'):<9} {n_ok}/{len(rs)}    {fallos_txt}")

    print(f"\nTOTAL: {total_ok}/{len(resultados)} llamadas pasan "
          f"({100 * total_ok / max(1, len(resultados)):.0f}%)")
    for g in sorted({e.get("grupo", "regresion") for e in escenarios}):
        rs = [r for r in resultados if r.get("grupo", "regresion") == g]
        if rs:
            print(f"  grupo {g}: {sum(1 for r in rs if r['ok'])}/{len(rs)}")
    n = max(1, len(resultados))
    print(f"Tokens agente — entrada sin caché: {tot['input_tokens']:,} | escritura caché: "
          f"{tot['cache_creation_input_tokens']:,} | lectura caché: {tot['cache_read_input_tokens']:,} | "
          f"salida: {tot['output_tokens']:,} (prom. {tot['output_tokens'] / n:.0f}/respuesta)")
    print(f"Costo estimado: agente ${costo:.3f} + juez ${costo_juez:.3f} = ${costo + costo_juez:.3f} USD")

    salida = args.salida or str(
        RAIZ / "tests/evals/resultados" / f"{Path(args.prompt).stem}_{datetime.now():%Y%m%d_%H%M%S}.json")
    Path(salida).parent.mkdir(parents=True, exist_ok=True)
    with open(salida, "w", encoding="utf-8") as f:
        json.dump({
            "prompt": args.prompt, "modelo": modelo, "fecha": datetime.now().isoformat(),
            "tokens_system_prompt": tokens_sp, "caracteres_system_prompt": len(system_prompt),
            "reps": args.reps, "total_ok": total_ok, "total": len(resultados),
            "tokens": tot, "costo_usd": round(costo + costo_juez, 4),
            "resultados": resultados,
        }, f, ensure_ascii=False, indent=1)
    print(f"Resultados guardados en {salida}")
    return 0 if total_ok == len(resultados) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
