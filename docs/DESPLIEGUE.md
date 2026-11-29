# Despliegue en servidor

Escenario recomendado: un VPS Linux con Docker donde ya corren (o se instalan) **Evolution API** y, si se quiere
HTTPS para el panel `/asesor`, **Traefik**. Todo en la misma red de Docker.

> Antes de cualquier comando en el servidor: mostrarlo y explicar qué hace. Nunca `docker compose down`,
> `docker system prune` ni `rm -rf` sin aprobación expresa. **Nunca borrar `data/`** (memoria de los chats).

---

## 1. Requisitos

- VPS con Docker y Docker Compose v2 (1 vCPU / 1 GB RAM alcanzan para el agente; Evolution pide más).
- Evolution API v2 funcionando, con una **instancia conectada** al número de WhatsApp del negocio. En el Manager
  web de Evolution: *Create instance* → nombre (será `EVOLUTION_INSTANCE`) → integración *Baileys* → abrir la
  instancia → *Get QR Code* → escanearlo desde WhatsApp del número del negocio (Dispositivos vinculados).
  Usar un número exclusivo del negocio, no uno personal. Guía oficial: https://doc.evolution-api.com
- Una red de Docker compartida, ej. `proxy`, en la que estén Evolution y Traefik:

  ```bash
  docker network ls                     # ver si ya existe
  docker network create proxy           # solo si no existe
  ```

  Si Evolution ya está en otra red, usar esa en `RED_DOCKER` (verla con `docker inspect <contenedor-evolution>`).
- (Opcional) Traefik con un certresolver y un registro DNS `DOMINIO_AGENTE` → IP del servidor.

## 2. Subir el proyecto

Desde la máquina local (sin `.env`, `data/`, `.venv` ni bases `.db`):

```bash
rsync -av --exclude .env --exclude data --exclude .venv --exclude '*.db' --exclude __pycache__ ./ usuario@SERVIDOR:/docker/agente-ventas/
```

O con git: `git clone` del repositorio privado del negocio en `/docker/agente-ventas/`. Ojo: `.gitignore`
excluye las fotos reales de `knowledge/`, así que con `git clone` hay que copiarlas aparte (paso 8).

## 3. Crear el `.env` de producción en el servidor

```bash
cd /docker/agente-ventas
cp .env.example .env
nano .env        # llenar las variables (ver docs/CONFIGURACION.md)
chmod 600 .env
mkdir -p data
```

Valores clave:
- `EVOLUTION_API_URL=http://<nombre-del-contenedor-de-evolution>:8080` (ver `docker ps`).
- `EVOLUTION_INSTANCE` = nombre exacto de la instancia en Evolution.
- `DATABASE_URL=sqlite+aiosqlite:///./data/agente.db`
- `RED_DOCKER` = la red compartida; `DOMINIO_AGENTE` si se usa Traefik.

**Sin Traefik:** en `docker-compose.yml` comentar `expose` y `labels` y descomentar el bloque `ports`, que
publica solo en `127.0.0.1` (accesible desde el propio servidor). **No publicar el puerto 8000 a internet sin
protección:** la defensa `WEBHOOK_SOLO_RED_INTERNA` solo detecta tráfico que pasó por un proxy, así que una
petición directa a `IP:8000` se aceptaría y cualquiera podría hacer que el número del negocio escriba mensajes.
Si hace falta exponerlo, definir `WEBHOOK_TOKEN` (y usar la URL del webhook con `?token=…`) y cerrar el puerto
con firewall. Sin HTTPS, el panel `/asesor` viaja en texto plano: usarlo solo detrás de Traefik o de otro proxy
con TLS.

## 4. Levantar

```bash
docker compose up -d --build
docker compose ps                         # debe decir "Up"
docker compose logs --tail 50             # arranque sin errores
docker exec agente-ventas-agente-ventas-1 python -c "import urllib.request; print(urllib.request.urlopen('http://localhost:8000/').read())"
```

(El nombre del contenedor depende de la carpeta; verlo con `docker compose ps`.)

## 5. Conectar el webhook de Evolution

En Evolution (Manager web o API), en la instancia del negocio:

- **URL:** `http://agente-ventas:8000/webhook` (nombre del servicio en la red interna de Docker). Si se definió
  `WEBHOOK_TOKEN`: `http://agente-ventas:8000/webhook?token=<WEBHOOK_TOKEN>`
- **Eventos:** `MESSAGES_UPSERT` y `SEND_MESSAGE`. Los mensajes que un vendedor escribe desde el teléfono llegan
  como `MESSAGES_UPSERT` con `fromMe=true` (de ahí salen la pausa con emoji, el registro `[VENDEDOR …]` y la
  detección de ventas de vendedores); `SEND_MESSAGE` trae el eco de lo que envía el propio agente
- **Webhook by events:** desactivado · **Base64:** no es necesario (el agente descarga la media por la API)

Por API (desde el servidor, reemplazando a mano `URL_EVOLUTION` por la URL pública o el puerto publicado de
Evolution —no el nombre interno de Docker, que no resuelve desde el host—, y la instancia y la API key):

```bash
curl -X POST "https://URL_EVOLUTION/webhook/set/NOMBRE_INSTANCIA" \
  -H "apikey: API_KEY_EVOLUTION" -H "Content-Type: application/json" \
  -d '{"webhook":{"enabled":true,"url":"http://agente-ventas:8000/webhook","byEvents":false,"base64":false,"events":["MESSAGES_UPSERT","SEND_MESSAGE"]}}'
```

> El agente **rechaza los webhooks que llegan desde internet** (`WEBHOOK_SOLO_RED_INTERNA=true`), para que
> nadie pueda hacerle escribir a cualquier número. Por eso el webhook debe ir por la red interna. Si Evolution
> está en otro servidor, poner `WEBHOOK_SOLO_RED_INTERNA=false` y proteger el endpoint de otra forma
> (firewall/IP permitida).

## 6. Grupos de aviso

1. Crear en WhatsApp los grupos (ej. "Ventas agente" y "Pagos agente") y agregar el número del negocio.
2. Obtener sus IDs desde el contenedor del agente (ya tiene las variables y está en la red de Evolution):

   ```bash
   docker compose exec agente-ventas python -c "import os,httpx;print(httpx.get(os.environ['EVOLUTION_API_URL']+'/group/fetchAllGroups/'+os.environ['EVOLUTION_INSTANCE']+'?getParticipants=false',headers={'apikey':os.environ['EVOLUTION_API_KEY']}).text)"
   ```

3. Poner los `id` (terminan en `@g.us`) en `GRUPO_VENTAS_ID` y `GRUPO_PAGOS_ID` y aplicar con
   `docker compose up -d`.

## 7. (Opcional) Resolver contactos `@lid`

WhatsApp a veces entrega un ID `@lid` en vez del número. Con `EVOLUTION_DB_URL` (usuario **de solo lectura** en
la base Postgres de Evolution) el agente averigua el número real. Crear el usuario:

```sql
-- Ajustar "evolution" al nombre real de la base de Evolution (ver su DATABASE_CONNECTION_URI)
CREATE USER agente_ro WITH PASSWORD '<clave-larga>';
GRANT CONNECT ON DATABASE evolution TO agente_ro;
GRANT USAGE ON SCHEMA public TO agente_ro;
-- Solo las tablas que consulta agent/lid_resolver.py
GRANT SELECT ON "IsOnWhatsapp", "Message", "Instance" TO agente_ro;
```

## 8. Fotos de productos

Copiar las fotos a `/docker/agente-ventas/knowledge/` y registrar cada clave en `config/business.yaml → imagenes`
(sin rebuild: `knowledge/` y `config/` son volúmenes).

---

## Actualizar

| Tipo de cambio | Pasos |
|---|---|
| `prompts.yaml` / `business.yaml` | Backup (`cp config/prompts.yaml config/prompts.yaml.bak.$(date +%Y%m%d)_motivo`) → leer el diff contra lo que hay en el servidor → subir → validar YAML → se aplica en ≤ 10 min |
| `.env` | Backup → editar → `docker compose up -d` |
| Código | `docker tag <imagen>:latest <imagen>:pre_vXX` → backup de archivos → subir → `docker compose up -d --build` → verificar logs |

Validar el YAML dentro del contenedor:

```bash
docker compose exec agente-ventas python -c "import yaml; [yaml.safe_load(open(f'/app/config/{f}', encoding='utf-8')) for f in ('prompts.yaml','business.yaml')]; print('YAML OK')"
```

**Rollback de código:** `docker tag <imagen>:pre_vXX <imagen>:latest && docker compose up -d` y restaurar los
`.bak`. (Ver el nombre de la imagen con `docker images`.)

Registrar cada cambio en `docs/HISTORIAL_DEPLOYS.md` (plantilla en [OPERACION.md](OPERACION.md#historial-de-cambios)).

## Logs y salud

`docker-compose.yml` rota los logs (10 MB × 5 archivos) y define un healthcheck contra `GET /`. Ver el estado con
`docker compose ps` (columna *health*).

## Respaldos recomendados

- `data/` (memoria de chats): copia diaria, ej. `sqlite3 data/agente.db ".backup data/backup_$(date +%F).db"`
  o simplemente copiar el archivo con el contenedor detenido.
- `config/` y `.env`: copia antes de cada cambio.
- Supabase: backups del plan o `pg_dump` periódico.
