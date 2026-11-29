# tests/test_handoff.py — Tests del sistema de handoff humano

import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from fastapi import Request

# ── Test 1: evolution.py pasa mensajes fromMe con es_propio=True ──

@pytest.mark.asyncio
async def test_evolution_parsea_mensaje_propio():
    """El proveedor debe pasar mensajes fromMe=True con es_propio=True."""
    from agent.providers.evolution import ProveedorEvolution

    proveedor = ProveedorEvolution()

    payload = {
        "event": "messages.upsert",
        "data": {
            "key": {
                "fromMe": True,
                "remoteJid": "51900000901@s.whatsapp.net",
                "id": "MSG001",
            },
            "message": {"conversation": "👀"},
        },
    }

    request = MagicMock(spec=Request)
    request.json = AsyncMock(return_value=payload)

    mensajes = await proveedor.parsear_webhook(request)

    assert len(mensajes) == 1
    assert mensajes[0].es_propio is True
    assert mensajes[0].texto == "👀"
    assert mensajes[0].telefono == "51900000901@s.whatsapp.net"


@pytest.mark.asyncio
async def test_evolution_ignora_grupos_propios():
    """Mensajes propios en grupos deben seguir siendo ignorados."""
    from agent.providers.evolution import ProveedorEvolution

    proveedor = ProveedorEvolution()

    payload = {
        "event": "messages.upsert",
        "data": {
            "key": {
                "fromMe": True,
                "remoteJid": "120363423023210773@g.us",
                "id": "MSG002",
            },
            "message": {"conversation": "mensaje en grupo"},
        },
    }

    request = MagicMock(spec=Request)
    request.json = AsyncMock(return_value=payload)

    mensajes = await proveedor.parsear_webhook(request)
    assert len(mensajes) == 0


# ── Tests de funciones de memoria ──

from datetime import datetime, timedelta


async def db_limpia():
    """Inicializa la DB para cada test."""
    from agent.memory import inicializar_db
    await inicializar_db()


@pytest.fixture(autouse=True)
async def setup_db():
    await db_limpia()
    yield


async def test_pausar_chat_crea_registro():
    from agent.memory import pausar_chat, verificar_pausa, EstadoChat

    await pausar_chat("51900000001@s.whatsapp.net")
    estado = await verificar_pausa("51900000001@s.whatsapp.net")
    assert estado == EstadoChat.PAUSADO


async def test_reactivar_chat_elimina_registro():
    from agent.memory import pausar_chat, reactivar_chat, verificar_pausa, EstadoChat

    await pausar_chat("51900000002@s.whatsapp.net")
    await reactivar_chat("51900000002@s.whatsapp.net")
    estado = await verificar_pausa("51900000002@s.whatsapp.net")
    assert estado == EstadoChat.ACTIVO


async def test_verificar_pausa_chat_no_pausado():
    from agent.memory import verificar_pausa, EstadoChat

    estado = await verificar_pausa("51900000099@s.whatsapp.net")
    assert estado == EstadoChat.ACTIVO


async def test_verificar_pausa_detecta_expiracion():
    from agent.memory import pausar_chat, verificar_pausa, EstadoChat, async_session, ChatPausado

    telefono = "51900000003@s.whatsapp.net"
    await pausar_chat(telefono)

    # Retroceder ultimo_vendedor 25 horas para simular expiración (timeout = 24h)
    async with async_session() as session:
        chat = await session.get(ChatPausado, telefono)
        chat.ultimo_vendedor = datetime.utcnow() - timedelta(hours=25)
        await session.commit()

    estado = await verificar_pausa(telefono)
    assert estado == EstadoChat.EXPIRADO

    # Verificar que el registro fue eliminado
    estado_post = await verificar_pausa(telefono)
    assert estado_post == EstadoChat.ACTIVO


async def test_actualizar_actividad_vendedor():
    from agent.memory import pausar_chat, actualizar_actividad_vendedor, async_session, ChatPausado

    telefono = "51900000004@s.whatsapp.net"
    await pausar_chat(telefono)

    # Retroceder ultimo_vendedor 30 minutos
    async with async_session() as session:
        chat = await session.get(ChatPausado, telefono)
        chat.ultimo_vendedor = datetime.utcnow() - timedelta(minutes=30)
        await session.commit()

    await actualizar_actividad_vendedor(telefono)

    async with async_session() as session:
        chat = await session.get(ChatPausado, telefono)
        diferencia = datetime.utcnow() - chat.ultimo_vendedor
        assert diferencia.total_seconds() < 5


# ── Race condition: el vendedor pausa el chat MIENTRAS el mensaje del cliente
# ya estaba encolado (debounce) o Claude ya estaba generando la respuesta.
# Bug real, confirmado en logs de producción: el mensaje
# se encolaba con el chat todavía activo, pero para cuando el worker de
# debounce llegaba a procesarlo el vendedor ya había mandado 👀 — y
# _procesar_mensaje_cliente igual respondía porque nunca volvía a chequear
# verificar_pausa() antes de llamar a Claude / enviar. ──

async def test_no_responde_si_el_chat_se_pauso_mientras_el_mensaje_esperaba_en_cola(monkeypatch):
    import agent.main as main
    from agent.memory import pausar_chat
    from unittest.mock import AsyncMock

    telefono = "51900000005@s.whatsapp.net"

    # El mensaje ya pasó el chequeo de pausa en el webhook y quedó encolado
    # (chat activo en ese momento). Ahora, antes de que el worker de debounce
    # llegue a procesarlo, el vendedor manda 👀 y pausa el chat.
    await pausar_chat(telefono)

    mock_generar = AsyncMock(return_value="Esta respuesta NO debería enviarse")
    mock_enviar = AsyncMock(return_value=True)
    monkeypatch.setattr(main, "generar_respuesta", mock_generar)
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", mock_enviar)

    await main._procesar_mensaje_cliente(telefono, "hola, sigues ahí?")

    mock_generar.assert_not_called()
    mock_enviar.assert_not_called()


async def test_responde_normalmente_si_el_chat_sigue_activo(monkeypatch):
    """Control: sin pausa, _procesar_mensaje_cliente debe seguir funcionando igual."""
    import agent.main as main
    from unittest.mock import AsyncMock

    telefono = "51900000006@s.whatsapp.net"

    mock_generar = AsyncMock(return_value="¡Hola! 😊")
    mock_enviar = AsyncMock(return_value=True)
    monkeypatch.setattr(main, "generar_respuesta", mock_generar)
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", mock_enviar)

    await main._procesar_mensaje_cliente(telefono, "hola")

    mock_generar.assert_called_once()
    mock_enviar.assert_called_once()
