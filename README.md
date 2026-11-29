# Agente de ventas WhatsApp

Agente de inteligencia artificial que **atiende y vende por WhatsApp** en nombre de un negocio: responde
consultas, presenta el catálogo, cotiza, calcula envíos, cierra la venta, recibe comprobantes de pago, pide los
datos de entrega y pasa el chat a un humano cuando hace falta. Trabaja junto al equipo de ventas, que puede tomar
cualquier chat en un segundo.

Probado en producción atendiendo ventas reales de un e-commerce. Esta versión es **genérica**: trae un negocio
de ejemplo ficticio ("Huerto Nativo", tienda de plantas, agente "Sofía") que se reemplaza por el negocio real.

> **¿Eres un agente de IA?** Lee [CLAUDE.md](CLAUDE.md) y sigue [docs/IMPLEMENTACION.md](docs/IMPLEMENTACION.md).
> En Claude Code puedes usar el comando `/implementar`.

---

## Qué hace

- **Vende con un guion configurable**: saludo, recomendación, up-sell, desglose producto + envío = total, cierre.
- **Entiende texto, fotos, notas de voz** (transcripción) **y stickers**.
- **Reconoce comprobantes de pago** (foto del voucher), los reenvía a un grupo de pagos y registra la venta.
- **Recuerda al cliente**: historial por chat y perfil (nombre, documento, dirección) para no volver a pedirlo.
- **Calcula la fecha de entrega** con días de despacho, hora de corte y feriados.
- **Convive con vendedores humanos**: un emoji pausa el agente en un chat; todo lo que escribe un vendedor
  queda como contexto; detecta ventas cerradas por vendedores; distingue campañas masivas.
- **Transfiere a un humano** en reclamos o casos especiales, con aviso a un grupo.
- **Seguimiento automático** a clientes que dejaron de responder (una sola vez, con horario de silencio).
- **Panel `/asesor`**: los vendedores escriben lo que quieren decir y el agente lo redacta con su voz y los
  precios vigentes, alertando si el vendedor citó un precio distinto.
- **Registro de ventas y clientes** en Supabase (opcional).

## Cómo está hecho

Python 3.11 · FastAPI · API de Anthropic (Claude Sonnet + Haiku) · Evolution API (WhatsApp) · SQLite ·
Supabase (opcional) · Docker. Detalle en [docs/ARQUITECTURA.md](docs/ARQUITECTURA.md).

```
Cliente ⇄ WhatsApp ⇄ Evolution API ⇄ /webhook (este agente) ⇄ Claude
                                          ├─ memoria (SQLite)
                                          ├─ ventas y clientes (Supabase)
                                          └─ avisos a grupos de WhatsApp del equipo
```

## Adaptarlo a un negocio = 3 archivos

| Archivo | Qué se pone |
|---|---|
| `config/business.yaml` | Nombre, moneda, zona horaria, días de despacho, feriados, documento, fotos enviables |
| `config/prompts.yaml` | El guion de ventas: identidad, catálogo y precios, envíos, pagos, promociones, políticas |
| `.env` | Claves (Anthropic, Evolution, Supabase), grupos de aviso, números del equipo |

No hace falta tocar código. Los cambios en los dos YAML se aplican solos en 10 minutos, sin reiniciar.

## Inicio rápido (local, sin WhatsApp)

```bash
bash start.sh                       # crea .venv, instala dependencias y pytest, crea .env
source .venv/bin/activate           # Windows (Git Bash): source .venv/Scripts/activate
python -m pytest -q                 # pruebas (no usan la API)
```

Poner `ANTHROPIC_API_KEY` en `.env` y conversar con el agente en la terminal:

```bash
python tests/test_local.py
```

## Requisitos para producción

- Cuenta de Anthropic con saldo (clave de API).
- Servidor con Docker y **Evolution API** con un número de WhatsApp conectado.
- Opcional: Supabase, Traefik + dominio, clave de Groq para audios.

## Documentación

| Documento | Para |
|---|---|
| [docs/IMPLEMENTACION.md](docs/IMPLEMENTACION.md) | Plan paso a paso para implementarlo en una empresa nueva |
| [docs/CUESTIONARIO_NEGOCIO.md](docs/CUESTIONARIO_NEGOCIO.md) | Preguntas para recopilar la información del negocio |
| [docs/CONFIGURACION.md](docs/CONFIGURACION.md) | Referencia de `business.yaml`, `prompts.yaml` y `.env` |
| [docs/DESPLIEGUE.md](docs/DESPLIEGUE.md) | Instalación en servidor, webhook de Evolution, grupos, actualizaciones y rollback |
| [docs/OPERACION.md](docs/OPERACION.md) | Uso diario del equipo de ventas y mantenimiento |
| [docs/ARQUITECTURA.md](docs/ARQUITECTURA.md) | Cómo funciona por dentro, tags, archivos, endpoints |
| [docs/SOLUCION_PROBLEMAS.md](docs/SOLUCION_PROBLEMAS.md) | Síntomas frecuentes y qué hacer |
| [sql/esquema_supabase.sql](sql/esquema_supabase.sql) | Tablas de Supabase |
| [knowledge/README.md](knowledge/README.md) | Fotos de producto y material de referencia |

## Pruebas

- `python -m pytest -q` — pruebas del código. No llaman a la API ni a WhatsApp.
- `python tests/evals/correr_evals.py` — evals de conversación contra la API real (cuestan centavos). Correrlos
  después de cada cambio del guion de ventas.

## Limitaciones conocidas

- Solo hay adaptador para **Evolution API** (WhatsApp Web). Para la API oficial de Meta u otro proveedor hay que
  implementar `agent/providers/base.py`.
- Los montos en tags y cotizaciones se leen sin separador de miles (`1200`, no `1.200`) y con el símbolo antes
  del número.
- Los prompts internos, el guion de ejemplo y la detección de cotizaciones de vendedores ("Total", "PAGADO",
  "delivery", "agencia") están en español. La transcripción usa `TRANSCRIPCION_IDIOMA` (default `es`).
- Contactos que WhatsApp entrega como `@lid` sin número resuelto no se encuentran desde el panel `/asesor` ni
  pueden usar `!pausa` (configurar `EVOLUTION_DB_URL` para resolverlos).
- La memoria de chats no vence: definir una política de retención (ver docs/OPERACION.md).

## Licencia

Licencia MIT (ver [LICENSE](LICENSE)).
