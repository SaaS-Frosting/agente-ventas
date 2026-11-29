# tests/test_memoria_contexto.py — Tests de integridad del historial de conversación
#
# Cubren los dos bugs que hacían que el agente "olvidara" lo que el cliente decía:
#   Bug 1: el debounce cancelaba el procesamiento en curso → el mensaje del cliente
#          y su respuesta nunca se guardaban (pérdida de contexto).
#   Bug 2: el eco SEND_MESSAGE del propio bot se guardaba otra vez → cada respuesta
#          quedaba duplicada en el historial.

import asyncio
import pytest
from unittest.mock import AsyncMock

import agent.main as main
from agent.memory import inicializar_db, obtener_historial, limpiar_historial


@pytest.fixture(autouse=True)
async def setup_db():
    await inicializar_db()
    yield


def _reset_debounce(telefono: str):
    """Limpia el estado global del debounce para aislar cada test."""
    main._pending_messages.pop(telefono, None)
    main._pending_imagen.pop(telefono, None)
    main._pending_pushname.pop(telefono, None)
    main._pending_tasks.pop(telefono, None)
    main._procesando.discard(telefono)
    main._bot_enviados.clear()


# ─────────────────────────────────────────────────────────────────────────────
# Bug 1 — el debounce ya no pierde mensajes que llegan durante el procesamiento
# ─────────────────────────────────────────────────────────────────────────────

async def test_bug1_no_pierde_mensaje_durante_procesamiento(monkeypatch):
    """
    Si llega un segundo mensaje mientras el bot está generando la respuesta al
    primero, AMBOS mensajes del cliente deben quedar guardados en el historial.
    Antes, el segundo mensaje cancelaba el procesamiento del primero y este se
    perdía por completo (el agente re-preguntaba lo ya respondido).
    """
    telefono = "51900000101@s.whatsapp.net"
    await limpiar_historial(telefono)
    _reset_debounce(telefono)

    monkeypatch.setattr(main, "DEBOUNCE_SEGUNDOS", 0.05)

    procesando_m1 = asyncio.Event()
    permitir_fin_m1 = asyncio.Event()

    async def fake_generar(texto, historial, **kwargs):
        # Al procesar M1, avisa que empezó y espera permiso para terminar; eso deja
        # una ventana donde M1 está "en vuelo" y llega M2.
        if "M1" in texto:
            procesando_m1.set()
            await permitir_fin_m1.wait()
        return f"resp:{texto}"

    monkeypatch.setattr(main, "generar_respuesta", fake_generar)
    monkeypatch.setattr(main, "_consultar_cliente_supabase", AsyncMock(return_value=None))
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", AsyncMock(return_value=True))

    # 1. Llega M1 → tras el debounce corto empieza a procesarse y se bloquea
    main._encolar_mensaje(telefono, "M1")
    await asyncio.wait_for(procesando_m1.wait(), timeout=3)

    # 2. Mientras M1 está en vuelo, llega M2 (no debe cancelar nada)
    main._encolar_mensaje(telefono, "M2")

    # 3. Dejamos terminar M1; aún no se envió nada, así que se rehace con M2 incluido
    permitir_fin_m1.set()

    # Esperar a que el worker termine de drenar la cola
    for _ in range(150):
        await asyncio.sleep(0.02)
        if telefono not in main._procesando and not main._pending_messages.get(telefono):
            await asyncio.sleep(0.05)  # margen para la última vuelta
            break

    contenidos = [m["content"] for m in await obtener_historial(telefono)]
    assert contenidos == ["M1\nM2", "resp:M1\nM2"], f"Se perdió un mensaje: {contenidos}"


async def test_mensaje_que_llega_mientras_se_envia_se_atiende_despues(monkeypatch):
    """Si la respuesta ya salió, el mensaje nuevo se atiende en la siguiente vuelta."""
    telefono = "51900000105@s.whatsapp.net"
    await limpiar_historial(telefono)
    _reset_debounce(telefono)
    monkeypatch.setattr(main, "DEBOUNCE_SEGUNDOS", 0.05)

    async def fake_generar(texto, historial, **kwargs):
        return f"resp:{texto}"

    async def fake_enviar(destino, texto):
        if texto == "resp:M1":
            main._encolar_mensaje(telefono, "M2")
        return True

    monkeypatch.setattr(main, "generar_respuesta", fake_generar)
    monkeypatch.setattr(main, "_consultar_cliente_supabase", AsyncMock(return_value=None))
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", fake_enviar)

    main._encolar_mensaje(telefono, "M1")
    for _ in range(150):
        await asyncio.sleep(0.02)
        if len(await obtener_historial(telefono)) == 4:
            break

    contenidos = [m["content"] for m in await obtener_historial(telefono)]
    assert contenidos == ["M1", "resp:M1", "M2", "resp:M2"]


async def test_bug1_mensajes_en_ventana_de_espera_se_combinan(monkeypatch):
    """
    Dos mensajes que llegan dentro de la ventana de debounce (antes de empezar a
    procesar) se combinan en un solo turno — comportamiento original preservado.
    """
    telefono = "51900000104@s.whatsapp.net"
    await limpiar_historial(telefono)
    _reset_debounce(telefono)

    monkeypatch.setattr(main, "DEBOUNCE_SEGUNDOS", 0.15)
    monkeypatch.setattr(main, "generar_respuesta", AsyncMock(return_value="ok"))
    monkeypatch.setattr(main, "_consultar_cliente_supabase", AsyncMock(return_value=None))
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", AsyncMock(return_value=True))

    main._encolar_mensaje(telefono, "hola")
    await asyncio.sleep(0.02)
    main._encolar_mensaje(telefono, "quiero una planta")  # dentro de la ventana

    for _ in range(100):
        await asyncio.sleep(0.02)
        if telefono not in main._procesando and not main._pending_messages.get(telefono):
            break

    hist = await obtener_historial(telefono)
    usuarios = [m["content"] for m in hist if m["role"] == "user"]
    assert usuarios == ["hola\nquiero una planta"], f"No se combinaron: {usuarios}"


# ─────────────────────────────────────────────────────────────────────────────
# Bug 2 — el eco del propio bot ya no duplica el historial
# ─────────────────────────────────────────────────────────────────────────────

async def test_bug2_eco_del_bot_no_duplica_historial(monkeypatch):
    """
    Tras un turno del cliente, la respuesta del bot queda guardada UNA vez. Cuando
    Evolution devuelve el eco SEND_MESSAGE de ese mismo texto, el guard lo reconoce
    y no lo vuelve a guardar.
    """
    telefono = "51900000102@s.whatsapp.net"
    await limpiar_historial(telefono)
    _reset_debounce(telefono)

    monkeypatch.setattr(main, "generar_respuesta", AsyncMock(return_value="Hola, soy Asistente"))
    monkeypatch.setattr(main, "_consultar_cliente_supabase", AsyncMock(return_value=None))
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", AsyncMock(return_value=True))

    await main._procesar_mensaje_cliente(telefono, "hola")

    hist1 = await obtener_historial(telefono)
    assert [m["role"] for m in hist1] == ["user", "assistant"]
    assert hist1[1]["content"] == "Hola, soy Asistente"

    # Llega el eco del bot: el guard del webhook lo reconoce y NO lo reguarda
    es_eco = main._es_eco_de_bot(telefono, "Hola, soy Asistente")
    assert es_eco is True
    if not es_eco:  # replica exacta de la lógica del webhook
        await main.guardar_mensaje(telefono, "assistant", "Hola, soy Asistente")

    hist2 = await obtener_historial(telefono)
    assert len(hist2) == 2, f"El historial se duplicó: {[m['content'] for m in hist2]}"


async def test_bug2_mensaje_humano_si_se_guarda():
    """
    Un mensaje tipeado por un vendedor humano (sin firma registrada) NO se confunde
    con un eco del bot → debe guardarse para que el agente tenga ese contexto.
    """
    telefono = "51900000103@s.whatsapp.net"
    _reset_debounce(telefono)
    assert main._es_eco_de_bot(telefono, "Aquí Luis, yo te atiendo") is False


async def test_bug2_firma_se_consume_una_sola_vez():
    """Cada envío empareja con un solo eco; un segundo mensaje idéntico ya no matchea."""
    telefono = "51900000105@s.whatsapp.net"
    _reset_debounce(telefono)
    main._registrar_envio_bot(telefono, "mismo texto")
    assert main._es_eco_de_bot(telefono, "mismo texto") is True   # eco emparejado
    assert main._es_eco_de_bot(telefono, "mismo texto") is False  # ya consumido
