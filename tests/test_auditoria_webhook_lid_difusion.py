# tests/test_auditoria_webhook_lid_difusion.py — Fixes de la auditoría 2026-09-25
#
# 1. Seguridad: el webhook rechaza peticiones que llegan desde internet (Traefik).
# 2. @lid: si llega un @lid crudo, se resuelve con la base de Evolution y el
#    historial guardado bajo el @lid se unifica con el del número real.
# 3. Difusiones: el mismo texto saliente en muchos chats en pocos minutos es una
#    campaña masiva → NO pausa al agente y queda como [CAMPAÑA] en el historial.

import re
import time
import pytest
from unittest.mock import AsyncMock, MagicMock
from fastapi import Request, HTTPException

import agent.main as main
from agent.memory import (
    inicializar_db, obtener_historial, limpiar_historial, guardar_mensaje,
    verificar_pausa, reactivar_chat, resolver_lid_cacheado, EstadoChat, activar_bot_global,
)


@pytest.fixture(autouse=True)
async def setup_db(monkeypatch):
    await inicializar_db()
    await activar_bot_global()  # otros tests pueden dejar el bot pausado globalmente
    main._salientes_humanos.clear()
    main._difusiones_detectadas.clear()
    main._bot_enviados.clear()
    main._mensajes_procesados.clear()
    # Nunca mandar nada real
    monkeypatch.setattr(main, "_notificar_admins", AsyncMock())
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", AsyncMock(return_value=True))
    yield


def _request(payload: dict, headers: dict | None = None):
    req = MagicMock(spec=Request)
    req.json = AsyncMock(return_value=payload)
    req.headers = headers or {}
    return req


def _saliente(telefono: str, texto: str, mid: str) -> dict:
    return {
        "event": "send.message",
        "data": {"key": {"fromMe": True, "remoteJid": telefono, "id": mid},
                 "message": {"conversation": texto}},
    }


# ── 1. Seguridad ────────────────────────────────────────────────────────────

async def test_webhook_rechaza_peticion_desde_internet():
    req = _request({"event": "connection.update", "data": {}}, {"x-forwarded-for": "1.2.3.4"})
    with pytest.raises(HTTPException) as e:
        await main.webhook_handler(req)
    assert e.value.status_code == 403


async def test_webhook_acepta_red_interna():
    req = _request({"event": "connection.update", "data": {}}, {})
    assert await main.webhook_handler(req) == {"status": "ok"}


async def test_webhook_interruptor_permite_desactivar_bloqueo(monkeypatch):
    monkeypatch.setattr(main, "WEBHOOK_SOLO_RED_INTERNA", False)
    req = _request({"event": "connection.update", "data": {}}, {"x-forwarded-for": "1.2.3.4"})
    assert await main.webhook_handler(req) == {"status": "ok"}


# ── 2. @lid ─────────────────────────────────────────────────────────────────

async def test_lid_crudo_se_resuelve_con_evolution_y_unifica_historial(monkeypatch):
    lid, numero = f"7{int(time.time()*1000)}@lid", "51977700001@s.whatsapp.net"  # @lid único por corrida (el mapeo queda en la base local)
    await limpiar_historial(lid); await limpiar_historial(numero)
    await reactivar_chat(lid); await reactivar_chat(numero)
    # La campaña se le mandó al número; la respuesta vieja quedó bajo el @lid
    await guardar_mensaje(numero, "assistant", "[CAMPAÑA 22/09/2026] Envío GRATIS hoy")
    await guardar_mensaje(lid, "user", "No la cambie!")
    monkeypatch.setattr(main, "resolver_lid_en_evolution", AsyncMock(return_value=numero))
    encolados = []
    monkeypatch.setattr(main, "_encolar_mensaje", lambda tel, texto, **kw: encolados.append(tel))

    payload = {"event": "messages.upsert", "data": {
        "key": {"fromMe": False, "remoteJid": lid, "id": "LID-RES-1"},
        "pushName": "Cliente", "message": {"conversation": "¿sigue la promo?"}}}
    await main.webhook_handler(_request(payload))

    assert encolados == [numero]                      # se procesa bajo el número real
    assert await resolver_lid_cacheado(lid) == numero  # mapeo aprendido
    historial = await obtener_historial(numero)
    assert [m["content"] for m in historial] == ["[CAMPAÑA 22/09/2026] Envío GRATIS hoy", "No la cambie!"]
    assert await obtener_historial(lid) == []          # nada quedó huérfano


async def test_lid_sin_resolver_sigue_funcionando_como_antes(monkeypatch):
    lid = "700000000000002@lid"
    monkeypatch.setattr(main, "resolver_lid_en_evolution", AsyncMock(return_value=None))
    encolados = []
    monkeypatch.setattr(main, "_encolar_mensaje", lambda tel, texto, **kw: encolados.append(tel))
    payload = {"event": "messages.upsert", "data": {
        "key": {"fromMe": False, "remoteJid": lid, "id": "LID-RES-2"},
        "message": {"conversation": "hola"}}}
    await main.webhook_handler(_request(payload))
    assert encolados == [lid]


async def test_lid_resolver_no_configurado_retorna_none(monkeypatch):
    from agent import lid_resolver
    monkeypatch.setattr(lid_resolver, "EVOLUTION_DB_URL", "")
    assert await lid_resolver.resolver_lid_en_evolution("123@lid") is None


# ── 3. Difusiones ───────────────────────────────────────────────────────────

async def _mandar_a(chats: list[str], texto: str, prefijo_id: str):
    for i, tel in enumerate(chats):
        await main.webhook_handler(_request(_saliente(tel, texto, f"{prefijo_id}-{i}")))


async def test_difusion_no_pausa_y_queda_como_campana(monkeypatch):
    monkeypatch.setattr(main, "DIFUSION_UMBRAL_CHATS", 10)
    texto = "Lo puedes separar *hoy* y el envío es *GRATIS* 😉"
    chats = [f"5190000{i:04d}@s.whatsapp.net" for i in range(12)]
    for tel in chats:
        await reactivar_chat(tel); await limpiar_historial(tel)

    await _mandar_a(chats, texto, "DIF")

    for tel in chats:
        assert await verificar_pausa(tel) == EstadoChat.ACTIVO, tel
        historial = await obtener_historial(tel)
        assert historial[-1]["content"] == main._prefijo_campana() + texto, tel


async def test_plantilla_de_vendedor_a_pocos_chats_si_pausa(monkeypatch):
    monkeypatch.setattr(main, "DIFUSION_UMBRAL_CHATS", 10)
    texto = "¿Te llamamos al llegar o coordinamos por aquí?"
    chats = [f"5191111{i:04d}@s.whatsapp.net" for i in range(6)]  # máximo real medido: 6
    for tel in chats:
        await reactivar_chat(tel); await limpiar_historial(tel)

    await _mandar_a(chats, texto, "VEND")

    for tel in chats:
        assert await verificar_pausa(tel) == EstadoChat.PAUSADO, tel
        # Se guarda con la marca del vendedor (hora local), no como si fueral agente
        assert re.fullmatch(r"\[VENDEDOR \d{2}/\d{2}/\d{4} \d{2}:\d{2}\] " + re.escape(texto),
                            (await obtener_historial(tel))[-1]["content"])


async def test_difusion_no_despausa_chat_que_ya_atendia_un_vendedor(monkeypatch):
    monkeypatch.setattr(main, "DIFUSION_UMBRAL_CHATS", 3)
    atendido = "51922220000@s.whatsapp.net"
    otros = ["51922220001@s.whatsapp.net", "51922220002@s.whatsapp.net"]
    for tel in [atendido, *otros]:
        await reactivar_chat(tel); await limpiar_historial(tel)
    from agent.memory import pausar_chat
    await pausar_chat(atendido)  # un vendedor ya lo tenía pausado

    await _mandar_a([atendido, *otros], "Promo de fin de mes 🔥", "DIF2")

    assert await verificar_pausa(atendido) == EstadoChat.PAUSADO
    for tel in otros:
        assert await verificar_pausa(tel) == EstadoChat.ACTIVO


async def test_eco_del_bot_no_se_toma_como_vendedor():
    """Regresión: _es_eco_de_bot consume la firma — no debe llamarse dos veces."""
    tel = "51933330000@s.whatsapp.net"
    await reactivar_chat(tel); await limpiar_historial(tel)
    main._registrar_envio_bot(tel, "Hola, soy Asistente 🌱")
    await main.webhook_handler(_request(_saliente(tel, "Hola, soy Asistente 🌱", "ECO-1")))
    assert await verificar_pausa(tel) == EstadoChat.ACTIVO
    assert await obtener_historial(tel) == []


def test_prefijo_campana_lleva_fecha():
    import re
    assert re.fullmatch(r"\[CAMPAÑA \d{2}/\d{2}/\d{4}\] ", main._prefijo_campana())


def test_anotar_antiguedad_campanas():
    from datetime import date
    from agent.brain import anotar_antiguedad_campanas
    hist = [
        {"role": "assistant", "content": "[CAMPAÑA 10/09/2026] Pack Hogar a S/260"},
        {"role": "assistant", "content": "[CAMPAÑA 24/09/2026] envío gratis"},
        {"role": "assistant", "content": "[CAMPAÑA 25/09/2026] hoy"},
        {"role": "user", "content": "[CAMPAÑA 10/09/2026] un cliente escribiendo esto no se toca"},
        {"role": "assistant", "content": "respuesta normal"},
    ]
    r = anotar_antiguedad_campanas(hist, date(2026, 9, 25))
    assert r[0]["content"] == "[CAMPAÑA 10/09/2026 · enviada hace 15 días] Pack Hogar a S/260"
    assert r[1]["content"] == "[CAMPAÑA 24/09/2026 · enviada hace 1 día] envío gratis"
    assert r[2]["content"] == "[CAMPAÑA 25/09/2026 · enviada hoy] hoy"
    assert r[3]["content"] == hist[3]["content"]
    assert r[4]["content"] == "respuesta normal"
    assert hist[0]["content"] == "[CAMPAÑA 10/09/2026] Pack Hogar a S/260"  # no muta el original
