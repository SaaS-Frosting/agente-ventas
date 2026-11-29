# Cuestionario del negocio

Toda la información que hace falta para adaptar el agente a una empresa nueva. El agente de IA que implemente
la herramienta debe **hacer estas preguntas al responsable del negocio** (en bloques, no todas de golpe) y
anotar las respuestas en `docs/respuestas_negocio.md` (plantilla al final) antes de tocar la configuración.

Si el negocio ya tiene material escrito (catálogo en PDF, lista de precios, web, preguntas frecuentes,
conversaciones de WhatsApp reales de sus vendedores), **pídelo primero**: responde la mitad del cuestionario y
es la mejor fuente para el tono del agente. Guárdalo en `knowledge/` (no se sube a git si tiene datos personales).

Cada pregunta indica a qué archivo va la respuesta: **B** = `config/business.yaml`, **P** = `config/prompts.yaml`,
**E** = `.env`.

---

## Bloque 1 — Identidad

| # | Pregunta | Va a |
|---|---|---|
| 1.1 | Nombre comercial del negocio y, en una frase, qué vende. | B `negocio.nombre`, `negocio.rubro`, `negocio.descripcion` |
| 1.2 | País, ciudad, dirección física (si hay tienda) y web. | B `negocio.*` |
| 1.3 | ¿Cómo se llamará el agente? (nombre propio, ej. "Sofía"). ¿Debe decir que es un asistente virtual si le preguntan? | B `agente.nombre`, P identidad |
| 1.4 | Tono: ¿tutea o trata de usted? ¿Formal, cercano, divertido? ¿Usa emojis? ¿Cuáles sí y cuáles nunca? | B `agente.tono`, P identidad |
| 1.5 | ¿Hay palabras, temas o promesas prohibidas? (ej. no hablar de la competencia, no prometer fechas exactas) | P prohibiciones |
| 1.6 | Pide 3 a 5 conversaciones reales en las que un vendedor vendió bien. Sirven de modelo de tono. | P ejemplos |

## Bloque 2 — Catálogo y precios

| # | Pregunta | Va a |
|---|---|---|
| 2.1 | Lista completa de productos/servicios que se venden por WhatsApp: nombre, presentaciones/variantes, precio, qué incluye. | P catálogo |
| 2.2 | ¿Qué productos NO se venden por este canal o están agotados? | P catálogo / prohibiciones |
| 2.3 | ¿Hay descuentos por volumen, combos o packs? ¿Reglas para combinarlos? | P precios por volumen |
| 2.4 | Promociones vigentes: qué incluyen, desde/hasta cuándo, a quién aplican. | P promociones |
| 2.5 | ¿Qué producto conviene ofrecer como venta adicional (up-sell / cross-sell)? | P flujo de venta |
| 2.6 | ¿Cómo se recomienda un producto? (preguntas que hace un buen vendedor para elegir: uso, tamaño, gusto…) | P guía de recomendación |
| 2.7 | Fotos de productos que el agente pueda enviar (archivo + cuándo enviarla). | B `imagenes`, carpeta `knowledge/`, P |
| 2.8 | Moneda y cómo se escribe el precio (ej. `S/ 39.90`, `$1.200`, `€12,50`). | B `moneda.*` |

## Bloque 3 — Envíos y entregas

| # | Pregunta | Va a |
|---|---|---|
| 3.1 | Zonas de reparto y tarifa de cada una (por distrito/comuna/colonia o por ciudad). | P envíos, B `cliente.division_envio` |
| 3.2 | ¿Envíos a otras ciudades? ¿Con qué empresa? ¿A domicilio o a agencia? ¿Quién paga el envío? | P envíos |
| 3.3 | ¿Hay envío gratis? ¿Desde qué monto o en qué casos? | P envíos |
| 3.4 | Días y horario de despacho. Hora límite para despachar el mismo día. Feriados. | B `calendario.*`, `negocio.horario_despachos` |
| 3.5 | ¿Se puede recoger en tienda? ¿Dónde y en qué horario? | P envíos |
| 3.6 | ¿Qué datos se necesitan para enviar y facturar? (nombre, documento, dirección, referencia, teléfono) ¿Cómo se llama el documento de identidad? | B `cliente.*`, P datos del cliente |

## Bloque 4 — Pagos

| # | Pregunta | Va a |
|---|---|---|
| 4.1 | Métodos de pago aceptados y datos exactos para pagar (número de billetera, cuenta bancaria, titular, link de pago). | P pagos, B `pagos.metodos` |
| 4.2 | ¿El cliente paga antes o contra entrega? ¿Se aceptan adelantos? | P pagos |
| 4.3 | ¿Qué hace el agente cuando llega un comprobante? (confirmar, pedir datos, derivar) | P cierre |
| 4.4 | ¿Se emite boleta/factura? ¿Qué datos pide? | P datos del cliente |

## Bloque 5 — Equipo humano y escalamiento

| # | Pregunta | Va a |
|---|---|---|
| 5.1 | ¿Quiénes atienden el WhatsApp además del agente? Sus números (para avisos y comandos de administrador). | E `ADMIN_NUMBERS`, `NUMERO_VENDEDOR` (ver `.env.example`) |
| 5.2 | ¿En qué casos el agente debe pasar el chat a un humano? (reclamos, pedidos grandes, ventas corporativas, cambios de pedido…) | P transferencia |
| 5.3 | Horario de atención humana. ¿Qué dice el agente fuera de ese horario? | B `negocio.horario_atencion_humana`, P |
| 5.4 | ¿Hay un grupo de WhatsApp donde avisar cada venta? ¿Y otro donde reenviar los comprobantes de pago (contabilidad)? | E grupos (ver `.env.example`) |
| 5.5 | ¿Números a los que el agente nunca debe responder? (proveedores, familiares, otros negocios) | E `BLOCKED_NUMBERS` |
| 5.6 | ¿Los vendedores quieren el panel `/asesor` para redactar con la voz del agente? ¿Quiénes? | E `ASESORES`, `ASESOR_SECRET` |

## Bloque 6 — Políticas y preguntas frecuentes

| # | Pregunta | Va a |
|---|---|---|
| 6.1 | Cambios, devoluciones y garantías. | P políticas |
| 6.2 | Las 10 preguntas que más hacen los clientes y su respuesta oficial. | P preguntas frecuentes |
| 6.3 | Servicios adicionales que no se venden por el chat pero se derivan (ventas corporativas, mayoristas, eventos). | P transferencia |

## Bloque 7 — Infraestructura

| # | Pregunta | Va a |
|---|---|---|
| 7.1 | ¿Tienen servidor (VPS) con Docker? ¿Ya usan Evolution API? ¿Tienen dominio? | docs/DESPLIEGUE.md |
| 7.2 | Número de WhatsApp que usará el agente (idealmente uno exclusivo del negocio, no personal). | Evolution |
| 7.3 | Clave de API de Anthropic (la crea el negocio en su propia cuenta; nunca se comparte por chat ni se sube a git). | E `ANTHROPIC_API_KEY` |
| 7.4 | ¿Quieren registrar ventas y clientes en Supabase? (recomendado; sin Supabase el agente funciona pero no guarda ventas ni perfiles) | E `SUPABASE_*`, `sql/esquema_supabase.sql` |
| 7.5 | ¿Quieren transcribir audios? (necesita clave de Groq u otro servicio compatible con Whisper) | E `TRANSCRIPCION_*` |
| 7.6 | ¿Quieren seguimiento automático de chats abandonados? ¿En qué horario NO se debe escribir a los clientes? | E `SEGUIMIENTO_*` |

---

## Plantilla de respuestas (`docs/respuestas_negocio.md`)

```markdown
# Respuestas del negocio — <Nombre>
Fecha: AAAA-MM-DD · Responsable: <nombre y cargo>

## 1. Identidad
...
## 2. Catálogo y precios
...
## 3. Envíos
...
## 4. Pagos
...
## 5. Equipo y escalamiento
...
## 6. Políticas y FAQ
...
## 7. Infraestructura
...
## Pendientes / dudas abiertas
- ...
```
