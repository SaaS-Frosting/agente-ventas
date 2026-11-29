# Operación diaria

Cómo convive el equipo de ventas con el agente, y cómo se mantiene una vez en producción.

---

## Controles del equipo de ventas (desde el WhatsApp del negocio)

| Acción | Cómo | Efecto |
|---|---|---|
| **Tomar un chat** | Un vendedor escribe el emoji de pausa (por defecto 👀, `business.yaml → agente.emoji_pausa`) en ese chat desde el teléfono/WhatsApp Web del negocio | El agente deja de responder **en ese chat** por 24 h |
| **Devolver un chat al agente** | Volver a escribir el emoji de pausa en el chat | El agente vuelve a atender ese chat |

> El emoji de pausa es un **interruptor**: alterna entre pausar y reactivar. Si el vendedor ya escribió un
> mensaje de texto en el chat, el agente **ya está pausado** ahí; mandar el emoji en ese momento lo reactivaría.
> Cada pausa y reactivación se avisa en el grupo de ventas.
| **Escribirle al cliente** | Escribir normal (texto) desde el teléfono | El mensaje queda en el historial como `[VENDEDOR fecha hora] …` y **el agente se pausa 24 h en ese chat** para no responder en paralelo. Para devolverlo antes, usar el emoji de pausa. Las ofertas del vendedor valen 72 h para el agente (`OFERTA_VENDEDOR_VIGENCIA_HORAS`). Las imágenes salientes no pausan (se asumen envíos masivos) |
| **Apagar el agente en todos los chats** | Desde un número de `ADMIN_NUMBERS`, escribir `!pausa` al número del agente | Pausa global hasta `!activa` |
| **Reactivar el agente** | `!activa` desde un número admin | |
| **Excluir un número para siempre** | Agregarlo a `BLOCKED_NUMBERS` en `.env` y reiniciar el contenedor | El agente nunca le responde |

> El agente **nunca** debe escribir el emoji de pausa: si lo hiciera, el eco de su propio mensaje pausaría el
> chat. El prompt lo prohíbe y el código lo trata como comando.

### Difusiones / campañas masivas

Si se envía el mismo mensaje a muchos chats en poco tiempo (por defecto 10 chats en 5 min, ver
`DIFUSION_UMBRAL_CHATS` y `DIFUSION_VENTANA_SEGUNDOS`), el agente lo reconoce como campaña: **no** se pausa en
esos chats y guarda el texto como `[CAMPAÑA fecha]`, así puede responder si el cliente contesta a la campaña.

### Transferencias

Cuando el agente decide que el caso es para un humano escribe `[TRANSFERIR]`: el chat se pausa 24 h y llega un aviso
al **grupo de ventas** (`GRUPO_VENTAS_ID`) con el número del cliente y su último mensaje. Sin grupo configurado
no hay aviso, así que en producción conviene configurarlo siempre. Para devolverlo al agente se usa el emoji de pausa.

### Ventas cerradas por vendedores

Si un vendedor envía una cotización con una línea de total (ej. `Total - S/ 204`) y luego llega un comprobante
del cliente, o el vendedor escribe `PAGADO` en la línea del total, el sistema registra la venta como cerrada por
el vendedor (tabla `ventas`, `cerrada_por = vendedor`). Para que funcione, la línea del total debe usar el símbolo
de `business.yaml → moneda.simbolo`.

### Grupos de aviso

- **Grupo de ventas:** recibe un aviso por cada venta registrada (del agente o de un vendedor).
- **Grupo de pagos:** recibe cada comprobante de pago que manda un cliente, con el número y el monto leído.

Los IDs de grupo (terminan en `@g.us`) van en `.env`; ver [DESPLIEGUE.md](DESPLIEGUE.md).

El grupo de ventas también recibe avisos operativos (pausas, reactivaciones, transferencias, seguimientos
enviados, difusiones detectadas, alertas de pagos sin venta). Es bastante movido: pedir al equipo que **no lo
silencie**, porque ahí llegan las transferencias a humano.

### Panel `/asesor`

Página web para que los vendedores escriban "lo que quieren decir" y el agente lo redacte con su voz y los
precios vigentes del prompt (alerta si el vendedor puso un precio distinto al oficial). Se activa definiendo
`ASESORES` en `.env` (pares `nombre:clave`, ver `.env.example`). Se entra en `https://<dominio-del-agente>/asesor`.

---

## Mantenimiento

### Qué se cambia dónde

| Quiero cambiar… | Archivo | ¿Rebuild? |
|---|---|---|
| Precios, catálogo, promociones, envíos, tono, reglas de venta | `config/prompts.yaml` | No (se recarga cada 10 min) |
| Nombre, moneda, zona horaria, feriados, fotos enviables, emoji de pausa | `config/business.yaml` | No (se recarga cada 10 min) |
| Fotos de productos | `knowledge/` + clave en `business.yaml → imagenes` | No |
| Números admin, grupos, interruptores, claves | `.env` | Reiniciar contenedor (`docker compose up -d`) |
| Lógica del agente (`agent/*.py`) o dependencias | código | Sí (`docker compose up -d --build`) |

### Buenas prácticas (aprendidas en producción)

1. **`config/prompts.yaml` es la única fuente de verdad de precios.** No copiar precios de la web, del ERP ni de
   la memoria: si cambian, se cambian aquí.
2. **Editar partiendo de la copia que está en el servidor**, no de una copia local que puede estar
   desactualizada. Antes de subir, leer el diff completo contra producción y confirmar que solo cambia lo pedido.
3. **Cada incidente real se convierte en una regla del prompt y en un escenario de eval.**
4. **Correr pruebas antes de desplegar:** `python -m pytest -q` si cambió código; evals si cambió el prompt.
5. **Backups antes de cada cambio en el servidor:** `cp archivo archivo.bak.AAAAMMDD_motivo`; si hay rebuild,
   `docker tag <imagen>:latest <imagen>:pre_vXX` para poder volver atrás en segundos.
6. **Versiones fijas en `requirements.txt`** (`==`): una actualización automática de una librería puede tumbar
   el agente en un rebuild. Actualizar a propósito, probando en local primero.
7. **Nunca borrar `data/`**: ahí vive la memoria de los chats (SQLite).
8. **Guardar los logs antes de un rebuild** si se está investigando algo: el rebuild los borra.
9. **Nunca subir a git** `.env`, `data/`, bases `.db`, ni conversaciones o reportes con datos de clientes.

### Datos de clientes y privacidad

- La memoria de chats (`data/agente.db`, tabla `mensajes`) guarda **todos** los mensajes sin vencimiento.
  Definir con el negocio cuánto tiempo conservarlos según la ley de protección de datos del país.
- Para borrar los mensajes de un cliente (a pedido suyo o por política): backup primero, luego con el contenedor
  detenido `sqlite3 data/agente.db "DELETE FROM mensajes WHERE telefono LIKE '%<numero>%';"` y, si se usa
  Supabase, borrar sus filas de `clientes`/`ventas`. Es irreversible: confirmar antes.
- Las fotos de comprobantes quedan en el grupo de pagos de WhatsApp, no en el servidor.

### Historial de cambios

Crear `docs/HISTORIAL_DEPLOYS.md` y anotar arriba cada cambio que llega a producción:

```markdown
## vXX — AAAA-MM-DD HH:MM — <título corto>
- **Autor:** <nombre>
- **Tipo:** prompt/config (sin rebuild) | código (rebuild) | .env | base de datos
- **Qué cambió y por qué:** …
- **Archivos:** …
- **Pruebas:** pytest N/N · evals …
- **Backup / rollback:** `prompts.yaml.bak.AAAAMMDD_motivo` · imagen `…:pre_vXX`
- **Pendientes:** …
```

En `.env` se anota el **nombre** de la variable que cambió, nunca su valor.

### Si algo sale mal

1. No arreglar a ciegas en producción.
2. Si el agente dice algo grave a un cliente: pausar ese chat con el emoji de pausa, o todo el agente con `!pausa`.
3. Si el último cambio rompió algo: rollback (restaurar el `.bak` o la imagen `pre_vXX`) y después investigar
   en local.
4. Ver [SOLUCION_PROBLEMAS.md](SOLUCION_PROBLEMAS.md).
