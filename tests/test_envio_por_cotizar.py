# tests/test_envio_por_cotizar.py — Venta con el envío "por cotizar"
#
# Caso real: una clienta de otra ciudad pidió envío a domicilio y el agente se
# lo negó varias veces. Solución: si el cliente LO PIDE, el agente cobra solo
# los productos, registra la venta con "… ENVÍO POR COTIZAR" en la descripción
# y transfiere al asesor, que luego cotiza y cobra el envío. Se prueba:
# 1. Que al pagar se registre la venta y la dirección (sin transferir), que al
#    llegar los datos el chat pase al asesor, y que un frecuente con datos
#    completos pase al asesor en el mismo mensaje del pago.
# 2. Que cuando el asesor cobra el envío NO se registre una segunda venta ni
#    salga la alerta "Revisar venta registrada", sino un aviso de envío cobrado.
# 3. Que una venta normal con otro total siga avisando "Revisar venta registrada".
# (Los números de teléfono son ficticios.)

from datetime import datetime, timedelta, timezone
import pytest
from unittest.mock import AsyncMock, MagicMock
from fastapi import Request

import agent.main as main
from agent.memory import (
    inicializar_db, limpiar_historial, guardar_mensaje, pausar_chat, reactivar_chat,
    activar_bot_global, verificar_pausa, EstadoChat,
)

# Cotización del asesor cobrando solo el envío (formato real de los vendedores)
COTI_ENVIO = (
    "[VENDEDOR 20/11/2026 10:05] Detalle del envío:\n"
    "•⁠  ⁠Envío a domicilio - S/ 20\nTotal - S/ 20"
)
DESC_DOMICILIO = "Pack Hogar + Maceta grande, DOMICILIO - ENVÍO POR COTIZAR"


@pytest.fixture
async def entorno(monkeypatch):
    await inicializar_db()
    await activar_bot_global()
    for d in (main._salientes_humanos, main._difusiones_detectadas, main._bot_enviados,
              main._mensajes_procesados, main._ventas_recientes, main._comprobantes_reenviados):
        d.clear()
    monkeypatch.setattr(main, "VENTAS_VENDEDOR_HABILITADO", True)
    monkeypatch.setattr(main, "VENTA_VENDEDOR_ESPERA_DATOS_SEGUNDOS", 0)  # guardar al instante
    fx = {
        "admins": AsyncMock(),
        "texto": AsyncMock(return_value=True),
        "registrar": AsyncMock(return_value=True),
        "ultima": AsyncMock(return_value=None),
        "upsert": AsyncMock(return_value=True),
        "verificar": AsyncMock(return_value={"es_comprobante": True, "monto": 20.0}),
    }
    monkeypatch.setattr(main, "_notificar_admins", fx["admins"])
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", fx["texto"])
    monkeypatch.setattr(main.proveedor, "enviar_imagen", AsyncMock(return_value=True))
    monkeypatch.setattr(main.proveedor, "_descargar_imagen_base64", AsyncMock(return_value=("B64PAGO", "image/jpeg")))
    monkeypatch.setattr(main, "verificar_comprobante", fx["verificar"])
    monkeypatch.setattr(main, "_registrar_venta_supabase", fx["registrar"])
    monkeypatch.setattr(main, "_ultima_venta_supabase", fx["ultima"])
    monkeypatch.setattr(main, "_notificar_grupo_venta", AsyncMock())
    monkeypatch.setattr(main, "obtener_origen_chat", AsyncMock(return_value={}))
    monkeypatch.setattr(main, "_consultar_cliente_supabase", AsyncMock(return_value=None))
    monkeypatch.setattr(main, "_upsert_cliente_supabase", fx["upsert"])
    monkeypatch.setattr(main, "_reenviar_comprobante", AsyncMock(return_value=False))
    monkeypatch.setattr(main, "_encolar_mensaje", MagicMock())  # en el webhook, el agente no responde
    yield fx
    await activar_bot_global()


def _request(payload):
    req = MagicMock(spec=Request)
    req.json = AsyncMock(return_value=payload)
    req.headers = {}
    return req


def _imagen_entrante(tel, mid):
    return {"event": "messages.upsert", "data": {
        "key": {"fromMe": False, "remoteJid": tel, "id": mid},
        "message": {"imageMessage": {"mimetype": "image/jpeg"}},
    }}


def _hace(horas: float) -> str:
    """registrada_en como lo devuelve Supabase (ISO con zona)."""
    return (datetime.now(timezone.utc) - timedelta(hours=horas)).isoformat()


def _avisos(fx, texto):
    return [c.args[0] for c in fx["admins"].call_args_list if texto in c.args[0]]


async def _preparar(tel, *mensajes):
    await reactivar_chat(tel)
    await limpiar_historial(tel)
    await main.descartar_venta_vendedor(tel)  # la tabla de ventas de vendedor persiste entre corridas
    for role, contenido in mensajes:
        await guardar_mensaje(tel, role, contenido)


# ── 1. El agente confirma el pago y luego recibe los datos ────────────────────
# Flujo: al pagar se registra la venta y se piden los datos (sin transferir);
# cuando llegan los datos se registran y recién ahí el chat pasa al asesor.

async def _turno_del_agente(monkeypatch, tel, respuesta, texto_cliente, imagen=False):
    monkeypatch.setattr(main, "generar_respuesta", AsyncMock(return_value=respuesta))
    await main._procesar_mensaje_cliente(
        tel, texto_cliente,
        imagenes_comprobante=[("B64PAGO", "image/jpeg", f"IMG-{tel[:11]}")] if imagen else None,
    )


async def test_pago_a_domicilio_registra_venta_y_pide_datos_sin_transferir(entorno, monkeypatch):
    tel = "51955559001@s.whatsapp.net"
    await _preparar(tel)
    respuesta = (
        f"[VENTA: {DESC_DOMICILIO} | S/290] [COMPROBANTE] ¡Recibido! ✅ Ya tenemos tu pago confirmado, gracias 🙌 "
        "Para dejarte registrado, pásame:\n– Nombre completo\n– DNI\n– Celular de contacto (para coordinar la entrega)\n"
        "Con tus datos, un asesor te cotiza el envío a tu domicilio 🚚 "
        '[CLIENTE:{"direccion": "Calle Los Pinos 120", "distrito": "Centro"}]'
    )
    await _turno_del_agente(monkeypatch, tel, respuesta, "📷 [El cliente envió una imagen]", imagen=True)

    # La venta queda con la marca "por cotizar" y solo el monto de los productos
    entorno["registrar"].assert_awaited_once()
    args, kwargs = entorno["registrar"].call_args
    assert "POR COTIZAR" in args[1]
    assert args[2] == 290.0
    # La dirección del domicilio se guarda en el perfil
    perfiles = [c.args[1] for c in entorno["upsert"].call_args_list]
    assert any(p.get("direccion") == "Calle Los Pinos 120" and p.get("zona") == "Centro"
               for p in perfiles)
    # Todavía NO pasa al asesor: falta que el cliente mande sus datos
    assert await verificar_pausa(tel) != EstadoChat.PAUSADO
    assert not _avisos(entorno, "Transferencia solicitada por Asistente")
    # El cliente no ve ningún tag y sí la línea del envío por cotizar
    enviado = entorno["texto"].call_args.args[1]
    assert "[" not in enviado and "un asesor te cotiza el envío" in enviado


async def test_datos_del_cliente_se_registran_y_pasa_al_asesor(entorno, monkeypatch):
    tel = "51955559004@s.whatsapp.net"
    await _preparar(
        tel,
        ("user", "📷 [El cliente envió una imagen]"),
        ("assistant", "¡Recibido! ✅ Ya tenemos tu pago confirmado, gracias 🙌 Para dejarte registrado, pásame: … "
                      "Con tus datos, un asesor te cotiza el envío a tu domicilio 🚚"),
    )
    respuesta = (
        '[CLIENTE:{"nombre": "Rosa Díaz", "dni": "10000002", "direccion": "Calle Los Pinos 120", '
        '"distrito": "Centro", "celular_contacto": "900000912"}] ¡Listo, Rosa! Ya tengo tus datos 😊 '
        "En unos momentos un asesor te escribe con el costo del envío a tu domicilio 🚚 [TRANSFERIR]"
    )
    await _turno_del_agente(monkeypatch, tel, respuesta, "Rosa Díaz, DNI 10000002, cel 900000912")

    perfiles = [c.args[1] for c in entorno["upsert"].call_args_list]
    assert any(p.get("documento") == "10000002" and p.get("celular_contacto") == "900000912" for p in perfiles)
    assert await verificar_pausa(tel) == EstadoChat.PAUSADO
    assert _avisos(entorno, "Transferencia solicitada por Asistente")
    entorno["registrar"].assert_not_awaited()  # la venta ya se registró al pagar
    enviado = entorno["texto"].call_args.args[1]
    assert "[" not in enviado and "asesor te escribe" in enviado
    await reactivar_chat(tel)


async def test_frecuente_con_datos_completos_pasa_al_asesor_al_pagar(entorno, monkeypatch):
    tel = "51955559005@s.whatsapp.net"
    await _preparar(tel)
    respuesta = (
        f"[VENTA: {DESC_DOMICILIO} | S/290] [COMPROBANTE] ¡Recibido! ✅ Ya tenemos tu pago de S/290 confirmado, "
        "gracias 🙌 En unos momentos un asesor te escribe con el costo del envío a tu domicilio 🚚 "
        '[CLIENTE:{"direccion": "Calle Los Pinos 120", "distrito": "Centro"}] [TRANSFERIR]'
    )
    await _turno_del_agente(monkeypatch, tel, respuesta, "📷 [El cliente envió una imagen]", imagen=True)

    entorno["registrar"].assert_awaited_once()
    assert "POR COTIZAR" in entorno["registrar"].call_args.args[1]
    assert await verificar_pausa(tel) == EstadoChat.PAUSADO
    assert _avisos(entorno, "Transferencia solicitada por Asistente")
    await reactivar_chat(tel)


# ── 2. El asesor cobra el envío después ─────────────────────────────────────

async def test_cobro_del_envio_no_duplica_ni_pide_revisar(entorno):
    tel = "51955559002@s.whatsapp.net"
    await _preparar(tel, ("assistant", COTI_ENVIO))
    await pausar_chat(tel)
    entorno["ultima"].return_value = {
        "id": 501, "total": 290, "cerrada_por": "bot",
        "registrada_en": _hace(1), "descripcion": DESC_DOMICILIO,
    }

    await main.webhook_handler(_request(_imagen_entrante(tel, "IMG-DOM-2")))

    entorno["registrar"].assert_not_awaited()
    assert not _avisos(entorno, "Revisar venta registrada")
    aviso = _avisos(entorno, "Envío a domicilio cobrado")
    assert len(aviso) == 1
    assert "S/290" in aviso[0] and "S/20" in aviso[0] and "501" in aviso[0]
    # Ya había una venta en 24h → tampoco sale "Pago recibido sin venta"
    assert not _avisos(entorno, "Pago recibido sin venta")
    await reactivar_chat(tel)


# ── 3. Una venta normal con otro total sigue pidiendo revisión ──────────────

async def test_venta_normal_con_otro_total_sigue_pidiendo_revisar(entorno):
    tel = "51955559003@s.whatsapp.net"
    await _preparar(tel, ("assistant", COTI_ENVIO))
    await pausar_chat(tel)
    entorno["ultima"].return_value = {
        "id": 502, "total": 290, "cerrada_por": "bot",
        "registrada_en": _hace(1), "descripcion": "Pack Hogar, envío S/9 zona norte",
    }

    await main.webhook_handler(_request(_imagen_entrante(tel, "IMG-DOM-3")))

    entorno["registrar"].assert_not_awaited()
    assert _avisos(entorno, "Revisar venta registrada")
    assert not _avisos(entorno, "Envío a domicilio cobrado")
    await reactivar_chat(tel)


def test_marca_por_cotizar_tolera_mayusculas_y_tildes():
    assert main._es_venta_domicilio_por_cotizar("pack hogar, domicilio - envio por cotizar")
    assert main._es_venta_domicilio_por_cotizar(DESC_DOMICILIO)
    assert not main._es_venta_domicilio_por_cotizar("pack hogar, envío S/15 zona sur")
    assert not main._es_venta_domicilio_por_cotizar(None)
