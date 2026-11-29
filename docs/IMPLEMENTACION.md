# Guía de implementación en una empresa nueva

Esta guía es el **plan de trabajo** para dejar el agente funcionando en un negocio nuevo. Está escrita para que
la siga un agente de IA (Claude Code u otro) acompañando al responsable del negocio, pero también la puede seguir
una persona.

> **Regla de oro:** no se pasa a la fase siguiente sin cumplir el "Listo cuando" de la fase actual y sin la
> confirmación del responsable del negocio.

Tiempo estimado: 1 día de trabajo efectivo si el negocio ya tiene su catálogo y precios por escrito.

---

## Fase 0 — Preparar el entorno local

1. Requisitos en la máquina: Python **3.11** o superior, Git, (opcional) Docker.
2. Desde la carpeta del proyecto:

   ```bash
   bash start.sh
   ```

   Crea el entorno virtual `.venv`, instala dependencias (incluidas las de pruebas) y crea `.env` a partir de
   `.env.example`. Funciona en macOS, Linux y Windows con Git Bash.
3. Activar el entorno y correr las pruebas:

   ```bash
   source .venv/bin/activate        # Windows (Git Bash): source .venv/Scripts/activate
   python -m pytest -q
   ```

4. Si la carpeta no es un repositorio git, iniciarlo (`git init`) y hacer un primer commit **antes** de
   personalizar, para poder ver el diff de cada cambio.

**Listo cuando:** todas las pruebas pasan con la configuración de ejemplo ("Huerto Nativo").

---

## Fase 1 — Entrevista al negocio

1. Pedir primero el material existente: catálogo, lista de precios, web, políticas, FAQ, y 3-5 conversaciones
   reales de WhatsApp en las que un vendedor cerró una venta.
2. Recorrer [CUESTIONARIO_NEGOCIO.md](CUESTIONARIO_NEGOCIO.md) por bloques. Lo que el material ya responde no
   se vuelve a preguntar; se confirma.
3. Guardar las respuestas en `docs/respuestas_negocio.md` (plantilla al final del cuestionario).
4. Listar las dudas abiertas y resolverlas antes de seguir. **Nunca inventar precios, tarifas ni políticas**: si
   falta un dato, se pregunta.

**Listo cuando:** `docs/respuestas_negocio.md` tiene los bloques 1 a 6 completos y el responsable confirmó que
los precios y tarifas son correctos.

---

## Fase 2 — Configurar `config/business.yaml`

Reemplazar **todos** los valores del negocio de ejemplo. Referencia campo por campo en
[CONFIGURACION.md](CONFIGURACION.md#configbusinessyaml).

Puntos que suelen olvidarse:
- `calendario.zona_horaria` (nombre IANA, ej. `America/Bogota`) y `calendario.feriados` del año en curso y el siguiente.
- `moneda.simbolo` exactamente como el negocio lo escribe en sus cotizaciones (el detector de ventas de
  vendedores busca "Total … <símbolo> <monto>").
- `negocio.bandera` del país (o `""` para no forzar ninguna).
- `imagenes`: una clave por foto; copiar las fotos a `knowledge/`.

Validar:

```bash
python -c "import yaml; yaml.safe_load(open('config/business.yaml', encoding='utf-8')); print('OK')"
```

**Listo cuando:** no queda ningún valor de "Huerto Nativo" en `business.yaml` y el YAML es válido.

---

## Fase 3 — Escribir el guion de ventas `config/prompts.yaml`

Es el archivo más importante: define cómo vende el agente. Guía en
[CONFIGURACION.md](CONFIGURACION.md#configpromptsyaml).

1. Reemplazar las secciones marcadas `<<PERSONALIZAR: …>>` con la información de `docs/respuestas_negocio.md`.
2. **No borrar las secciones "núcleo"**: explican los tags (`[VENTA:]`, `[CLIENTE:]`, `[COMPROBANTE]`,
   `[TRANSFERIR]`, `[IMAGEN:]`) que el código necesita para registrar ventas, reenviar pagos y derivar chats.
3. Escribir la plantilla de saludo y 2-3 ejemplos de respuesta con el tono de las conversaciones reales.
4. Los ejemplos dentro del prompt se copian casi literal: no poner precios falsos ni emojis prohibidos en ellos.
5. Las claves de `[IMAGEN:clave]` deben existir en `business.yaml → imagenes`.
6. Anotar la versión en la cabecera (`v1 — AAAA-MM-DD — configuración inicial`).

Validar el YAML igual que en la fase 2 y buscar restos del ejemplo:

```bash
grep -niE 'huerto|sofía|PERSONALIZAR|ejemplo|example|900 ?000|lima|perú|🇵🇪|yape|plin|DNI|S/' config/ tests/evals/escenarios.yaml
```

Revisar también a mano `knowledge/catalogo.jpg` (imagen de ejemplo) y el `error_message` del prompt.

**Listo cuando:** el grep anterior solo muestra lo que se decidió conservar a propósito (por ejemplo, si el
negocio también es peruano, "S/" o "DNI" son correctos).

---

## Fase 4 — Probar en la terminal (sin WhatsApp)

1. En `.env` local poner **solo** `ANTHROPIC_API_KEY` (de la cuenta del negocio) y dejar vacías las variables
   de Evolution, Supabase y grupos. Así una prueba local nunca escribe a clientes reales ni registra ventas.
2. Conversar con el agente:

   ```bash
   python tests/test_local.py
   ```

3. Probar con el responsable del negocio al menos: saludo, pregunta de precio, pedido completo hasta el pago,
   cliente que pide algo que no existe, reclamo (debe transferir), pregunta de envío a otra ciudad.
4. Ajustar `prompts.yaml` y repetir.
5. Adaptar los escenarios de `tests/evals/escenarios.yaml` al negocio (mismos tipos de caso, datos reales del
   catálogo) y correr la batería (usa la API, tiene costo de centavos):

   ```bash
   python tests/evals/correr_evals.py --sin-juez     # solo reglas automáticas, más barato
   python tests/evals/correr_evals.py                # batería completa con juez (~25 escenarios, centavos de US$)
   python tests/evals/correr_evals.py --solo id1,id2 # repetir solo algunos
   ```

   Hay un tope de gasto por corrida (`--max-usd`, por defecto US$1). Algunos escenarios pueden fallar de forma
   intermitente: comparar con la corrida anterior antes de concluir que algo se rompió.

**Listo cuando:** el responsable del negocio aprueba las conversaciones de prueba y los evals pasan.

---

## Fase 5 — Base de datos de ventas (Supabase, recomendado)

1. Crear un proyecto en Supabase (o usar uno existente del negocio).
2. Ejecutar `sql/esquema_supabase.sql` en el editor SQL. Es idempotente.
3. Poner `SUPABASE_URL` y `SUPABASE_KEY` (service role, solo en el servidor) en el `.env` de producción.

Sin Supabase el agente atiende y vende igual, pero no guarda ventas ni recuerda los datos del cliente entre
compras (perfil de cliente frecuente).

**Listo cuando:** las tablas existen y una venta de prueba (fase 7) aparece en `ventas`.

---

## Fase 6 — Despliegue en servidor

Seguir [DESPLIEGUE.md](DESPLIEGUE.md):
1. Servidor con Docker y Evolution API (instancia conectada al número de WhatsApp del negocio).
2. Copiar la carpeta, crear el `.env` de producción, `docker compose up -d --build`.
3. Configurar el webhook de Evolution apuntando al agente (por la red interna de Docker).
4. Obtener los IDs de los grupos de ventas y de pagos y ponerlos en `.env`.

**Listo cuando:** `GET /` del agente responde `status: ok` y los logs muestran el arranque sin errores.

---

## Fase 7 — Salida a producción controlada

Checklist (todo con un número de WhatsApp de prueba, no de un cliente):

- [ ] Un mensaje de prueba recibe respuesta en < 30 s.
- [ ] Varios mensajes seguidos se responden juntos (debounce).
- [ ] Una foto de producto pedida con `[IMAGEN:…]` llega.
- [ ] Un audio se transcribe (si se configuró transcripción).
- [ ] Un pedido completo con comprobante: aviso en el grupo de ventas, comprobante reenviado al grupo de pagos,
      fila en Supabase `ventas`.
- [ ] Un vendedor escribe el emoji de pausa en un chat → el agente deja de responder ahí; lo vuelve a escribir → se reactiva.
- [ ] Un admin envía `!pausa` → el agente se detiene en todos los chats; `!activa` lo reactiva.
- [ ] Un reclamo dispara `[TRANSFERIR]` y llega el aviso al grupo de ventas.
- [ ] Seguimiento automático: decidir con el negocio si se activa (`SEGUIMIENTO_ABANDONO_HABILITADO`). Viene
      activado; se recomienda `false` hasta probarlo, porque escribe por iniciativa propia a clientes y, sin
      Supabase, no sabe si el cliente ya compró. Probarlo con un número de prueba que deje de responder 1 h.

> Las ventas se deduplican 24 h por número: dos pedidos de prueba seguidos desde el mismo número solo registran
> el primero. Usar números distintos o esperar un día.
- [ ] Capacitar al equipo de ventas con [OPERACION.md](OPERACION.md) (pausa, comandos, panel `/asesor`).

Recomendado: la primera semana revisar a diario los chats atendidos y convertir cada error en una regla del
prompt + un escenario de eval.

**Listo cuando:** todos los puntos están marcados y el responsable del negocio da el visto bueno.

---

## Fase 8 — Entregar

- Completar `docs/HISTORIAL_DEPLOYS.md` con la entrada `v1` (plantilla en [OPERACION.md](OPERACION.md#historial-de-cambios)).
- Dejar al negocio: dónde cambiar precios (prompts.yaml), cómo pausar el agente, cómo ver logs, a quién llamar.
- Verificar que `.env`, `data/` y las bases `.db` **no** están en git.
