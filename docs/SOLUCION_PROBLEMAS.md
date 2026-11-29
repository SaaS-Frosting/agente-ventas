# Solución de problemas

Primero, siempre: `docker compose logs --since 30m` (o `--tail 200`) y buscar `ERROR` / `Traceback`.

| Síntoma | Causa probable | Qué hacer |
|---|---|---|
| El agente no responde nada | Webhook mal configurado o rechazado | Logs: si dice que rechazó un webhook "desde internet", la URL de Evolution apunta al dominio público; usar `http://agente-ventas:8000/webhook` por la red interna. Verificar que el contenedor del agente y Evolution comparten red (`docker network inspect <red>`) |
| No responde en un chat concreto | Chat pausado (vendedor escribió en el chat o mandó el emoji de pausa, o hubo `[TRANSFERIR]`) | Enviar el emoji de pausa en ese chat para reactivar, o esperar 24 h |
| No responde en ningún chat, logs normales | Pausa global (`!pausa`) | `!activa` desde un número de `ADMIN_NUMBERS` |
| El agente se pausa solo después de cada respuesta | El eco de sus propios mensajes se toma como vendedor | Revisar que el prompt no use el emoji de pausa; buscar en los logs "Chat pausado" justo después de una respuesta del agente |
| Responde dos veces o duplicado | Evolution reintenta el webhook | El agente deduplica por ID; si persiste, revisar que no haya dos webhooks configurados (instancia y global) |
| "Error de API" / responde con `error_message` | Clave de Anthropic inválida, sin saldo o sobrecarga | Revisar `ANTHROPIC_API_KEY` y el saldo en la consola de Anthropic. Ante sobrecarga usa Haiku como respaldo automáticamente |
| Los audios no se transcriben | Falta `TRANSCRIPCION_API_KEY` o el audio supera `AUDIO_MAX_SEGUNDOS` | Configurar la clave de Groq (u otro Whisper compatible) |
| Las ventas no aparecen en Supabase | `SUPABASE_*` vacías, tablas sin crear, o llave anon con RLS | Correr `sql/esquema_supabase.sql`; usar la service role key; ver el log "venta no registrada" |
| No llegan avisos al grupo | `GRUPO_VENTAS_ID` vacío o el número del negocio no está en el grupo | Obtener el ID con `fetchAllGroups` (ver DESPLIEGUE.md) |
| No reconoce ventas de vendedores | La línea "Total" no usa `moneda.simbolo` o usa separador de miles | Escribir `Total - S/ 1200` (con el símbolo configurado, sin `1.200`) |
| La foto no se envía | Clave de `[IMAGEN:]` no registrada o archivo inexistente | Log "clave desconocida" / "no encontrada en disco": revisar `business.yaml → imagenes` y `knowledge/` |
| Fecha u hora equivocada en las respuestas | `calendario.zona_horaria` incorrecta | Corregir y **reiniciar** el contenedor (la zona se lee al arrancar) |
| Promete entrega en feriado | Feriado no cargado | Agregarlo a `calendario.feriados` |
| Un cambio de prompt "no se aplica" | Caché de 10 minutos, o YAML inválido | Esperar 10 min o `docker compose restart`. Si en los logs aparece "prompts.yaml inválido", corregir la sintaxis (el agente sigue con la versión anterior) |
| Avisos con "$" o "nuestra tienda" en vez de los datos reales | `business.yaml` con error de sintaxis → valores por defecto | Validar el YAML (ver CONFIGURACION.md) |
| `!pausa` no hace nada | El número no está en `ADMIN_NUMBERS`, o escribe desde un ID `@lid` no resuelto | Revisar `ADMIN_NUMBERS` (formato con código de país, sin +) y `EVOLUTION_DB_URL` |
| Webhooks rechazados con 401/403 | `WEBHOOK_TOKEN` definido pero la URL de Evolution no lleva `?token=` | Corregir la URL del webhook en Evolution |
| El contenedor no levanta tras un rebuild | Dependencia rota | Rollback a la imagen `pre_vXX` (DESPLIEGUE.md) y probar en local |
| Clientes aparecen como `@lid` sin número | Falta `EVOLUTION_DB_URL` | Configurar el usuario de solo lectura (DESPLIEGUE.md §7) |
| El agente inventa un precio o producto | Falta en `prompts.yaml` o un ejemplo lo induce | Agregar el dato o la prohibición explícita; agregar un escenario de eval que lo cubra |

Para investigar un incidente: guardar los logs **antes** de cualquier rebuild
(`docker compose logs --since 24h > incidente.log`, sin subirlo a git porque contiene datos de clientes).
