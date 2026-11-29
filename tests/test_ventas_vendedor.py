# tests/test_ventas_vendedor.py — Ventas cerradas por vendedores humanos
#
# Caso real: el bot registraba solo sus propias ventas; los cierres que hacían
# los vendedores desde el teléfono no quedaban en `ventas`. Se prueba:
# 1. Lectura de la cotización del vendedor ("Detalle de tu pedido … Total - S/ X").
# 2. Quién cerró (bot o vendedor) y si el otro también atendió.
# 3. Registro al llegar la imagen del cliente (aunque el chat o el bot estén
#    pausados) o al escribir "PAGADO", sin duplicar y corrigiendo el total si
#    el vendedor revisa la cotización.

from datetime import datetime, timedelta, timezone
import pytest
from unittest.mock import AsyncMock, MagicMock
from fastapi import Request

import agent.main as main
from agent.ventas import (
    extraer_cotizacion, cotizacion_pagada, buscar_ultima_cotizacion, atencion_mixta,
)
from agent.memory import (
    inicializar_db, limpiar_historial, guardar_mensaje, pausar_chat, reactivar_chat,
    activar_bot_global, pausar_bot_global,
)

# Mensajes con el formato real de los vendedores (con los caracteres invisibles de WhatsApp)
COTI_DELIVERY = (
    "[VENDEDOR 15/10/2026 17:29] Detalle de tu pedido:\n"
    "•⁠  01 Pack Hogar - S/185\n"
    "•⁠  ⁠Delivery - S/ 15\n"
    "Total - S/ 200"
)
COTI_PAGADO = (
    "[VENDEDOR 15/10/2026 18:08] Excelente! \nDetalle de tu pedido:\n"
    "•⁠  02 Macetas grandes - S/189\n"
    "Total - S/ 189 - PAGADO\nNota: maceta 12 cm"
)
COTI_RESUMEN = (
    "[VENDEDOR 16/10/2026 10:02] Dale, sin el accesorio entonces 🌱\n\nResumen final:\n"
    "– Maceta mediana → S/99\n– Envío → S/9\nTotal → S/108\n\n"
    "¿Con qué prefieres pagar: transferencia o tarjeta? 💳"
)


# ── 1. Lectura de la cotización ─────────────────────────────────────────────

def test_cotizacion_con_delivery():
    assert extraer_cotizacion(COTI_DELIVERY) == ("01 Pack Hogar - S/185", 200.0)


def test_cotizacion_varios_productos_y_formato_resumen():
    assert extraer_cotizacion(COTI_RESUMEN) == ("Maceta mediana → S/99", 108.0)


def test_cotizacion_pagado():
    desc, total = extraer_cotizacion(COTI_PAGADO)
    assert (desc, total) == ("02 Macetas grandes - S/189", 189.0)
    assert cotizacion_pagada(COTI_PAGADO) is True
    assert cotizacion_pagada(COTI_DELIVERY) is False


@pytest.mark.parametrize("texto", [
    "[VENDEDOR 15/10/2026 17:15] Sí podemos enviarlo hoy mismo, te enviamos la cotización",
    "[VENDEDOR 15/10/2026 17:15] El total sería S/ 200",          # sin encabezado
    "[VENDEDOR 15/10/2026 17:15] Detalle de tu pedido: lo vemos",  # sin total
    "",
])
def test_no_es_cotizacion(texto):
    assert extraer_cotizacion(texto) is None


def test_total_con_miles_y_decimales():
    assert extraer_cotizacion("Detalle de tu pedido:\n• 10 unidades\nTotal: S/. 1,200.50")[1] == 1200.50
    assert extraer_cotizacion("Detalle de tu pedido:\n• 1 unidad\nTotal - S/ 99,90")[1] == 99.90


# ── 2. Búsqueda y clasificación ─────────────────────────────────────────────

AHORA = datetime(2026, 10, 15, 23, 0)


def _m(role, content, minutos_antes):
    return {"role": role, "content": content, "timestamp": AHORA - timedelta(minutes=minutos_antes)}


def test_toma_la_ultima_cotizacion_revisada():
    hist = [
        _m("assistant", COTI_DELIVERY.replace("Total - S/ 200", "Total - S/ 225"), 30),
        _m("assistant", COTI_DELIVERY, 20),
        _m("user", "📷 [El cliente envió una imagen]", 5),
    ]
    assert buscar_ultima_cotizacion(hist, AHORA)["total"] == 200.0


def test_cotizacion_vencida_no_cuenta():
    hist = [_m("assistant", COTI_DELIVERY, 60 * 49)]
    assert buscar_ultima_cotizacion(hist, AHORA, ventana_horas=48) is None


def test_cliente_escribiendo_formato_de_vendedor_no_cuenta():
    hist = [_m("user", COTI_DELIVERY, 5)]
    assert buscar_ultima_cotizacion(hist, AHORA) is None


def test_atencion_mixta():
    solo_vendedor = [_m("user", "hola", 30), _m("assistant", COTI_DELIVERY, 20)]
    con_agente = [_m("assistant", "¡Hola! Soy Asistente 🌱", 40)] + solo_vendedor
    con_campana = [_m("assistant", "[CAMPAÑA 14/10/2026] Promo de temporada", 40)] + solo_vendedor
    assert atencion_mixta(solo_vendedor, "vendedor", AHORA) is False
    assert atencion_mixta(con_campana, "vendedor", AHORA) is False
    assert atencion_mixta(con_agente, "vendedor", AHORA) is True
    assert atencion_mixta([_m("assistant", "¡Hola! Soy Asistente 🌱", 40)], "bot", AHORA) is False
    assert atencion_mixta(con_agente, "bot", AHORA) is True
    # El agente habló hace 3 días: no cuenta
    viejo = [_m("assistant", "¡Hola! Soy Asistente 🌱", 60 * 72)] + solo_vendedor
    assert atencion_mixta(viejo, "vendedor", AHORA) is False


# Formatos reales de octubre que la primera versión no leía
@pytest.mark.parametrize("texto, total", [
    ("Total: S/319", 319.0),
    ("– Total: S/204", 204.0),
    ("💰 Total a pagar: S/ 280.00", 280.0),
    ("Total → *S/285*", 285.0),
    ("Total - S/ 2,558", 2558.0),
    ("•\u2060  \u2060Total a pagar - S/ 30", 30.0),
    ("Tarjeta: https://link.mercadopago.com.pe/x — coloca S/204 (el total de tu pedido)", 204.0),
    ("– *Total productos: S/381*\n– Envío: S/9\nTotal: S/390", 390.0),
])
def test_formatos_reales_de_total(texto, total):
    assert extraer_cotizacion("[VENDEDOR 15/10/2026 17:15] " + texto)[1] == total


def test_linea_del_total_no_entra_en_la_descripcion():
    texto = "[VENDEDOR 15/10/2026 17:15] – 1 Maceta mediana - S/99\n– Envío: S/9\n– Total: S/108"
    assert extraer_cotizacion(texto) == ("1 Maceta mediana - S/99", 108.0)


def test_mensaje_del_link_usa_total_nuevo_y_producto_de_la_cotizacion():
    hist = [
        _m("assistant", COTI_DELIVERY, 10),
        _m("assistant", "[VENDEDOR 15/10/2026 17:40] Tarjeta: coloca S/190 (el total de tu pedido)", 5),
    ]
    coti = buscar_ultima_cotizacion(hist, AHORA)
    assert coti["total"] == 190.0
    assert coti["descripcion"] == "01 Pack Hogar - S/185"


# ── 3. Webhook end-to-end ───────────────────────────────────────────────────

@pytest.fixture
async def entorno(monkeypatch):
    await inicializar_db()
    await activar_bot_global()
    for d in (main._salientes_humanos, main._difusiones_detectadas, main._bot_enviados,
              main._mensajes_procesados, main._ventas_recientes):
        d.clear()
    monkeypatch.setattr(main, "_notificar_admins", AsyncMock())
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", AsyncMock(return_value=True))
    monkeypatch.setattr(main.proveedor, "_descargar_imagen_base64", AsyncMock(return_value=None))
    monkeypatch.setattr(main, "_encolar_mensaje", MagicMock())  # el agente no responde en el test
    monkeypatch.setattr(main, "VENTAS_VENDEDOR_HABILITADO", True)
    fx = {
        "registrar": AsyncMock(return_value=True),
        "notificar": AsyncMock(),
        "ultima": AsyncMock(return_value=None),
        "origen": AsyncMock(return_value={"origen": "ctwa_ad", "origen_ad_id": "1202", "origen_ad_titulo": "Promo"}),
    }
    monkeypatch.setattr(main, "_registrar_venta_supabase", fx["registrar"])
    monkeypatch.setattr(main, "_notificar_grupo_venta", fx["notificar"])
    monkeypatch.setattr(main, "_ultima_venta_supabase", fx["ultima"])
    fx["admins"] = main._notificar_admins
    monkeypatch.setattr(main, "obtener_origen_chat", fx["origen"])
    monkeypatch.setattr(main, "_consultar_cliente_supabase", AsyncMock(return_value={"nombre": "Kelly"}))
    monkeypatch.setattr(main, "_upsert_cliente_supabase", AsyncMock(return_value=True))
    fx["verificar"] = AsyncMock(return_value={"es_comprobante": True, "monto": None})
    monkeypatch.setattr(main, "verificar_comprobante", fx["verificar"])
    yield fx
    await activar_bot_global()


def _request(payload: dict):
    req = MagicMock(spec=Request)
    req.json = AsyncMock(return_value=payload)
    req.headers = {}
    return req


def _evento(telefono, mensaje, mid, propio):
    return {"event": "send.message" if propio else "messages.upsert",
            "data": {"key": {"fromMe": propio, "remoteJid": telefono, "id": mid}, "message": mensaje}}


IMAGEN = {"imageMessage": {"mimetype": "image/jpeg"}}


def _hace(horas: float) -> str:
    """registrada_en como lo devuelve Supabase (ISO con zona)."""
    return (datetime.now(timezone.utc) - timedelta(hours=horas)).isoformat()


async def _preparar(tel, *mensajes):
    await reactivar_chat(tel)
    await limpiar_historial(tel)
    await main.descartar_venta_vendedor(tel)  # la tabla de ventas de vendedor persiste entre corridas
    for role, contenido in mensajes:
        await guardar_mensaje(tel, role, contenido)


async def test_imagen_tras_cotizacion_en_chat_pausado_registra_venta_de_vendedor(entorno):
    tel = "51955550001@s.whatsapp.net"
    await _preparar(tel, ("user", "Te pago"), ("assistant", COTI_DELIVERY))
    await pausar_chat(tel)
    await main.webhook_handler(_request(_evento(tel, IMAGEN, "IMG-1", propio=False)))

    entorno["registrar"].assert_awaited_once()
    args, kwargs = entorno["registrar"].call_args
    assert args[1:] == ("01 Pack Hogar - S/185", 200.0)
    assert kwargs["cerrada_por"] == "vendedor"
    assert kwargs["origen"]["origen"] == "ctwa_ad"
    assert kwargs["nombre"] == "Kelly"
    entorno["notificar"].assert_awaited_once()
    assert entorno["notificar"].call_args.args[3] == "vendedor"
    await reactivar_chat(tel)


async def test_imagen_con_bot_pausado_global_tambien_registra(entorno):
    tel = "51955550002@s.whatsapp.net"
    await _preparar(tel, ("assistant", "¡Hola! Soy Asistente 🌱"), ("assistant", COTI_DELIVERY))
    await pausar_bot_global()
    await main.webhook_handler(_request(_evento(tel, IMAGEN, "IMG-2", propio=False)))
    kwargs = entorno["registrar"].call_args.kwargs
    assert kwargs["cerrada_por"] == "vendedor"
    assert kwargs["atencion_mixta"] is True


async def test_imagen_sin_cotizacion_no_registra(entorno):
    tel = "51955550003@s.whatsapp.net"
    await _preparar(tel, ("user", "¿tienen latas así?"))
    await main.webhook_handler(_request(_evento(tel, IMAGEN, "IMG-3", propio=False)))
    entorno["registrar"].assert_not_awaited()


async def test_texto_del_cliente_tras_cotizacion_no_registra(entorno):
    tel = "51955550004@s.whatsapp.net"
    await _preparar(tel, ("assistant", COTI_DELIVERY))
    await pausar_chat(tel)
    await main.webhook_handler(_request(_evento(tel, {"conversation": "lo pienso"}, "TXT-4", propio=False)))
    entorno["registrar"].assert_not_awaited()
    await reactivar_chat(tel)


async def test_vendedor_escribe_pagado_registra(entorno):
    tel = "51955550005@s.whatsapp.net"
    await _preparar(tel, ("user", "listo, ya pagué"))
    texto = COTI_PAGADO.split("] ", 1)[1]  # lo que tipea el vendedor, sin la marca
    await main.webhook_handler(_request(_evento(tel, {"conversation": texto}, "PAG-5", propio=True)))
    entorno["registrar"].assert_awaited_once()
    assert entorno["registrar"].call_args.args[2] == 189.0


async def test_cotizacion_sin_pagado_no_registra_sola(entorno):
    tel = "51955550006@s.whatsapp.net"
    await _preparar(tel)
    texto = COTI_DELIVERY.split("] ", 1)[1]
    await main.webhook_handler(_request(_evento(tel, {"conversation": texto}, "COT-6", propio=True)))
    entorno["registrar"].assert_not_awaited()


async def test_segunda_imagen_no_duplica(entorno):
    tel = "51955550007@s.whatsapp.net"
    await _preparar(tel, ("assistant", COTI_DELIVERY))
    await pausar_chat(tel)
    await main.webhook_handler(_request(_evento(tel, IMAGEN, "IMG-7a", propio=False)))
    entorno["ultima"].return_value = {"id": 9, "total": 200, "cerrada_por": "vendedor", "registrada_en": _hace(1)}
    await main.webhook_handler(_request(_evento(tel, IMAGEN, "IMG-7b", propio=False)))
    entorno["registrar"].assert_awaited_once()
    entorno["admins"].assert_not_awaited()
    await reactivar_chat(tel)


async def test_cotizacion_revisada_tras_registrar_avisa_para_corregir(entorno):
    tel = "51955550008@s.whatsapp.net"
    await _preparar(tel, ("assistant", COTI_DELIVERY.replace("Total - S/ 200", "Total - S/ 180")))
    entorno["ultima"].return_value = {"id": 9, "total": 200, "cerrada_por": "vendedor", "registrada_en": _hace(1)}
    await main.webhook_handler(_request(_evento(tel, IMAGEN, "IMG-8", propio=False)))
    entorno["registrar"].assert_not_awaited()
    entorno["admins"].assert_awaited_once()
    assert "S/200 → nueva cotización: S/180" in entorno["admins"].call_args.args[0]


async def test_venta_previa_del_bot_no_se_duplica_y_avisa_si_cambio_el_total(entorno):
    tel = "51955550009@s.whatsapp.net"
    await _preparar(tel, ("assistant", COTI_DELIVERY))
    entorno["ultima"].return_value = {"id": 9, "total": 150, "cerrada_por": "bot", "registrada_en": _hace(1)}
    await main.webhook_handler(_request(_evento(tel, IMAGEN, "IMG-9", propio=False)))
    entorno["registrar"].assert_not_awaited()
    entorno["admins"].assert_awaited_once()


async def test_interruptor_apagado(entorno, monkeypatch):
    monkeypatch.setattr(main, "VENTAS_VENDEDOR_HABILITADO", False)
    tel = "51955550010@s.whatsapp.net"
    await _preparar(tel, ("assistant", COTI_DELIVERY))
    await main.webhook_handler(_request(_evento(tel, IMAGEN, "IMG-10", propio=False)))
    entorno["registrar"].assert_not_awaited()


async def test_error_en_deteccion_no_rompe_el_webhook(entorno, monkeypatch):
    monkeypatch.setattr(main, "obtener_historial", AsyncMock(side_effect=RuntimeError("db caída")))
    tel = "51955550011@s.whatsapp.net"
    r = await main.webhook_handler(_request(_evento(tel, IMAGEN, "IMG-11", propio=False)))
    assert r == {"status": "ok"}


# ── Venta del agente: lleva cerrada_por ─────────────────────────────────────

@pytest.mark.parametrize("previo, mixta", [
    (("user", "quiero una maceta"), False),
    (("assistant", "[VENDEDOR 15/10/2026 17:00] te paso el link"), True),
])
async def test_tag_venta_del_agente_lleva_cerrada_por(entorno, monkeypatch, previo, mixta):
    tel = "51955550012@s.whatsapp.net"
    await _preparar(tel, previo)
    monkeypatch.setattr(main, "generar_respuesta", AsyncMock(
        return_value="¡Listo, pedido confirmado! 🙌 [VENTA: 1 Maceta mediana | S/110]"))
    await main._procesar_mensaje_cliente(tel, "ya pagué")
    args, kwargs = entorno["registrar"].call_args
    assert args[1:] == ("1 Maceta mediana", 110.0)
    assert kwargs["cerrada_por"] == "bot"
    assert kwargs["atencion_mixta"] is mixta
    assert entorno["notificar"].call_args.args[3] == "bot"


# ── Insert con columnas de atribución: reintento si la tabla no las tiene ──

async def test_insert_reintenta_sin_columnas_nuevas(monkeypatch):
    llamadas = []

    class Resp:
        def __init__(self, code):
            self.status_code, self.text = code, "x"

    async def post(url, json=None, headers=None):
        llamadas.append(dict(json))
        return Resp(400 if len(llamadas) == 1 else 201)

    cliente = MagicMock(post=post)
    monkeypatch.setattr(main, "get_http_client", lambda: cliente)
    monkeypatch.setattr(main, "SUPABASE_URL", "https://x.supabase.co")
    monkeypatch.setattr(main, "SUPABASE_KEY", "k")
    ok = await main._registrar_venta_supabase(
        "51911@s.whatsapp.net", "1 maceta", 99.0, cerrada_por="vendedor",
        origen={"origen": "ctwa_ad", "origen_ad_id": None},
    )
    assert ok is True
    assert llamadas[0]["cerrada_por"] == "vendedor" and llamadas[0]["origen"] == "ctwa_ad"
    assert "origen_ad_id" not in llamadas[0]
    assert "cerrada_por" not in llamadas[1] and "origen" not in llamadas[1]


# ── Misma cotización usada dos veces ───────────────────────────────────────

def test_misma_venta():
    ahora = datetime.utcnow()
    coti_hace_30h = ahora - timedelta(hours=30)
    # registrada hace 26h, DESPUÉS de la cotización → misma venta
    assert main._es_misma_venta({"registrada_en": _hace(26)}, coti_hace_30h, ahora) is True
    # registrada hace 40h, ANTES de una cotización nueva de hace 30h → venta nueva
    assert main._es_misma_venta({"registrada_en": _hace(40)}, coti_hace_30h, ahora) is False
    # registrada hace 2h, antes de una cotización revisada hace 1h → misma venta
    assert main._es_misma_venta({"registrada_en": _hace(2)}, ahora - timedelta(hours=1), ahora) is True
    assert main._es_misma_venta({"registrada_en": None}, coti_hace_30h, ahora) is True


async def test_imagen_al_dia_siguiente_con_la_misma_cotizacion_no_duplica(entorno):
    tel = "51955550013@s.whatsapp.net"
    await _preparar(tel, ("assistant", COTI_DELIVERY))
    entorno["ultima"].return_value = {"id": 9, "total": 200, "cerrada_por": "vendedor", "registrada_en": _hace(0.01)}
    await main.webhook_handler(_request(_evento(tel, IMAGEN, "IMG-13", propio=False)))
    entorno["registrar"].assert_not_awaited()
    entorno["admins"].assert_not_awaited()


async def test_cotizacion_nueva_despues_de_venta_vieja_registra(entorno):
    tel = "51955550014@s.whatsapp.net"
    await _preparar(tel, ("assistant", COTI_DELIVERY))
    entorno["ultima"].return_value = {"id": 9, "total": 200, "cerrada_por": "vendedor", "registrada_en": _hace(40)}
    await main.webhook_handler(_request(_evento(tel, IMAGEN, "IMG-14", propio=False)))
    entorno["registrar"].assert_awaited_once()


# ── Verificación del comprobante con visión ─────────────────────────────────

async def _imagen_tras_cotizacion(entorno, monkeypatch, tel, mid, verificacion, descarga=("b64", "image/jpeg")):
    await _preparar(tel, ("assistant", COTI_DELIVERY))
    await pausar_chat(tel)
    entorno["verificar"].return_value = verificacion
    monkeypatch.setattr(main.proveedor, "_descargar_imagen_base64", AsyncMock(return_value=descarga))
    await main.webhook_handler(_request(_evento(tel, IMAGEN, mid, False)))


async def test_imagen_que_no_es_comprobante_no_registra(entorno, monkeypatch):
    tel = "51955550030@s.whatsapp.net"
    await _imagen_tras_cotizacion(entorno, monkeypatch, tel, "NC1", {"es_comprobante": False, "monto": None})
    entorno["verificar"].assert_awaited_once()
    entorno["registrar"].assert_not_awaited()


async def test_foto_primero_y_comprobante_despues_registra_una_vez(entorno, monkeypatch):
    tel = "51955550031@s.whatsapp.net"
    await _imagen_tras_cotizacion(entorno, monkeypatch, tel, "NC2", {"es_comprobante": False, "monto": None})
    entorno["verificar"].return_value = {"es_comprobante": True, "monto": 200.0}
    await main.webhook_handler(_request(_evento(tel, IMAGEN, "NC3", False)))
    assert entorno["registrar"].await_count == 1
    assert not entorno["registrar"].call_args.kwargs.get("notas")


async def test_monto_distinto_registra_con_nota_y_avisa(entorno, monkeypatch):
    tel = "51955550032@s.whatsapp.net"
    await _imagen_tras_cotizacion(entorno, monkeypatch, tel, "NC4", {"es_comprobante": True, "monto": 100.0})
    kwargs = entorno["registrar"].call_args.kwargs
    assert entorno["registrar"].call_args.args[2] == 200.0
    assert "S/100" in kwargs["notas"]
    assert "S/100" in entorno["admins"].call_args.args[0]


@pytest.mark.parametrize("verificacion, descarga", [
    (None, ("b64", "image/jpeg")),      # falló la API
    ({"es_comprobante": True, "monto": None}, None),  # falló la descarga
])
async def test_sin_verificacion_registra_con_nota(entorno, monkeypatch, verificacion, descarga):
    tel = "51955550033@s.whatsapp.net"
    await _imagen_tras_cotizacion(entorno, monkeypatch, tel, f"NC5{bool(descarga)}", verificacion, descarga)
    assert "no verificado" in entorno["registrar"].call_args.kwargs["notas"].lower()


async def test_si_el_insert_falla_no_notifica_venta_y_permite_reintento(entorno, monkeypatch):
    tel = "51955550034@s.whatsapp.net"
    entorno["registrar"].return_value = False
    await _imagen_tras_cotizacion(entorno, monkeypatch, tel, "NC6", {"es_comprobante": True, "monto": 200.0})
    entorno["notificar"].assert_not_awaited()
    assert "51955550034" not in main._ventas_recientes
    assert "no se pudo" in entorno["admins"].call_args.args[0].lower()


# ── Otra moneda (business.yaml → moneda.simbolo) ────────────────────────────

@pytest.mark.parametrize("simbolo, texto, total", [
    ("$", "Total: $ 1,250.50", 1250.50),
    ("$", "💰 Total a pagar - $320", 320.0),
    ("€", "Total → 45,90 €\nTotal: € 45,90", 45.90),
    ("COP $", "Total: COP $ 120000", 120000.0),
])
def test_total_con_otro_simbolo(negocio_test, simbolo, texto, total):
    negocio_test["moneda"]["simbolo"] = simbolo
    assert extraer_cotizacion("[VENDEDOR 15/10/2026 17:15] " + texto)[1] == total


def test_otro_simbolo_no_confunde_soles(negocio_test):
    negocio_test["moneda"]["simbolo"] = "$"
    assert extraer_cotizacion("[VENDEDOR 15/10/2026 17:15] Total: S/ 200") is None


@pytest.mark.parametrize("tag, total", [
    ("[VENTA: 2x Pack Hogar | S/290]", "290"),
    ("[VENTA: 2x Pack Hogar | S/. 1,290.50]", "1,290.50"),
    ("[VENTA: 2x Pack Hogar | $ 85]", "85"),
    ("[VENTA: 2x Pack Hogar | 85]", "85"),
])
def test_tag_venta_acepta_cualquier_simbolo(tag, total):
    descripcion, t, limpia = main._extraer_tag_venta(f"¡Listo! {tag} Gracias")
    assert (descripcion, t) == ("2x Pack Hogar", total)
    assert limpia == "¡Listo! Gracias"
