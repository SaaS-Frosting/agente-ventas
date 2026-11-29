# agent/tools.py — Herramientas del agente

"""
Herramientas específicas del negocio.
Extienden las capacidades del agente más allá de responder texto.
"""

import os
import logging

from agent import negocio

logger = logging.getLogger("agente_ventas")


# ── Imágenes que el agente puede enviar a los clientes ────────────────────
# El agente pide una imagen escribiendo el tag [IMAGEN:clave] en su respuesta.
# main.py detecta el tag, lo quita del texto y manda la foto después del
# mensaje. Las claves y rutas viven en business.yaml → `imagenes:`
# (clave → ruta dentro de knowledge/, carpeta montada como volumen: se puede
# reemplazar una foto en el servidor sin rebuild).
def imagenes_enviables() -> dict[str, str]:
    """Mapa clave → ruta de las imágenes enviables (recargado de business.yaml)."""
    return negocio.imagenes()


def obtener_horario() -> dict:
    """Retorna los horarios del negocio desde business.yaml."""
    return {
        "horario_agente": negocio.valor("negocio.horario_agente", "24 horas"),
        "horario_despachos": negocio.valor("negocio.horario_despachos", ""),
        "horario_atencion_humana": negocio.valor("negocio.horario_atencion_humana", ""),
    }


def obtener_ruta_imagen(clave: str) -> str | None:
    """
    Devuelve la ruta local de una imagen enviable a partir de su clave
    (la que el agente escribe en el tag [IMAGEN:clave]).
    Retorna None si la clave no existe o el archivo no está en disco.
    """
    ruta = imagenes_enviables().get(clave.strip().lower())
    if not ruta:
        logger.warning(f"Tag [IMAGEN:{clave}] con clave desconocida — se ignora")
        return None
    if not os.path.exists(ruta):
        logger.warning(f"Imagen '{clave}' no encontrada en disco ({ruta}) — se ignora")
        return None
    return ruta
