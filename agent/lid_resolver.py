# agent/lid_resolver.py — Resolver @lid → número real consultando la base de Evolution

"""
¿Por qué existe esto?

Evolution API, ANTES de mandarnos el webhook, reemplaza el @lid por el número
real cuando lo conoce (código de Evolution: `remoteJid = remoteJidAlt`). O sea:
nunca recibimos los dos juntos en un mismo evento, y por eso el mapeo
@lid→número (tabla lid_mapping) nunca se aprendía desde el webhook.

Cuando un mensaje llega SOLO con @lid (Evolution no conocía el número en ese
momento), el número real casi siempre ya está guardado en la base de Evolution:
  1. Tabla "IsOnWhatsapp" → columna jidOptions ("<lid>@lid,<num>@s.whatsapp.net...")
  2. Tabla "Message" → key.remoteJidAlt de algún mensaje anterior de ese @lid

Medido en producción: resuelve la gran mayoría (~95%) de los chats @lid.

Conexión SOLO LECTURA (usuario Postgres con SELECT sobre esas 2 tablas), vía la
variable EVOLUTION_DB_URL. Si no está configurada o falla, retorna None y el
bot sigue funcionando como antes (el @lid se trata como contacto propio).
"""

import os
import asyncio
import logging

logger = logging.getLogger("agente_ventas")

EVOLUTION_DB_URL = os.getenv("EVOLUTION_DB_URL", "")
# Nombre de la instancia en Evolution (para filtrar la tabla Message)
EVOLUTION_INSTANCE = os.getenv("EVOLUTION_INSTANCE", "")
TIMEOUT_SEGUNDOS = 2.0  # nunca frenar la respuesta al cliente por esta consulta

_pool = None
_pool_lock = asyncio.Lock()

# 1) IsOnWhatsapp: se compara el @lid contra cada elemento de jidOptions
#    (string_to_array evita falsos positivos tipo "9123@lid" vs "123@lid").
_SQL_ISONWHATSAPP = """
SELECT "remoteJid"
FROM "IsOnWhatsapp"
WHERE $1 = ANY(string_to_array("jidOptions", ','))
  AND "remoteJid" LIKE '%@s.whatsapp.net'
ORDER BY "updatedAt" DESC
LIMIT 1
"""

# 2) Message: algún mensaje previo de ese @lid que sí traía el número real
_SQL_MESSAGE = """
SELECT m.key->>'remoteJidAlt'
FROM "Message" m
JOIN "Instance" i ON i.id = m."instanceId"
WHERE i.name = $2
  AND m.key->>'remoteJid' = $1
  AND m.key->>'remoteJidAlt' LIKE '%@s.whatsapp.net'
ORDER BY m."messageTimestamp" DESC
LIMIT 1
"""


async def _obtener_pool():
    """Crea el pool de conexiones la primera vez que se necesita (perezoso)."""
    global _pool
    if _pool is not None:
        return _pool
    async with _pool_lock:
        if _pool is None:
            import asyncpg  # import local: si falta la librería, el bot igual arranca
            _pool = await asyncpg.create_pool(
                EVOLUTION_DB_URL, min_size=0, max_size=2, timeout=TIMEOUT_SEGUNDOS,
                command_timeout=TIMEOUT_SEGUNDOS,
            )
    return _pool


def _limpiar_numero(jid: str | None) -> str | None:
    """Evolution a veces guarda '51...@s.whatsapp.net@s.whatsapp.net' — normalizar."""
    if not jid:
        return None
    numero = jid.split("@")[0]
    return f"{numero}@s.whatsapp.net" if numero.isdigit() else None


async def resolver_lid_en_evolution(lid: str) -> str | None:
    """
    Busca el número real (formato '519...@s.whatsapp.net') de un @lid en la base
    de Evolution. Retorna None si no lo encuentra, si no está configurado o si
    algo falla — nunca lanza excepción.
    """
    if not EVOLUTION_DB_URL or not lid.endswith("@lid"):
        return None
    try:
        pool = await _obtener_pool()
        async with pool.acquire() as con:
            numero = _limpiar_numero(await con.fetchval(_SQL_ISONWHATSAPP, lid))
            if not numero and EVOLUTION_INSTANCE:
                numero = _limpiar_numero(await con.fetchval(_SQL_MESSAGE, lid, EVOLUTION_INSTANCE))
        if numero:
            logger.info(f"@lid resuelto vía Evolution: {lid} → {numero}")
        else:
            logger.info(f"@lid sin número conocido en Evolution: {lid}")
        return numero
    except Exception as e:
        logger.warning(f"No se pudo consultar Evolution para resolver {lid}: {e}")
        return None


# 3) Origen del chat: el mensaje entrante más reciente (últimos 30 días) que trae
#    entryPointConversionSource en contextInfo. Para anuncios Click-to-WhatsApp
#    vale "ctwa_ad" (o "FB_Ads") y externalAdReply trae el ID y título del anuncio;
#    otros valores: "global_search_new_chat", "click_to_chat_link", etc.
_SQL_ORIGEN = """
SELECT m."contextInfo"->>'entryPointConversionSource',
       m."contextInfo"->'externalAdReply'->>'sourceId',
       m."contextInfo"->'externalAdReply'->>'title'
FROM "Message" m
JOIN "Instance" i ON i.id = m."instanceId"
WHERE i.name = $2
  AND (m.key->>'remoteJid' = $1 OR m.key->>'remoteJidAlt' = $1)
  AND m."messageTimestamp" > (extract(epoch from now()) - 30 * 86400)::int
  AND m."contextInfo" ? 'entryPointConversionSource'
ORDER BY m."messageTimestamp" DESC
LIMIT 1
"""


async def obtener_origen_chat(numero: str) -> dict:
    """
    Retorna {"origen", "origen_ad_id", "origen_ad_titulo"} del chat, leyendo el
    contextInfo que guarda Evolution. Si no hay dato (cliente que escribió
    directo / recurrente) o la consulta falla, retorna {} — nunca lanza.
    `numero` va sin @ (ej. "51999888777").
    """
    if not EVOLUTION_DB_URL or not EVOLUTION_INSTANCE or not numero.isdigit():
        return {}
    try:
        pool = await _obtener_pool()
        async with pool.acquire() as con:
            fila = await con.fetchrow(_SQL_ORIGEN, f"{numero}@s.whatsapp.net", EVOLUTION_INSTANCE)
        if not fila or not fila[0]:
            return {}
        return {
            "origen": fila[0],
            "origen_ad_id": fila[1],
            "origen_ad_titulo": fila[2],
        }
    except Exception as e:
        logger.warning(f"No se pudo leer el origen del chat {numero} en Evolution: {e}")
        return {}


async def cerrar_pool():
    """Cierra el pool al apagar el servidor."""
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None
