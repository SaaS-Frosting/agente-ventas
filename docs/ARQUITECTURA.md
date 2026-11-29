# Arquitectura

## Piezas

| Pieza | Rol |
|---|---|
| **Evolution API** | Conecta un número de WhatsApp (vía WhatsApp Web) y envía cada mensaje al agente por webhook. También envía las respuestas |
| **Agente (este proyecto)** | FastAPI en Python 3.11. Recibe el webhook, decide si responde, llama a Claude y ejecuta las acciones |
| **Claude (Anthropic API)** | Modelo principal (`CLAUDE_MODEL`, default `claude-sonnet-5`) para conversar; `claude-haiku-4-5` como respaldo y para tareas baratas: leer comprobantes, describir stickers, extraer datos del cliente |
| **SQLite (`data/`)** | Memoria de las conversaciones, pausas, deduplicación. Se puede cambiar a PostgreSQL con `DATABASE_URL` |
| **Supabase (opcional)** | Tablas `clientes` (perfil, cliente frecuente) y `ventas` (registro de cada venta) |
| **Groq u otro Whisper (opcional)** | Transcripción de notas de voz |
| **Traefik (opcional)** | HTTPS para la página `/asesor` |

## Recorrido de un mensaje

```
Cliente escribe por WhatsApp
  → Evolution API → POST /webhook   (por la red interna de Docker; desde internet se rechaza)
  → agent/providers/evolution.py    normaliza: texto, imagen, audio (→ transcripción), sticker (→ descripción)
                                    y traduce IDs "@lid" al número real (agent/lid_resolver.py)
  → agent/main.py                   descarta duplicados, números bloqueados, chats pausados, ecos del propio bot;
                                    espera DEBOUNCE_SEGUNDOS (3 s) para juntar mensajes seguidos
  → agent/memory.py                 trae el historial del chat (SQLite)
  → agent/brain.py                  arma el prompt: config/prompts.yaml (cacheado 1 h en Anthropic)
                                    + perfil del cliente (Supabase) + fecha/hora local y día de entrega
                                    y llama a Claude
  → agent/main.py                   lee los TAGS de la respuesta, los quita y ejecuta acciones
  → Evolution API                   envía el texto y, si se pidió, la foto
```

Los mensajes **salientes** también llegan al webhook (los que escribe un vendedor desde el teléfono llegan como
`MESSAGES_UPSERT` con `fromMe=true`; los que envía el propio agente por la API, como `SEND_MESSAGE`, y se
reconocen como eco). Por eso se suscriben ambos eventos: así funcionan la pausa con emoji, el registro `[VENDEDOR …]` en el historial, la
detección de difusiones y la detección de ventas cerradas por vendedores.

## Tags (el cliente nunca los ve)

| Tag | Formato exacto | Qué hace el código |
|---|---|---|
| Venta | `[VENTA: descripción breve \| S/290]` (símbolo opcional, sin separador de miles) | Registra en Supabase `ventas` (`cerrada_por=bot`), avisa al grupo de ventas. Si la descripción contiene `POR COTIZAR`, el aviso indica que falta cotizar el envío |
| Cliente | `[CLIENTE:{"nombre": "...", "dni": "...", "direccion": "...", "distrito": "...", "celular_contacto": "...", "email": "...", "cumpleanos": "..."}]` | Upsert en Supabase `clientes` (`dni`→`documento`, `distrito`→`zona`) |
| Comprobante | `[COMPROBANTE]` | Reenvía la imagen del pago al grupo de pagos. Si el modelo olvida el tag, Haiku revisa la imagen como respaldo |
| Transferir | `[TRANSFERIR]` | Pausa el chat 24 h y avisa al grupo de ventas |
| Imagen | `[IMAGEN:clave]` (`[a-z0-9_]+`) | Envía la foto `business.yaml → imagenes[clave]` después del texto |

Las claves JSON de `[CLIENTE:]` se llaman así por compatibilidad; el texto que ve el cliente usa el documento
configurado en `business.yaml → cliente.documento_identidad`.

Prefijos que el código escribe en el historial para que el modelo entienda el contexto:
`[VENDEDOR dd/mm/aaaa HH:MM]` (lo escribió un humano), `[CAMPAÑA dd/mm/aaaa]` (difusión masiva),
`[Aviso interno…]`, `🎤 [Audio del cliente]: "…"`, `🎵 [El cliente envió un audio]`, `🏷️ [El cliente envió un sticker: …]`.

## Procesos en segundo plano

- **Seguimiento de abandono** (`SEGUIMIENTO_*`): cada 15 min busca chats donde el cliente dejó de responder
  entre 60 y 120 min sin comprar y le escribe UNA vez (el modelo decide si corresponde; si no, responde
  `NO_APLICA`). Respeta un horario de silencio nocturno y no escribe si un vendedor atendió hace poco.
- **Ventas de vendedores** (`VENTAS_VENDEDOR_*`): detecta cotizaciones con línea "Total … <símbolo> N" seguidas de
  comprobante o "PAGADO", espera unos minutos a que el cliente mande sus datos y registra la venta.

## Archivos

| Archivo | Contenido |
|---|---|
| `agent/main.py` | Webhook, cola y debounce, pausas, tags, ventas, comprobantes, seguimiento, comandos `!pausa`/`!activa` |
| `agent/brain.py` | Llamada a Claude, caché del prompt, contexto del cliente, bloque de fecha y día de entrega, tareas Haiku |
| `agent/negocio.py` | Lectura de `config/business.yaml` (caché 10 min, valores por defecto) |
| `agent/memory.py` | Base SQLite: historial, pausas, estado |
| `agent/ventas.py` | Funciones puras para detectar ventas cerradas por vendedores |
| `agent/lid_resolver.py` | Traduce `@lid` al número real (lectura de la base de Evolution, opcional) |
| `agent/transcripcion.py` | Transcripción de audios (API compatible con Whisper) |
| `agent/tools.py` | Fotos enviables y utilidades de negocio |
| `agent/asesor.py` + `asesor.html` | Panel `/asesor` |
| `agent/providers/` | Adaptador de WhatsApp. Hoy solo Evolution; para otro proveedor, implementar `base.py` |
| `config/` | `business.yaml` (datos) y `prompts.yaml` (guion de ventas) |
| `sql/esquema_supabase.sql` | Tablas de Supabase |
| `tests/` | Pruebas pytest (sin API real) y `tests/evals/` (conversaciones contra la API real) |

## Endpoints

| Ruta | Uso |
|---|---|
| `GET /` | Salud: `{"status": "ok", ...}` |
| `POST /webhook` | Eventos de Evolution |
| `GET /asesor`, `POST /asesor/login`, `POST /asesor/redactar`, `GET /asesor/foto/{clave}` | Panel de asesores (404 si `ASESORES` está vacío) |

## Costos de referencia

El system prompt (~10-20 mil tokens) se cachea 1 hora en Anthropic, así que cada respuesta paga sobre todo el
historial y la salida. Los costos reales dependen del largo del prompt y del volumen de chats; revisar el panel de
uso de Anthropic la primera semana.
