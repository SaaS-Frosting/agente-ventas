# Agente de ventas WhatsApp — Instrucciones para agentes de IA

Este proyecto es una **herramienta genérica**: un agente de ventas por WhatsApp (FastAPI + Claude + Evolution
API) que se adapta a cualquier negocio editando configuración, sin tocar código. Viene configurado con un negocio
de ejemplo ficticio, **"Huerto Nativo"** (agente "Sofía"), que debe reemplazarse.

## Primero, identifica la situación

1. **Implementación nueva** (los archivos de `config/` todavía dicen "Huerto Nativo"): sigue
   [docs/IMPLEMENTACION.md](docs/IMPLEMENTACION.md) fase por fase, empezando por la entrevista con
   [docs/CUESTIONARIO_NEGOCIO.md](docs/CUESTIONARIO_NEGOCIO.md). Comando disponible: `/implementar`.
2. **Agente ya implementado** (hay `docs/respuestas_negocio.md` y `docs/HISTORIAL_DEPLOYS.md`): lee las últimas
   entradas del historial antes de cambiar nada y sigue [docs/OPERACION.md](docs/OPERACION.md).

Comprueba la situación con:

```bash
grep -rniE 'huerto nativo|sofía|<<PERSONALIZAR|example' config/
```

## Mapa rápido

- `config/business.yaml` — datos estructurados que usa el código (moneda, zona horaria, feriados, fotos…).
- `config/prompts.yaml` — guion de ventas. **Única fuente de verdad de precios y catálogo.**
- `.env` — claves y conexiones (plantilla documentada: `.env.example`).
- `agent/` — código. Solo se toca para cambiar comportamiento, no para adaptar a un negocio.
- `docs/` — toda la documentación. `docs/ARQUITECTURA.md` explica el flujo y los tags.

## Reglas

1. **Habla en el idioma del usuario** (por defecto español) y comenta el código en español.
2. **Nunca inventes datos del negocio** (precios, tarifas, cuentas de pago, políticas). Si faltan, pregúntalos.
3. **No cambies la sintaxis de los tags** (`[VENTA: … | total]`, `[CLIENTE:{…}]`, `[COMPROBANTE]`,
   `[TRANSFERIR]`, `[IMAGEN:clave]`) ni los prefijos `[VENDEDOR …]` / `[CAMPAÑA …]`: el código los parsea.
4. **El agente nunca debe escribir el emoji de pausa** (`business.yaml → agente.emoji_pausa`, por defecto 👀):
   es el comando con que los vendedores lo pausan.
5. **Coherencia entre archivos:** nombre del agente y del negocio, símbolo de moneda y claves de imagen deben
   coincidir entre `business.yaml` y `prompts.yaml`.
6. **Pruebas antes de desplegar:** `python -m pytest -q` si cambió código; `python tests/evals/correr_evals.py`
   si cambió el guion (cuesta centavos de API: avisa antes de correr la batería completa).
7. **Secretos:** nunca escribas claves en archivos versionados ni las muestres en el chat. `.env`, `data/` y
   `*.db` no se suben a git. En local se usa un `.env` mínimo (solo `ANTHROPIC_API_KEY`), nunca el de producción.
8. **Servidor:** muestra y explica cada comando que cambie algo antes de correrlo, con backup previo
   (`archivo.bak.AAAAMMDD_motivo`; imagen `…:pre_vXX` si hay rebuild). Prohibido sin aprobación expresa:
   `docker compose down`, `docker system prune`, `rm -rf`, `reboot`, `DELETE`/`DROP`/`TRUNCATE`. **Nunca borrar
   `data/`** (memoria de los chats).
9. **Edita partiendo de lo que está en producción**, no de una copia local a ciegas, y lee el diff completo antes
   de subir: solo debe cambiar lo pedido.
10. **Todo cambio en producción se registra** en `docs/HISTORIAL_DEPLOYS.md` (plantilla en `docs/OPERACION.md`).
