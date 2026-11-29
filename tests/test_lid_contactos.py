# tests/test_lid_contactos.py — Tests del fix para contactos @lid
#
# WhatsApp está migrando algunos contactos (sobre todo Android) a un sistema de
# identidad "@lid" sin exponer el número de teléfono real. Antes, estos mensajes
# se descartaban en silencio en agent/providers/evolution.py y el cliente nunca
# recibía respuesta — confirmado en producción: 186 mensajes de 22 contactos
# distintos descartados en 7 días. Estos tests cubren las 3 partes del fix:
#   1. La entrada ya no descarta @lid — los acepta como identidad válida.
#   2. El envío de salida preserva el JID completo para @lid (no lo pela a dígitos,
#      que no son un número de teléfono real y Evolution no los puede rutear).
#   3. Si el envío a un @lid falla igual, se notifica a los admins con el
#      pushName para que un vendedor responda manualmente — nunca queda en
#      silencio total sin que nadie se entere.

import pytest
from unittest.mock import AsyncMock, MagicMock
from fastapi import Request

import agent.main as main
from agent.memory import inicializar_db, obtener_historial, limpiar_historial


@pytest.fixture(autouse=True)
async def setup_db():
    await inicializar_db()
    yield


def _reset(telefono: str):
    main._pending_messages.pop(telefono, None)
    main._pending_imagen.pop(telefono, None)
    main._pending_pushname.pop(telefono, None)
    main._pending_tasks.pop(telefono, None)
    main._procesando.discard(telefono)
    main._bot_enviados.clear()


# ─────────────────────────────────────────────────────────────────────────────
# Parte 1 — la entrada ya no descarta mensajes @lid
# ─────────────────────────────────────────────────────────────────────────────

async def test_evolution_acepta_lid_sin_remoteJidAlt():
    """
    Caso real de producción: remoteJid es @lid y NO llega remoteJidAlt (WhatsApp
    no expone el número). Antes esto se descartaba con 'JID ignorado'. Ahora debe
    aceptarse, usando el @lid completo como identidad y capturando el pushName.
    """
    from agent.providers.evolution import ProveedorEvolution

    proveedor = ProveedorEvolution()
    payload = {
        "event": "messages.upsert",
        "data": {
            "key": {
                "fromMe": False,
                "remoteJid": "700000000000003@lid",
                "id": "MSG-LID-001",
            },
            "pushName": "Clienta Uno",
            "message": {"conversation": "Cuánto es el precio"},
        },
    }
    request = MagicMock(spec=Request)
    request.json = AsyncMock(return_value=payload)

    mensajes = await proveedor.parsear_webhook(request)

    assert len(mensajes) == 1
    assert mensajes[0].telefono == "700000000000003@lid"
    assert mensajes[0].texto == "Cuánto es el precio"
    assert mensajes[0].pushname == "Clienta Uno"


async def test_evolution_sigue_prefiriendo_remoteJidAlt_cuando_existe():
    """
    Regresión: cuando SÍ llega remoteJidAlt (el caso que ya funcionaba desde el
    fix de mayo), debe seguir resolviendo al número real, no al @lid.
    """
    from agent.providers.evolution import ProveedorEvolution

    proveedor = ProveedorEvolution()
    payload = {
        "event": "messages.upsert",
        "data": {
            "key": {
                "fromMe": False,
                "remoteJid": "700000000000001@lid",
                "remoteJidAlt": "51912345678@s.whatsapp.net",
                "id": "MSG-LID-002",
            },
            "pushName": "Cliente Normal",
            "message": {"conversation": "hola"},
        },
    }
    request = MagicMock(spec=Request)
    request.json = AsyncMock(return_value=payload)

    mensajes = await proveedor.parsear_webhook(request)

    assert len(mensajes) == 1
    assert mensajes[0].telefono == "51912345678@s.whatsapp.net"


async def test_evolution_sigue_ignorando_formatos_no_soportados():
    """Regresión: JIDs que no son ni @s.whatsapp.net ni @lid se siguen ignorando."""
    from agent.providers.evolution import ProveedorEvolution

    proveedor = ProveedorEvolution()
    payload = {
        "event": "messages.upsert",
        "data": {
            "key": {
                "fromMe": False,
                "remoteJid": "status@broadcast",
                "id": "MSG-BROADCAST",
            },
            "message": {"conversation": "..."},
        },
    }
    request = MagicMock(spec=Request)
    request.json = AsyncMock(return_value=payload)

    mensajes = await proveedor.parsear_webhook(request)
    assert len(mensajes) == 0


# ─────────────────────────────────────────────────────────────────────────────
# Parte 2 — el envío de salida preserva el JID completo para @lid
# ─────────────────────────────────────────────────────────────────────────────

class _FakeResponse:
    def __init__(self, status_code=200):
        self.status_code = status_code
        self.text = "ok"


async def test_enviar_mensaje_a_lid_preserva_jid_completo(monkeypatch):
    """
    Al responder a un contacto @lid, Evolution debe recibir el JID completo con
    su sufijo, NO los dígitos pelados (esos dígitos no son un número de teléfono
    real y Evolution/Baileys no sabría rutearlos).
    """
    from agent.providers.evolution import ProveedorEvolution

    proveedor = ProveedorEvolution()
    proveedor.api_key = "fake-key"
    mock_post = AsyncMock(return_value=_FakeResponse(200))
    monkeypatch.setattr(proveedor.http_client, "post", mock_post)

    ok = await proveedor.enviar_mensaje("700000000000003@lid", "hola")

    assert ok is True
    _, kwargs = mock_post.call_args
    assert kwargs["json"]["number"] == "700000000000003@lid"


async def test_enviar_mensaje_numero_normal_sigue_pelado(monkeypatch):
    """Regresión: para JIDs normales, se sigue mandando solo el número (sin @sufijo)."""
    from agent.providers.evolution import ProveedorEvolution

    proveedor = ProveedorEvolution()
    proveedor.api_key = "fake-key"
    mock_post = AsyncMock(return_value=_FakeResponse(200))
    monkeypatch.setattr(proveedor.http_client, "post", mock_post)

    ok = await proveedor.enviar_mensaje("51912345678@s.whatsapp.net", "hola")

    assert ok is True
    _, kwargs = mock_post.call_args
    assert kwargs["json"]["number"] == "51912345678"


# ─────────────────────────────────────────────────────────────────────────────
# Parte 3 — red de seguridad: notificar a admins si el envío a un @lid falla
# ─────────────────────────────────────────────────────────────────────────────

async def test_fallback_notifica_admins_si_falla_envio_a_lid(monkeypatch):
    telefono = "999888777666@lid"
    await limpiar_historial(telefono)
    _reset(telefono)

    monkeypatch.setattr(main, "generar_respuesta", AsyncMock(return_value="hola, soy Asistente"))
    monkeypatch.setattr(main, "_consultar_cliente_supabase", AsyncMock(return_value=None))
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", AsyncMock(return_value=False))
    mock_notificar = AsyncMock()
    monkeypatch.setattr(main, "_notificar_admins", mock_notificar)

    await main._procesar_mensaje_cliente(telefono, "hola", pushname="Clienta Uno")

    assert mock_notificar.await_count == 1
    mensaje_enviado = mock_notificar.call_args[0][0]
    assert "Clienta Uno" in mensaje_enviado
    assert "999888777666" in mensaje_enviado


async def test_fallback_no_se_dispara_para_numero_normal(monkeypatch):
    """Regresión: un fallo de envío a un número normal NO debe disparar la notificación nueva."""
    telefono = "51900000201@s.whatsapp.net"
    await limpiar_historial(telefono)
    _reset(telefono)

    monkeypatch.setattr(main, "generar_respuesta", AsyncMock(return_value="hola"))
    monkeypatch.setattr(main, "_consultar_cliente_supabase", AsyncMock(return_value=None))
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", AsyncMock(return_value=False))
    mock_notificar = AsyncMock()
    monkeypatch.setattr(main, "_notificar_admins", mock_notificar)

    await main._procesar_mensaje_cliente(telefono, "hola")

    assert mock_notificar.await_count == 0


# ─────────────────────────────────────────────────────────────────────────────
# Parte 4 — caché de mapeo @lid → número real (Fase 1 del fix de identidad partida)
#
# Evidencia real (ver memoria del proyecto): Evolution/Baileys manda
# remoteJidAlt de forma inconsistente para un mismo contacto @lid -- lo incluye
# en algunos mensajes y lo omite en otros, sin importar la dirección. Caso
# real: el vendedor le escribió a un cliente (ese evento SÍ
# traía remoteJidAlt, se resolvió al número real y ahí quedó pausado el chat);
# 2 minutos después el cliente mandó una foto bajo el mismo @lid pero SIN
# remoteJidAlt -- el agente lo trató como una conversación nueva sin pausa y
# respondió, aunque el chat "real" seguía pausado.
# ─────────────────────────────────────────────────────────────────────────────

async def test_evolution_expone_el_lid_crudo_cuando_resuelve_con_alt():
    """
    Cuando remoteJidAlt SÍ viene, el proveedor ya resuelve telefono al número
    real (regresión ya cubierta arriba) -- pero además debe exponer el @lid
    original en un campo aparte, para que main.py pueda aprender el mapeo.
    """
    from agent.providers.evolution import ProveedorEvolution

    proveedor = ProveedorEvolution()
    payload = {
        "event": "messages.upsert",
        "data": {
            "key": {
                "fromMe": True,
                "remoteJid": "700000000000004@lid",
                "remoteJidAlt": "51900000909@s.whatsapp.net",
                "id": "MSG-MAP-001",
            },
            "message": {"conversation": "Porfa por aquí coordinamos"},
        },
    }
    request = MagicMock(spec=Request)
    request.json = AsyncMock(return_value=payload)

    mensajes = await proveedor.parsear_webhook(request)

    assert len(mensajes) == 1
    assert mensajes[0].telefono == "51900000909@s.whatsapp.net"
    assert mensajes[0].jid_lid == "700000000000004@lid"


async def test_evolution_expone_jid_lid_none_para_numero_normal():
    """Regresión: un JID normal (no @lid) no debe setear jid_lid."""
    from agent.providers.evolution import ProveedorEvolution

    proveedor = ProveedorEvolution()
    payload = {
        "event": "messages.upsert",
        "data": {
            "key": {
                "fromMe": False,
                "remoteJid": "51912345678@s.whatsapp.net",
                "id": "MSG-MAP-002",
            },
            "message": {"conversation": "hola"},
        },
    }
    request = MagicMock(spec=Request)
    request.json = AsyncMock(return_value=payload)

    mensajes = await proveedor.parsear_webhook(request)

    assert mensajes[0].jid_lid is None


async def test_guardar_y_resolver_mapeo_lid_roundtrip():
    from agent.memory import guardar_mapeo_lid, resolver_lid_cacheado

    await guardar_mapeo_lid("999000111@lid", "51900000222@s.whatsapp.net")
    numero = await resolver_lid_cacheado("999000111@lid")

    assert numero == "51900000222@s.whatsapp.net"


async def test_resolver_lid_cacheado_retorna_none_si_no_se_conoce():
    from agent.memory import resolver_lid_cacheado

    assert await resolver_lid_cacheado("888000111@lid") is None


async def test_handoff_no_se_pierde_cuando_cliente_manda_lid_sin_alt_tras_aprender_mapeo(monkeypatch):
    """
    Reproduce el bug real end-to-end vía el webhook completo:
    1. El vendedor le escribe al cliente -- ese evento trae remoteJidAlt, el
       chat queda pausado bajo el número real.
    2. El cliente manda una foto bajo el mismo @lid, esta vez SIN remoteJidAlt.
    Con la caché aprendida en el paso 1, el mensaje debe tratarse como si
    viniera del número ya pausado -- el agente NO debe responder.
    """
    lid = "700000000000004@lid"
    numero = "51900000909@s.whatsapp.net"
    _reset(numero)
    _reset(lid)
    await limpiar_historial(numero)
    await limpiar_historial(lid)

    payload_vendedor = {
        "event": "messages.upsert",
        "data": {
            "key": {
                "fromMe": True,
                "remoteJid": lid,
                "remoteJidAlt": numero,
                "id": "MSG-E2E-001",
            },
            "message": {"conversation": "Porfa por aquí coordinamos los pedidos"},
        },
    }
    request1 = MagicMock(spec=Request)
    request1.json = AsyncMock(return_value=payload_vendedor)
    await main.webhook_handler(request1)

    from agent.memory import verificar_pausa, EstadoChat
    assert await verificar_pausa(numero) == EstadoChat.PAUSADO

    monkeypatch.setattr(main, "generar_respuesta", AsyncMock(return_value="esto no debería enviarse"))
    mock_enviar = AsyncMock(return_value=True)
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", mock_enviar)

    payload_cliente = {
        "event": "messages.upsert",
        "data": {
            "key": {
                "fromMe": False,
                "remoteJid": lid,
                "id": "MSG-E2E-002",
            },
            "pushName": "karloz101218",
            "message": {"imageMessage": {}},
        },
    }
    request2 = MagicMock(spec=Request)
    request2.json = AsyncMock(return_value=payload_cliente)
    try:
        await main.webhook_handler(request2)

        # Si el mensaje se bloqueó correctamente en el chequeo de pausa (antes de
        # encolar), NUNCA debió llegar a _encolar_mensaje bajo ninguna de las dos
        # identidades. Comprobar esto en vez de mock_enviar.assert_not_called():
        # el envío real solo ocurre 10s después (debounce) via una tarea en
        # background que este test no espera, así que "no se llamó todavía" sería
        # verdad incluso con el bug sin arreglar (falso positivo).
        assert lid not in main._pending_messages
        assert numero not in main._pending_messages
        mock_enviar.assert_not_called()
    finally:
        for clave in (lid, numero):
            tarea = main._pending_tasks.pop(clave, None)
            if tarea and not tarea.done():
                tarea.cancel()


async def test_fallback_no_se_dispara_si_el_envio_a_lid_si_funciona(monkeypatch):
    """El caso feliz: si el envío a un @lid SÍ funciona, no hay notificación de fallback."""
    telefono = "999888777667@lid"
    await limpiar_historial(telefono)
    _reset(telefono)

    monkeypatch.setattr(main, "generar_respuesta", AsyncMock(return_value="hola"))
    monkeypatch.setattr(main, "_consultar_cliente_supabase", AsyncMock(return_value=None))
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", AsyncMock(return_value=True))
    mock_notificar = AsyncMock()
    monkeypatch.setattr(main, "_notificar_admins", mock_notificar)

    await main._procesar_mensaje_cliente(telefono, "hola", pushname="Alguien")

    assert mock_notificar.await_count == 0
