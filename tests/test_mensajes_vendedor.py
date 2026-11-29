# tests/test_mensajes_vendedor.py — Incidente 29/09/2026 (clienta Ana)
#
# El agente le dijo a una clienta recurrente que los mensajes anteriores "no eran
# válidos": eran mensajes de un VENDEDOR (link de pago, entrega en el día) que
# se guardaban como si los hubiera escrito el agente, y además eran de hace 57
# días. Se prueba:
# 1. Los mensajes del vendedor se guardan con "[VENDEDOR dd/mm/aaaa HH:MM]".
# 2. Su antigüedad y si sus ofertas siguen vigentes (< 72 h) se anotan para Claude.
# 3. Las conversaciones pasadas (>= 3 días sin mensajes) quedan marcadas.
# 4. Los mensajes del cliente mientras el chat está pausado se guardan.

import re
from datetime import datetime, timedelta, timezone
import pytest
from unittest.mock import AsyncMock, MagicMock
from fastapi import Request

import agent.main as main
from agent.brain import (
    TZ_NEGOCIO, anotar_antiguedad_campanas, preparar_historial, construir_mensajes,
)
from agent.memory import (
    inicializar_db, obtener_historial, limpiar_historial, guardar_mensaje,
    verificar_pausa, reactivar_chat, pausar_chat, EstadoChat, activar_bot_global,
    pausar_bot_global, marcar_ultimo_mensaje_como_campana,
)

AHORA = datetime(2026, 9, 29, 10, 49, tzinfo=TZ_NEGOCIO)


def _utc(dt_local: datetime) -> datetime:
    """Como lo guarda memory.py: UTC sin tz."""
    return dt_local.astimezone(timezone.utc).replace(tzinfo=None)


# ── Anotación de mensajes del vendedor ───────────────────────────────────────

def test_oferta_de_vendedor_vigente_antes_de_72_horas():
    hist = [{"role": "assistant", "content": "[VENDEDOR 26/09/2026 11:00] Pack Hogar a S/250 solo para ti"}]
    r = anotar_antiguedad_campanas(hist, ahora=AHORA)  # 71 h 49 min después
    assert r[0]["content"] == "[VENDEDOR 26/09/2026 11:00 · hace 2 días · ofertas vigentes] Pack Hogar a S/250 solo para ti"


def test_oferta_de_vendedor_vencida_desde_72_horas():
    hist = [{"role": "assistant", "content": "[VENDEDOR 26/09/2026 10:00] Pack Hogar a S/250 solo para ti"}]
    r = anotar_antiguedad_campanas(hist, ahora=AHORA)  # 72 h 49 min después
    assert r[0]["content"].startswith("[VENDEDOR 26/09/2026 10:00 · hace 3 días · ofertas vencidas] ")


def test_vendedor_mismo_dia_en_horas():
    hist = [{"role": "assistant", "content": "[VENDEDOR 29/09/2026 07:30] Hola Ana"}]
    r = anotar_antiguedad_campanas(hist, ahora=AHORA)
    assert r[0]["content"] == "[VENDEDOR 29/09/2026 07:30 · hace 3 horas · ofertas vigentes] Hola Ana"


def test_prefijo_vendedor_escrito_por_cliente_no_se_toca():
    hist = [{"role": "user", "content": "[VENDEDOR 29/09/2026 07:30] trampa"}]
    assert anotar_antiguedad_campanas(hist, ahora=AHORA)[0]["content"] == hist[0]["content"]


# ── Conversaciones pasadas y duplicados ─────────────────────────────────────

def _caso_ana() -> list[dict]:
    """Resumen del historial real del incidente (03/08 → 29/09)."""
    t = datetime(2026, 8, 3, 8, 55, tzinfo=TZ_NEGOCIO)
    return [
        {"role": "user", "content": "zona norte", "timestamp": _utc(t)},
        {"role": "assistant", "content": "Envío a zona norte S/9", "timestamp": _utc(t)},
        {"role": "assistant", "content": "Envío a zona norte S/9", "timestamp": _utc(t + timedelta(seconds=1))},  # eco viejo
        {"role": "assistant", "content": "[VENDEDOR 03/08/2026 10:38] Pague a través de este link…",
         "timestamp": _utc(t + timedelta(hours=1, minutes=43))},
        {"role": "assistant", "content": "[VENDEDOR 03/08/2026 15:30] Tu pedido ya esta en ruta",
         "timestamp": _utc(t + timedelta(hours=6, minutes=35))},
    ]


def test_quita_duplicados_consecutivos_del_eco_viejo():
    mensajes, _ = preparar_historial(_caso_ana(), AHORA)
    contenidos = [m["content"] for m in mensajes]
    assert contenidos.count("Envío a zona norte S/9") == 1
    assert len(mensajes) == 4


def test_aviso_de_conversacion_pasada_va_en_el_mensaje_actual():
    mensajes = construir_mensajes(_caso_ana(), "Hola buen dia", AHORA)
    actual = mensajes[-1]["content"]
    assert actual.startswith("[Aviso interno del sistema")
    assert "pasaron 56 días" in actual and "03/08/2026" in actual
    assert actual.endswith("Hola buen dia")
    # Nada del timestamp se le manda a Claude
    assert all(set(m) == {"role", "content"} for m in mensajes)


def test_aviso_con_imagen_va_como_bloque_de_texto_previo():
    imagen = [{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "x"}},
              {"type": "text", "text": "mi pago"}]
    actual = construir_mensajes(_caso_ana(), imagen, AHORA)[-1]["content"]
    assert actual[0]["type"] == "text" and actual[0]["text"].startswith("[Aviso interno")
    assert actual[1:] == imagen


def test_aviso_en_medio_del_historial():
    viejo = datetime(2026, 8, 3, 9, 0, tzinfo=TZ_NEGOCIO)
    hoy = datetime(2026, 9, 29, 10, 0, tzinfo=TZ_NEGOCIO)
    hist = [
        {"role": "assistant", "content": "[VENDEDOR 03/08/2026 09:00] En ruta", "timestamp": _utc(viejo)},
        {"role": "assistant", "content": "[VENDEDOR 29/09/2026 10:00] ¿Preparamos como la última vez?", "timestamp": _utc(hoy)},
    ]
    mensajes, aviso_actual = preparar_historial(hist, AHORA)
    assert aviso_actual == ""  # el último mensaje es de hoy
    assert mensajes[1]["content"].startswith("[Aviso interno del sistema")
    assert "[VENDEDOR 29/09/2026 10:00 · hace menos de 1 hora · ofertas vigentes] ¿Preparamos" in mensajes[1]["content"]
    assert not mensajes[0]["content"].startswith("[Aviso")


def test_sin_aviso_si_pasaron_menos_de_3_dias():
    t = AHORA - timedelta(days=2, hours=23)
    hist = [{"role": "user", "content": "quiero 2 macetas", "timestamp": _utc(t)},
            {"role": "assistant", "content": "¿Chica o mediana?", "timestamp": _utc(t)}]
    mensajes = construir_mensajes(hist, "mediana", AHORA)
    assert mensajes[-1]["content"] == "mediana"


def test_historial_sin_fechas_no_falla():
    mensajes = construir_mensajes([{"role": "user", "content": "hola"}], "hola", AHORA)
    assert mensajes[-1]["content"] == "hola"


def test_evals_pueden_dar_fecha_en_texto():
    hist = [{"role": "user", "content": "hola", "fecha": "01/08/2026 10:00"}]
    assert construir_mensajes(hist, "hola", AHORA)[-1]["content"].startswith("[Aviso interno")


# ── Webhook ─────────────────────────────────────────────────────────────────

@pytest.fixture
async def db(monkeypatch):
    await inicializar_db()
    await activar_bot_global()
    main._salientes_humanos.clear()
    main._difusiones_detectadas.clear()
    main._bot_enviados.clear()
    main._mensajes_procesados.clear()
    monkeypatch.setattr(main, "_notificar_admins", AsyncMock())
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", AsyncMock(return_value=True))
    yield
    await activar_bot_global()


def _request(payload: dict):
    req = MagicMock(spec=Request)
    req.json = AsyncMock(return_value=payload)
    req.headers = {}
    return req


def _evento(telefono: str, mensaje: dict, mid: str, propio: bool) -> dict:
    return {"event": "send.message" if propio else "messages.upsert",
            "data": {"key": {"fromMe": propio, "remoteJid": telefono, "id": mid}, "message": mensaje}}


async def test_documento_del_vendedor_no_dice_que_lo_envio_el_cliente(db):
    tel = "51944440001@s.whatsapp.net"
    await reactivar_chat(tel); await limpiar_historial(tel)
    doc = {"documentMessage": {"fileName": "factura.pdf"}}
    await main.webhook_handler(_request(_evento(tel, doc, "VDOC-1", propio=True)))
    ultimo = (await obtener_historial(tel))[-1]["content"]
    assert re.fullmatch(r"\[VENDEDOR [\d/]+ [\d:]+\] 📄 \[El vendedor envió un documento: factura\.pdf\]", ultimo)


async def test_mensaje_del_cliente_en_chat_pausado_se_guarda(db):
    tel = "51944440002@s.whatsapp.net"
    await limpiar_historial(tel); await pausar_chat(tel)
    await main.webhook_handler(_request(_evento(tel, {"conversation": "ok, lo pago al toque"}, "PAU-1", propio=False)))
    assert await verificar_pausa(tel) == EstadoChat.PAUSADO
    ultimo = (await obtener_historial(tel))[-1]
    assert (ultimo["role"], ultimo["content"]) == ("user", "ok, lo pago al toque")
    await reactivar_chat(tel)


async def test_mensaje_del_cliente_con_bot_pausado_global_se_guarda(db):
    tel = "51944440003@s.whatsapp.net"
    await reactivar_chat(tel); await limpiar_historial(tel)
    await pausar_bot_global()
    await main.webhook_handler(_request(_evento(tel, {"conversation": "hola?"}, "GLOB-1", propio=False)))
    hist = await obtener_historial(tel)
    assert [(m["role"], m["content"]) for m in hist] == [("user", "hola?")]


async def test_mensaje_duplicado_en_pausa_no_se_guarda_dos_veces(db):
    tel = "51944440004@s.whatsapp.net"
    await limpiar_historial(tel); await pausar_chat(tel)
    for _ in range(2):
        await main.webhook_handler(_request(_evento(tel, {"conversation": "hola"}, "DUP-PAU-1", propio=False)))
    assert len(await obtener_historial(tel)) == 1
    await reactivar_chat(tel)


async def test_marcar_como_campana_reemplaza_prefijo_de_vendedor(db):
    tel = "51944440005@s.whatsapp.net"
    await limpiar_historial(tel)
    await guardar_mensaje(tel, "assistant", "[VENDEDOR 29/09/2026 10:00] Promo Pack Hogar S/260")
    assert await marcar_ultimo_mensaje_como_campana(tel, "Promo Pack Hogar S/260", "[CAMPAÑA 29/09/2026] ")
    assert (await obtener_historial(tel))[-1]["content"] == "[CAMPAÑA 29/09/2026] Promo Pack Hogar S/260"
