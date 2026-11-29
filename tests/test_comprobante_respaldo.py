# tests/test_comprobante_respaldo.py — ningún comprobante ni venta se pierde
#
# Fallos reales en el reenvío al grupo de pagos:
# 1. Una clienta: el agente confirmó el pago SIN el tag [COMPROBANTE] → no se
#    reenvió. Ahora Haiku revisa de respaldo las imágenes sin tag.
# 2. Otro cliente: el chat lo atendía un vendedor (pausado) → el agente no
#    procesó la imagen y nadie la reenvió. Ahora se reenvía igual.
# 3. Un tercero: el chat llegó como @lid y el caption (y la venta) salieron con el ID
#    interno. Ahora se reintenta resolver el número justo antes.
# Además: si llega un pago y no hay venta registrada en 24h → alerta.

import pytest
from unittest.mock import AsyncMock, MagicMock
from fastapi import Request

import agent.main as main
from agent.memory import (
    inicializar_db, limpiar_historial, guardar_mensaje, pausar_chat, reactivar_chat,
    activar_bot_global, pausar_bot_global, guardar_mapeo_lid,
)

GRUPO = "120363000000000000@g.us"
COTI = (
    "[VENDEDOR 11/11/2026 16:12] Perfecto, detalle de tu pedido:\n"
    "•⁠  ⁠03 Pack Hogar - S/ 280\n•⁠  ⁠Delivery - S/ 9\nTotal - S/ 289"
)
SI_COMPROBANTE = {"es_comprobante": True, "monto": 289.0}
NO_COMPROBANTE = {"es_comprobante": False, "monto": None}


@pytest.fixture
async def entorno(monkeypatch):
    await inicializar_db()
    await activar_bot_global()
    for d in (main._salientes_humanos, main._difusiones_detectadas, main._bot_enviados,
              main._mensajes_procesados, main._ventas_recientes, main._comprobantes_reenviados):
        d.clear()
    monkeypatch.setattr(main, "GRUPO_PAGOS_ID", GRUPO)
    monkeypatch.setattr(main, "VENTAS_VENDEDOR_HABILITADO", True)
    fx = {
        "admins": AsyncMock(),
        "texto": AsyncMock(return_value=True),
        "imagen": AsyncMock(return_value=True),
        "verificar": AsyncMock(return_value=SI_COMPROBANTE),
        "registrar": AsyncMock(return_value=True),
        "ultima": AsyncMock(return_value=None),
    }
    monkeypatch.setattr(main, "_notificar_admins", fx["admins"])
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", fx["texto"])
    monkeypatch.setattr(main.proveedor, "enviar_imagen", fx["imagen"])
    monkeypatch.setattr(main.proveedor, "_descargar_imagen_base64", AsyncMock(return_value=("B64PAGO", "image/jpeg")))
    monkeypatch.setattr(main, "verificar_comprobante", fx["verificar"])
    monkeypatch.setattr(main, "_registrar_venta_supabase", fx["registrar"])
    monkeypatch.setattr(main, "_ultima_venta_supabase", fx["ultima"])
    monkeypatch.setattr(main, "_notificar_grupo_venta", AsyncMock())
    monkeypatch.setattr(main, "obtener_origen_chat", AsyncMock(return_value={}))
    monkeypatch.setattr(main, "_consultar_cliente_supabase", AsyncMock(return_value=None))
    monkeypatch.setattr(main, "_upsert_cliente_supabase", AsyncMock(return_value=True))
    monkeypatch.setattr(main, "_encolar_mensaje", MagicMock())  # en el webhook, el agente no responde
    yield fx
    await activar_bot_global()


def _request(payload):
    req = MagicMock(spec=Request)
    req.json = AsyncMock(return_value=payload)
    req.headers = {}
    return req


def _imagen_entrante(tel, mid, pushname="Cliente Dos"):
    return {"event": "messages.upsert", "data": {
        "key": {"fromMe": False, "remoteJid": tel, "id": mid},
        "pushName": pushname,
        "message": {"imageMessage": {"mimetype": "image/jpeg"}},
    }}


def _alertas_pago(fx):
    return [c.args[0] for c in fx["admins"].call_args_list if "Pago recibido sin venta" in c.args[0]]


async def _preparar(tel, *mensajes):
    await reactivar_chat(tel)
    await limpiar_historial(tel)
    await main.descartar_venta_vendedor(tel)  # la tabla de ventas de vendedor persiste entre corridas
    for role, contenido in mensajes:
        await guardar_mensaje(tel, role, contenido)


# ── 1. El agente atiende pero olvida el tag ────────────────────────────────

async def test_sin_tag_pero_haiku_reconoce_comprobante_se_reenvia(entorno, monkeypatch):
    tel = "51900000902@s.whatsapp.net"
    await _preparar(tel)
    monkeypatch.setattr(main, "generar_respuesta", AsyncMock(
        return_value="¡Recibido! ✅ Ya tenemos tu pago de S/269 confirmado, gracias 🙌"))

    await main._procesar_mensaje_cliente(
        tel, "📷 [El cliente envió una imagen]",
        imagenes_comprobante=[("B64PAGO", "image/jpeg", "IMG-CLIENTA1")], pushname="Clienta Uno",
    )

    entorno["imagen"].assert_awaited_once()
    assert entorno["imagen"].call_args.args[0] == GRUPO
    assert "+51900000902 — Clienta Uno" in entorno["imagen"].call_args.kwargs["caption"]
    # Sin [VENTA:] y sin venta previa → alerta para registrarla a mano
    assert len(_alertas_pago(entorno)) == 1


async def test_sin_tag_y_haiku_dice_que_no_es_comprobante_no_reenvia(entorno, monkeypatch):
    tel = "51900000903@s.whatsapp.net"
    await _preparar(tel)
    entorno["verificar"].return_value = NO_COMPROBANTE
    monkeypatch.setattr(main, "generar_respuesta", AsyncMock(return_value="¡Qué buena foto! 😄"))

    await main._procesar_mensaje_cliente(
        tel, "📷 [El cliente envió una imagen]",
        imagenes_comprobante=[("B64FOTO", "image/jpeg", "IMG-PASEO")], pushname="Elizabeth",
    )

    entorno["imagen"].assert_not_awaited()
    assert _alertas_pago(entorno) == []


async def test_sin_tag_e_imagen_sin_descarga_no_llama_a_haiku(entorno, monkeypatch):
    tel = "51900002003@s.whatsapp.net"
    await _preparar(tel)
    monkeypatch.setattr(main, "generar_respuesta", AsyncMock(return_value="Cuéntame 😊"))

    await main._procesar_mensaje_cliente(
        tel, "📷", imagenes_comprobante=[(None, "image/jpeg", "IMG-X")], pushname="Ana",
    )

    entorno["verificar"].assert_not_awaited()
    entorno["imagen"].assert_not_awaited()


async def test_con_tag_y_venta_no_alerta_y_registra(entorno, monkeypatch):
    tel = "51900000904@s.whatsapp.net"
    await _preparar(tel)
    monkeypatch.setattr(main, "generar_respuesta", AsyncMock(return_value=(
        "[VENTA: Maceta mediana, envío S/9 zona norte | S/108] [COMPROBANTE] "
        "¡Recibido! ✅ Ya tenemos tu pago de S/108 confirmado, gracias 🙌")))

    await main._procesar_mensaje_cliente(
        tel, "📷", imagenes_comprobante=[("B64PAGO", "image/jpeg", "IMG-FER")], pushname="Fernando Meza",
    )

    entorno["imagen"].assert_awaited_once()
    entorno["registrar"].assert_awaited_once()
    assert _alertas_pago(entorno) == []
    # Con tag, no hace falta gastar en Haiku
    entorno["verificar"].assert_not_awaited()


async def test_con_tag_sin_venta_pero_con_venta_previa_no_alerta(entorno, monkeypatch):
    # Pago en partes: la venta ya estaba registrada → no es una venta perdida
    tel = "51900002005@s.whatsapp.net"
    await _preparar(tel)
    entorno["ultima"].return_value = {"id": 1, "total": 289, "registrada_en": "2026-11-11T10:00:00+00:00"}
    monkeypatch.setattr(main, "generar_respuesta", AsyncMock(return_value="[COMPROBANTE] ¡Recibido el resto! ✅"))

    await main._procesar_mensaje_cliente(
        tel, "📷", imagenes_comprobante=[("B64PAGO", "image/jpeg", "IMG-PARTE2")], pushname="Nati",
    )

    entorno["imagen"].assert_awaited_once()
    assert _alertas_pago(entorno) == []


# ── 2. Chat atendido por un vendedor (caso Cliente Dos) ─────────────────────

async def test_chat_pausado_comprobante_va_a_grupo_pagos_y_registra_venta(entorno):
    tel = "51900000905@s.whatsapp.net"
    await _preparar(tel, ("user", "quiero repetir, pero sin prensa"), ("assistant", COTI))
    await pausar_chat(tel)
    venta = {"id": 747, "total": 289, "registrada_en": "2026-11-11T21:14:51+00:00"}
    # 1ª consulta (antes de registrar): no hay venta; después ya existe
    entorno["ultima"].side_effect = [None, venta, venta]

    await main.webhook_handler(_request(_imagen_entrante(tel, "IMG-CLIENTE2")))

    entorno["registrar"].assert_awaited_once()
    assert entorno["registrar"].call_args.kwargs["cerrada_por"] == "vendedor"
    entorno["imagen"].assert_awaited_once()
    kwargs = entorno["imagen"].call_args.kwargs
    assert entorno["imagen"].call_args.args[0] == GRUPO
    assert kwargs["media_base64"] == "B64PAGO"
    assert kwargs["caption"].startswith("🧾 Comprobante de pago")
    assert "+51900000905 — Cliente Dos" in kwargs["caption"]
    # Haiku se llamó UNA vez (la caché sirve para la venta y el reenvío)
    assert entorno["verificar"].await_count == 1
    assert _alertas_pago(entorno) == []
    await reactivar_chat(tel)


async def test_chat_pausado_sin_cotizacion_reenvia_y_alerta_venta_faltante(entorno):
    tel = "51900002007@s.whatsapp.net"
    await _preparar(tel, ("assistant", "[VENDEDOR 11/11/2026 10:00] Hola, te paso los datos de pago"))
    await pausar_chat(tel)

    await main.webhook_handler(_request(_imagen_entrante(tel, "IMG-SINCOTI", "Rosa")))

    entorno["registrar"].assert_not_awaited()
    entorno["imagen"].assert_awaited_once()
    alertas = _alertas_pago(entorno)
    assert len(alertas) == 1
    assert "S/289" in alertas[0]  # monto leído por Haiku
    await reactivar_chat(tel)


async def test_chat_pausado_foto_que_no_es_pago_no_se_reenvia(entorno):
    tel = "51900000906@s.whatsapp.net"
    await _preparar(tel)
    await pausar_chat(tel)
    entorno["verificar"].return_value = NO_COMPROBANTE

    await main.webhook_handler(_request(_imagen_entrante(tel, "IMG-PRODUCTO", "Rodrigo")))

    entorno["imagen"].assert_not_awaited()
    assert _alertas_pago(entorno) == []
    await reactivar_chat(tel)


async def test_chat_pausado_haiku_falla_se_reenvia_como_posible(entorno):
    tel = "51900002009@s.whatsapp.net"
    await _preparar(tel)
    await pausar_chat(tel)
    entorno["verificar"].return_value = None

    await main.webhook_handler(_request(_imagen_entrante(tel, "IMG-DUDA", "Luis")))

    entorno["imagen"].assert_awaited_once()
    assert "Posible comprobante" in entorno["imagen"].call_args.kwargs["caption"]
    await reactivar_chat(tel)


async def test_chat_pausado_misma_imagen_dos_veces_un_solo_reenvio_y_alerta(entorno):
    tel = "51900002010@s.whatsapp.net"
    await _preparar(tel)
    await pausar_chat(tel)

    await main.webhook_handler(_request(_imagen_entrante(tel, "IMG-DUP", "Pepe")))
    main._mensajes_procesados.clear()  # simula que Evolution reenvía el evento
    await main.webhook_handler(_request(_imagen_entrante(tel, "IMG-DUP", "Pepe")))

    entorno["imagen"].assert_awaited_once()
    assert len(_alertas_pago(entorno)) == 1
    await reactivar_chat(tel)


async def test_bot_pausado_global_tambien_reenvia(entorno):
    tel = "51900002011@s.whatsapp.net"
    await _preparar(tel)
    await pausar_bot_global()

    await main.webhook_handler(_request(_imagen_entrante(tel, "IMG-GLOBAL", "Carla")))

    entorno["imagen"].assert_awaited_once()
    assert entorno["imagen"].call_args.args[0] == GRUPO


async def test_chat_se_pausa_mientras_espera_en_cola_igual_reenvia(entorno, monkeypatch):
    tel = "51900002012@s.whatsapp.net"
    await _preparar(tel)
    await pausar_chat(tel)
    generar = AsyncMock()
    monkeypatch.setattr(main, "generar_respuesta", generar)

    await main._procesar_mensaje_cliente(
        tel, "📷", imagenes_comprobante=[("B64PAGO", "image/jpeg", "IMG-COLA")], pushname="Mario",
    )

    generar.assert_not_awaited()  # El agente no responde (chat pausado)
    entorno["imagen"].assert_awaited_once()
    await reactivar_chat(tel)


async def test_texto_en_chat_pausado_no_llama_a_haiku(entorno):
    tel = "51900002013@s.whatsapp.net"
    await _preparar(tel)
    await pausar_chat(tel)
    evento = {"event": "messages.upsert", "data": {
        "key": {"fromMe": False, "remoteJid": tel, "id": "TXT-1"}, "message": {"conversation": "gracias"}}}

    await main.webhook_handler(_request(evento))

    entorno["verificar"].assert_not_awaited()
    entorno["imagen"].assert_not_awaited()
    await reactivar_chat(tel)


# ── 3. @lid: número real en el caption y en la venta ───────────────────────

async def test_lid_resuelto_al_reenviar_usa_numero_real(entorno, monkeypatch):
    lid = "700000000000007@lid"
    await guardar_mapeo_lid(lid, "51900000907@s.whatsapp.net")
    monkeypatch.setattr(main, "generar_respuesta", AsyncMock(return_value=(
        "[VENTA: Maceta grande, envío S/9 zona sur | S/108] [COMPROBANTE] ¡Recibido! ✅")))

    await main._procesar_mensaje_cliente(
        lid, "📷", imagenes_comprobante=[("B64PAGO", "image/jpeg", "IMG-CLIENTE3")], pushname="Cliente Tres",
    )

    caption = entorno["imagen"].call_args.kwargs["caption"]
    assert "+51900000907 — Cliente Tres" in caption
    assert "700000000000007" not in caption
    # La venta se registra con el número real, no con el ID interno
    assert entorno["registrar"].call_args.args[0] == "51900000907@s.whatsapp.net"


async def test_lid_sin_resolver_lo_avisa_en_el_caption(entorno, monkeypatch):
    lid = "11111111111111@lid"
    monkeypatch.setattr(main, "generar_respuesta", AsyncMock(return_value="[COMPROBANTE] ¡Recibido! ✅"))

    await main._procesar_mensaje_cliente(
        lid, "📷", imagenes_comprobante=[("B64PAGO", "image/jpeg", "IMG-LID")], pushname="Sin Número",
    )

    caption = entorno["imagen"].call_args.kwargs["caption"]
    assert "Sin Número — ⚠️ sin número visible (ID WhatsApp 11111111111111)" in caption


async def test_error_resolviendo_lid_no_rompe_el_reenvio(entorno, monkeypatch):
    monkeypatch.setattr(main, "resolver_lid_cacheado", AsyncMock(side_effect=RuntimeError("db caída")))
    monkeypatch.setattr(main, "generar_respuesta", AsyncMock(return_value="[COMPROBANTE] ¡Recibido! ✅"))

    await main._procesar_mensaje_cliente(
        "22222222222222@lid", "📷",
        imagenes_comprobante=[("B64PAGO", "image/jpeg", "IMG-LID-ERR")], pushname="X",
    )

    entorno["imagen"].assert_awaited_once()
