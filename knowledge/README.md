# knowledge/ — Imágenes y material de referencia del negocio

## 1. Fotos que el agente envía al cliente

El agente puede adjuntar una foto escribiendo el tag `[IMAGEN:clave]` en su respuesta
(el sistema quita el tag y envía la imagen por WhatsApp después del texto).

Para agregar una foto nueva:

1. Copia el archivo aquí (`.jpg` o `.png`, idealmente menos de 1 MB), ej. `knowledge/monstera.jpg`.
2. Regístralo en `config/business.yaml`, sección `imagenes:` (clave → ruta):
   ```yaml
   imagenes:
     catalogo: "knowledge/catalogo.jpg"
     monstera: "knowledge/monstera.jpg"
   ```
3. Dile al agente cuándo usarla en `config/prompts.yaml`, sección 10 (tag `[IMAGEN:clave]`),
   usando exactamente la misma clave.
4. Si usas los evals, agrega la clave nueva a la regla `\[IMAGEN:(?!…)` de
   `tests/evals/escenarios.yaml` (reglas_globales).

Los cambios en `business.yaml` y `prompts.yaml` se recargan solos cada 10 minutos.
Un archivo de imagen nuevo sí necesita estar dentro del contenedor (si la carpeta no
está montada como volumen, hay que reconstruir la imagen).

Si el agente escribe una clave que no está registrada, el código la ignora (no envía nada)
y deja un aviso en el log.

### Archivo de ejemplo

- `catalogo.jpg` — imagen SINTÉTICA del negocio ficticio "Huerto Nativo", solo para que la
  clave `catalogo` funcione desde el primer arranque. **Reemplázala** por el catálogo real
  de tu negocio (mismo nombre de archivo o cambia la ruta en `business.yaml`).

## 2. Material de referencia (opcional)

Puedes guardar aquí documentos de apoyo para quienes configuran el agente (lista de
precios original, preguntas frecuentes, fichas de producto, políticas). **El agente no lee
estos archivos automáticamente**: lo que deba saber tiene que estar escrito en
`config/prompts.yaml`, que es la única fuente de verdad de precios y catálogo.

No guardes aquí datos de clientes, comprobantes reales ni credenciales.
