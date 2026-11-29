# Configuración

Tres archivos adaptan el agente a un negocio. Ninguno requiere tocar código.

| Archivo | Qué contiene | Se aplica |
|---|---|---|
| `config/business.yaml` | Datos estructurados que usa el código | Solo, cada 10 min (salvo `zona_horaria`: reiniciar) |
| `config/prompts.yaml` | Guion de ventas: personalidad, catálogo, precios, reglas | Solo, cada 10 min |
| `.env` | Claves, conexiones, números del equipo, interruptores | Reiniciando el contenedor |

---

## `config/business.yaml`

Trae valores de un negocio ficticio ("Huerto Nativo"). Reemplazarlos todos.

| Campo | Para qué lo usa el código | Ejemplo |
|---|---|---|
| `negocio.nombre` | Avisos internos, título de la API, panel `/asesor`, mensajes por defecto | `"Ferretería El Clavo"` |
| `negocio.rubro` | Prompts internos de Haiku ("una <rubro>") | `"ferretería"` |
| `negocio.bandera` | Única bandera permitida; cualquier otra que escriba el modelo se reemplaza. `""` = no corregir | `"🇨🇴"` |
| `negocio.horario_*`, `descripcion`, `web`, `direccion`, `pais`, `moneda.codigo`, `agente.tono` | **Informativos**: el código no los usa; el agente solo sabe lo que diga `prompts.yaml` | |
| `calendario.zona_horaria` | Hora local de todo el sistema (fecha en el prompt, horario de silencio, prefijos). **Requiere reiniciar** | `"America/Bogota"` |
| `calendario.dias_despacho` | Días en que se entrega (0 = lunes … 6 = domingo) para calcular el día de entrega | `[0,1,2,3,4,5]` |
| `calendario.hora_corte_despacho` | Vacío = un pago siempre se entrega el siguiente día de despacho. Un número (ej. `13`) = pagos antes de esa hora salen el mismo día | `13` |
| `calendario.feriados` | Días sin despacho (`AAAA-MM-DD`). Actualizar cada año | |
| `moneda.simbolo` | Avisos, prompts internos y detección de la línea "Total" en cotizaciones de vendedores | `"$"` |
| `moneda.nombre` | Prompts internos ("monto en <nombre>") | `"pesos"` |
| `cliente.documento_identidad` / `documento_empresa` | Textos sobre qué documento pedir | `"cédula"` / `"NIT"` |
| `cliente.division_envio` | Cómo se llama la zona de envío en avisos y extracción de datos | `"barrio"` |
| `cliente.pedir_celular_contacto`, `pedir_email`, `pedir_cumpleanos` | Si el agente pide esos datos al cerrar la venta (instrucción que el código agrega al contexto del cliente). Si se ponen en `false`, quitarlos también del paso 10 de `prompts.yaml` | `true` |
| `telefono.codigo_pais`, `largo_nacional`, `prefijo_celular` | Convertir un celular escrito por el cliente ("300 123 4567") al formato de WhatsApp | `"57"`, `10`, `"3"` |
| `pagos.metodos` | Lista que usa el verificador de comprobantes | `["Nequi", "Daviplata", "transferencia"]` |
| `agente.nombre` | Nombre del agente en avisos y panel. **Debe coincidir con el de `prompts.yaml`** | `"Mateo"` |
| `agente.emoji_pausa` | Emoji con que un vendedor pausa/reactiva un chat. Debe ser uno que el agente nunca use | `"👀"` |
| `imagenes` | `clave: ruta` de fotos que el agente puede enviar con `[IMAGEN:clave]`. Claves en minúsculas, números y `_` | `taladro: "knowledge/taladro.jpg"` |

Validar después de editar:

```bash
python -c "import yaml; yaml.safe_load(open('config/business.yaml', encoding='utf-8')); print('OK')"
```

> ⚠️ Si `business.yaml` tiene un error de sintaxis, el código usa valores por defecto genéricos (símbolo `$`,
> "nuestra tienda", etc.) y, por ejemplo, deja de reconocer cotizaciones en la moneda real. Validar siempre.

---

## `config/prompts.yaml`

Claves: `system_prompt` (obligatoria), `fallback_message`, `error_message` y, opcional, `modo_asesor`.

El `system_prompt` tiene 14 secciones numeradas. La cabecera del archivo indica cuáles son **[PERSONALIZAR]**
(contenido del negocio: identidad, saludo, catálogo, promos, envíos, pagos, políticas, guía de recomendación) y
cuáles son **[NÚCLEO]** (reglas que el código necesita o que evitan errores conocidos). Dentro del texto, cada
parte a reemplazar tiene una línea `<<PERSONALIZAR: …>>` que se borra al terminar.

Reglas para escribirlo bien:

1. **Es la única fuente de verdad de precios.** Si algo no está escrito, para el agente no existe.
2. **Escribir también lo que NO se vende y lo agotado**, para que el agente no lo ofrezca.
3. **Tarifas de envío explícitas** por zona. El agente no debe "deducir por cercanía".
4. **Ejemplos con precios reales y vigentes**: el modelo copia los ejemplos casi literal.
5. **No cambiar la sintaxis de los tags** (sección 10) ni los textos de los prefijos (sección 7).
6. **Mantener la numeración del flujo de venta**: el código menciona el "paso 10" (pedido de datos al pagar).
7. Totales sin separador de miles (`1200`, no `1.200`), con `.` para decimales.
8. **Nunca escribir el emoji de pausa** en ningún ejemplo.
9. Anotar cada cambio en el changelog de la cabecera (`vN — fecha — qué cambió`).

Después de cada cambio: validar el YAML y correr los evals (`tests/evals/`). Si `prompts.yaml` queda con un
error de sintaxis, el agente sigue usando la última versión válida y lo registra como ERROR en los logs: el cambio
**no** se aplica hasta corregirlo.

---

## `.env`

`.env.example` documenta **todas** las variables, con su valor por defecto y si son obligatorias. Mínimo para
producción:

| Variable | Qué es |
|---|---|
| `ANTHROPIC_API_KEY` | Clave de la API de Anthropic (cuenta del negocio) |
| `EVOLUTION_API_URL`, `EVOLUTION_API_KEY`, `EVOLUTION_INSTANCE` | Conexión a Evolution API |
| `DATABASE_URL` | Con Docker: `sqlite+aiosqlite:///./data/agente.db` (para que la memoria persista) |
| `GRUPO_VENTAS_ID` | Grupo que recibe ventas, transferencias y alertas (muy recomendado) |
| `GRUPO_PAGOS_ID` | Grupo que recibe los comprobantes |
| `ADMIN_NUMBERS` | Números que pueden mandar `!pausa` / `!activa` |
| `SUPABASE_URL`, `SUPABASE_KEY` | Registro de ventas y clientes (recomendado) |
| `DOMINIO_AGENTE` | Dominio para Traefik (lo lee `docker-compose.yml`) |
| `WEBHOOK_TOKEN` | Opcional. Secreto que Evolution debe enviar (`?token=`) — obligatorio en la práctica si el puerto 8000 queda expuesto |

Otras opcionales útiles: `TRANSCRIPCION_IDIOMA` (idioma de los audios, default `es`), `PROMPTS_CONFIG` y
`BUSINESS_CONFIG` (rutas alternativas de los YAML).

Para desarrollo local: **solo** `ANTHROPIC_API_KEY`. Con Evolution y Supabase vacíos, una prueba local no puede
escribir a clientes reales ni registrar ventas falsas. Nunca copiar el `.env` de producción a una PC.
