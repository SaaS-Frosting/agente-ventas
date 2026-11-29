# tests/test_respuesta_rapida.py — el agente espera menos antes de responder.
# Si el cliente sigue escribiendo mientras Claude genera, se rehace la respuesta
# con todo junto en vez de contestar dos veces (aún no se envió ni guardó nada).

import pytest
from unittest.mock import AsyncMock

import agent.main as main
from agent.memory import inicializar_db, limpiar_historial, obtener_historial, reactivar_chat, activar_bot_global

TEL = "51955550077@s.whatsapp.net"


@pytest.fixture
async def entorno(monkeypatch):
    await inicializar_db()
    await activar_bot_global()
    await reactivar_chat(TEL)
    await limpiar_historial(TEL)
    for d in (main._pending_messages, main._pending_imagen, main._pending_pushname):
        d.clear()
    monkeypatch.setattr(main, "_consultar_cliente_supabase", AsyncMock(return_value=None))
    monkeypatch.setattr(main, "_notificar_admins", AsyncMock())
    enviar = AsyncMock(return_value=True)
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", enviar)
    yield enviar


def test_espera_por_defecto_es_corta():
    assert main.DEBOUNCE_SEGUNDOS <= 3


async def test_mensaje_que_llega_mientras_genera_rehace_la_respuesta(entorno, monkeypatch):
    llamadas = []

    async def generar(texto, historial, **kwargs):
        llamadas.append(texto)
        if len(llamadas) == 1:
            main._pending_messages[TEL] = ["de color blanco por favor"]
        return f"respuesta {len(llamadas)}"

    monkeypatch.setattr(main, "generar_respuesta", generar)
    await main._procesar_mensaje_cliente(TEL, "quiero 1 maceta mediana")

    assert llamadas == ["quiero 1 maceta mediana", "quiero 1 maceta mediana\nde color blanco por favor"]
    assert entorno.await_count == 1
    assert entorno.call_args.args[1] == "respuesta 2"
    assert TEL not in main._pending_messages
    historial = await obtener_historial(TEL)
    assert [m["content"] for m in historial] == ["quiero 1 maceta mediana\nde color blanco por favor", "respuesta 2"]


async def test_imagen_que_llega_mientras_genera_se_usa_y_no_se_pierde(entorno, monkeypatch):
    vistas = []

    async def generar(texto, historial, **kwargs):
        vistas.append(kwargs.get("imagen_base64"))
        if len(vistas) == 1:
            main._pending_messages[TEL] = ["📷 [El cliente envió una imagen]"]
            main._pending_imagen[TEL] = [("B64", "image/jpeg", "ID1")]
        return "[COMPROBANTE] recibido"

    reenviar = AsyncMock()
    monkeypatch.setattr(main, "generar_respuesta", generar)
    monkeypatch.setattr(main, "_reenviar_comprobante", reenviar)
    await main._procesar_mensaje_cliente(TEL, "ya pagué")

    assert vistas == [None, "B64"]
    assert TEL not in main._pending_imagen
    assert reenviar.await_args.args[1:4] == ("B64", "image/jpeg", "ID1")


async def test_cliente_que_no_para_de_escribir_no_rehace_sin_limite(entorno, monkeypatch):
    llamadas = []

    async def generar(texto, historial, **kwargs):
        llamadas.append(texto)
        main._pending_messages[TEL] = [f"mensaje {len(llamadas)}"]
        return "respuesta"

    monkeypatch.setattr(main, "generar_respuesta", generar)
    await main._procesar_mensaje_cliente(TEL, "hola")

    assert len(llamadas) == main.MAX_REGENERACIONES + 1
    assert entorno.await_count == 1
    # Lo último queda en cola y el worker lo atiende en su siguiente vuelta
    assert main._pending_messages[TEL] == [f"mensaje {len(llamadas)}"]
