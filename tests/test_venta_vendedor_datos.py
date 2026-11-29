# tests/test_venta_vendedor_datos.py — Ventas de vendedor con los datos del cliente
#
# Caso real: el vendedor cerró la venta, el comprobante llegó al grupo de
# pagos, pero la venta no entró a Supabase o tu sistema de ventas y quedó con el ID
# interno de WhatsApp (@lid) en vez del número. Además el cliente manda sus datos DESPUÉS
# de pagar y ese sistema no actualiza un pedido ya creado. Ahora la venta espera hasta 10 min los datos.

import asyncio
import pytest
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock
from fastapi import Request

import agent.main as main
from agent.memory import (
    inicializar_db, limpiar_historial, guardar_mensaje, pausar_chat, reactivar_chat,
    activar_bot_global, guardar_venta_vendedor_pendiente, obtener_venta_vendedor_chat,
)
from agent.ventas import normalizar_telefono_local, datos_completos, textos_del_cliente_desde

COTI = "[VENDEDOR 12/11/2026 11:58] Detalle de tu pedido:\n•⁠  ⁠01 Pack Hogar - S/ 99\n•⁠  ⁠Delivery - S/ 9\nTotal - S/ 108"
DATOS_CLIENTA = {
    "nombre": "Lucía Prueba", "telefono": "900000911", "documento": "10000001", "direccion": None,
    "zona": None, "correo": "cliente@example.com", "cumpleanos": "1984-09-10",
}
DATOS_COMPLETOS = {**DATOS_CLIENTA, "direccion": "Av. Central 123", "zona": "Centro"}


@pytest.fixture
async def entorno(monkeypatch):
    await inicializar_db()
    await activar_bot_global()
    for d in (main._salientes_humanos, main._difusiones_detectadas, main._bot_enviados,
              main._mensajes_procesados, main._ventas_recientes, main._comprobantes_reenviados):
        d.clear()
    monkeypatch.setattr(main, "VENTAS_VENDEDOR_HABILITADO", True)
    # Espera corta para el test (en producción: 600 s)
    monkeypatch.setattr(main, "VENTA_VENDEDOR_ESPERA_DATOS_SEGUNDOS", 1)
    monkeypatch.setattr(main, "VENTA_VENDEDOR_REVISION_SEGUNDOS", 0.05)
    monkeypatch.setattr(main, "VENTA_VENDEDOR_SILENCIO_SEGUNDOS", 0)
    fx = {
        "admins": AsyncMock(),
        "registrar": AsyncMock(return_value=True),
        "notificar": AsyncMock(),
        "extraer": AsyncMock(return_value=None),
        "upsert": AsyncMock(return_value=True),
    }
    monkeypatch.setattr(main, "_notificar_admins", fx["admins"])
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", AsyncMock(return_value=True))
    monkeypatch.setattr(main.proveedor, "enviar_imagen", AsyncMock(return_value=True))
    monkeypatch.setattr(main.proveedor, "_descargar_imagen_base64", AsyncMock(return_value=("B64", "image/jpeg")))
    monkeypatch.setattr(main, "verificar_comprobante", AsyncMock(return_value={"es_comprobante": True, "monto": 108.0}))
    monkeypatch.setattr(main, "_registrar_venta_supabase", fx["registrar"])
    monkeypatch.setattr(main, "_notificar_grupo_venta", fx["notificar"])
    monkeypatch.setattr(main, "_ultima_venta_supabase", AsyncMock(return_value=None))
    monkeypatch.setattr(main, "obtener_origen_chat", AsyncMock(return_value={}))
    monkeypatch.setattr(main, "_consultar_cliente_supabase", AsyncMock(return_value=None))
    monkeypatch.setattr(main, "_upsert_cliente_supabase", fx["upsert"])
    monkeypatch.setattr(main, "extraer_datos_cliente", fx["extraer"])
    monkeypatch.setattr(main, "resolver_lid_en_evolution", AsyncMock(return_value=None))
    monkeypatch.setattr(main, "_encolar_mensaje", MagicMock())
    yield fx
    for tarea in list(main._tareas_espera_datos.values()):
        tarea.cancel()
    main._tareas_espera_datos.clear()
    await activar_bot_global()


async def _preparar(tel, *mensajes):
    await reactivar_chat(tel)
    await limpiar_historial(tel)
    await main.descartar_venta_vendedor(tel)
    for role, contenido in mensajes:
        await guardar_mensaje(tel, role, contenido)


def _request(payload):
    req = MagicMock(spec=Request)
    req.json = AsyncMock(return_value=payload)
    req.headers = {}
    return req


def _entrante(tel, mid, mensaje):
    return {"event": "messages.upsert", "data": {
        "key": {"fromMe": False, "remoteJid": tel, "id": mid}, "pushName": "@luciaprueba", "message": mensaje,
    }}


async def _esperar_tarea(tel):
    tarea = main._tareas_espera_datos.get(tel)
    if tarea is not None:
        await asyncio.wait_for(tarea, timeout=5)


# ── Funciones puras ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("texto,esperado", [
    ("900000911", "51900000911"), ("900 000 911", "51900000911"), ("+51 900-000-911", "51900000911"),
    ("51900000911", "51900000911"), ("10000001", None), ("", None), (None, None),
])
def test_normalizar_telefono_local(texto, esperado):
    assert normalizar_telefono_local(texto) == esperado


def test_datos_completos():
    assert not datos_completos(None)
    assert not datos_completos(DATOS_CLIENTA)  # sin dirección
    assert datos_completos(DATOS_COMPLETOS)
    assert datos_completos({"nombre": "A", "documento": "1", "direccion": "x"})


def test_textos_del_cliente_desde_filtra_por_hora_y_rol():
    t0 = datetime(2026, 11, 12, 16, 0)
    historial = [
        {"role": "user", "content": "viejo", "timestamp": t0 - timedelta(minutes=5)},
        {"role": "assistant", "content": "[VENDEDOR] datos?", "timestamp": t0 + timedelta(minutes=1)},
        {"role": "user", "content": "Lucía", "timestamp": t0 + timedelta(minutes=2)},
    ]
    assert [t for _, t in textos_del_cliente_desde(historial, t0)] == ["Lucía"]


# ── Caso real de punta a punta (@lid) ───────────────────────────────────────

async def test_caso_lid_sin_numero_usa_el_numero_que_escribio(entorno):
    lid = "700000000000005@lid"
    await _preparar(lid, ("user", "Quiero el pack"), ("assistant", COTI))
    await pausar_chat(lid)
    entorno["extraer"].return_value = DATOS_CLIENTA

    # 1. Paga: el aviso al grupo sale al toque, la venta todavía NO se guarda
    await main.webhook_handler(_request(_entrante(lid, "IMG-G", {"imageMessage": {"mimetype": "image/jpeg"}})))
    entorno["notificar"].assert_awaited_once()
    entorno["registrar"].assert_not_awaited()
    assert (await obtener_venta_vendedor_chat(lid))["estado"] == "pendiente"

    # 2. Manda sus datos (sin dirección) → a los "10 min" se guarda con lo que hay
    await main.webhook_handler(_request(_entrante(
        lid, "TXT-G", {"conversation": "Lucía Prueba\n900000911\n10000001\ncliente@example.com\n10/09/1984"},
    )))
    await _esperar_tarea(lid)

    entorno["registrar"].assert_awaited_once()
    args, kwargs = entorno["registrar"].call_args
    assert args[0] == "51900000911@s.whatsapp.net"  # ya no el ID interno
    assert args[1:] == ("01 Pack Hogar - S/ 99", 108.0)
    assert kwargs["cerrada_por"] == "vendedor"
    assert kwargs["nombre"] == "Lucía Prueba"
    assert "DNI: 10000001" in kwargs["notas"]
    assert "Correo: cliente@example.com" in kwargs["notas"]
    assert "falta: dirección" in kwargs["notas"]
    entorno["notificar"].assert_awaited_once()  # no se anuncia dos veces
    assert (await obtener_venta_vendedor_chat(lid))["estado"] == "registrada"
    # perfil del cliente guardado bajo su número
    upsert = [c for c in entorno["upsert"].call_args_list if "nombre" in c.args[1]]
    assert upsert and upsert[0].args[0] == "51900000911@s.whatsapp.net"
    assert upsert[0].args[1]["documento"] == "10000001" and upsert[0].args[1]["email"] == "cliente@example.com"
    # sin falsa alarma de "pago sin venta"
    assert not [c for c in entorno["admins"].call_args_list if "Pago recibido sin venta" in c.args[0]]
    await reactivar_chat(lid)


async def test_datos_completos_se_guarda_sin_esperar_el_plazo(entorno, monkeypatch):
    monkeypatch.setattr(main, "VENTA_VENDEDOR_ESPERA_DATOS_SEGUNDOS", 60)
    tel = "51955560001@s.whatsapp.net"
    await _preparar(tel, ("assistant", COTI), ("user", "Lucía Prueba, 900000911, Av. Central 123 Centro"))
    entorno["extraer"].return_value = DATOS_COMPLETOS

    assert await main._detectar_cierre_vendedor(tel, "imagen", "B64", "image/jpeg", "IMG-C1")
    await _esperar_tarea(tel)  # termina mucho antes de 60 s

    kwargs = entorno["registrar"].call_args.kwargs
    assert entorno["registrar"].call_args.args[0] == tel  # número real del chat
    assert kwargs["direccion"] == "Av. Central 123" and kwargs["zona"] == "Centro"
    assert "falta" not in (kwargs["notas"] or "")
    assert "Teléfono de contacto: +51900000911" in kwargs["notas"]  # escribió otro número


async def test_sin_datos_a_los_10_min_se_guarda_con_nota(entorno):
    tel = "51955560002@s.whatsapp.net"
    await _preparar(tel, ("assistant", COTI))

    assert await main._detectar_cierre_vendedor(tel, "imagen", "B64", "image/jpeg", "IMG-P")
    await _esperar_tarea(tel)

    entorno["extraer"].assert_not_awaited()  # nada que leer → no se gasta Haiku
    kwargs = entorno["registrar"].call_args.kwargs
    assert "El cliente no entregó datos hasta 1 min después de la venta" in kwargs["notas"]


async def test_segunda_imagen_mientras_espera_y_despues_no_duplica(entorno):
    lid = "700000000000006@lid"
    await _preparar(lid, ("assistant", COTI))
    entorno["extraer"].return_value = DATOS_CLIENTA

    assert await main._detectar_cierre_vendedor(lid, "imagen", "B64", "image/jpeg", "IMG-D1")
    assert not await main._detectar_cierre_vendedor(lid, "imagen", "B64", "image/jpeg", "IMG-D2")
    await guardar_mensaje(lid, "user", "Lucía 900000911")
    await _esperar_tarea(lid)
    # Ya guardada con el número escrito (Supabase no la encuentra por el @lid)
    assert not await main._detectar_cierre_vendedor(lid, "imagen", "B64", "image/jpeg", "IMG-D3")
    entorno["registrar"].assert_awaited_once()
    entorno["notificar"].assert_awaited_once()


async def test_cotizacion_corregida_mientras_espera_actualiza_el_total(entorno):
    tel = "51955560003@s.whatsapp.net"
    await _preparar(tel, ("assistant", COTI))
    assert await main._detectar_cierre_vendedor(tel, "imagen", "B64", "image/jpeg", "IMG-E1")
    await guardar_mensaje(tel, "assistant", COTI.replace("Total - S/ 108", "Total - S/ 117"))
    assert not await main._detectar_cierre_vendedor(tel, "imagen", "B64", "image/jpeg", "IMG-E2")
    await _esperar_tarea(tel)
    assert entorno["registrar"].call_args.args[2] == 117.0


async def test_reinicio_retoma_la_venta_pendiente(entorno):
    tel = "51955560004@s.whatsapp.net"
    await _preparar(tel)
    await guardar_venta_vendedor_pendiente(tel, "01 Pack Hogar - S/ 99", 108.0, False, None, None)

    await main._retomar_ventas_pendientes()
    await _esperar_tarea(tel)

    entorno["registrar"].assert_awaited_once()
    assert (await obtener_venta_vendedor_chat(tel))["estado"] == "registrada"


async def test_si_el_insert_falla_se_puede_reintentar(entorno):
    tel = "51955560005@s.whatsapp.net"
    await _preparar(tel, ("assistant", COTI))
    entorno["registrar"].return_value = False

    assert await main._detectar_cierre_vendedor(tel, "imagen", "B64", "image/jpeg", "IMG-P")
    await _esperar_tarea(tel)
    assert await obtener_venta_vendedor_chat(tel) is None  # sin fila → otro comprobante reintenta
    assert [c for c in entorno["admins"].call_args_list if "No se pudo registrar una venta" in c.args[0]]


async def test_error_leyendo_datos_igual_guarda_la_venta(entorno):
    tel = "51955560006@s.whatsapp.net"
    await _preparar(tel, ("assistant", COTI), ("user", "Lucía"))
    entorno["extraer"].side_effect = RuntimeError("api caída")

    assert await main._detectar_cierre_vendedor(tel, "imagen", "B64", "image/jpeg", "IMG-P")
    await _esperar_tarea(tel)
    entorno["registrar"].assert_awaited_once()


def test_normalizar_telefono_otro_pais(negocio_test):
    # México: 52 + 10 dígitos, sin prefijo fijo
    negocio_test["telefono"] = {"codigo_pais": "52", "largo_nacional": 10, "prefijo_celular": ""}
    assert normalizar_telefono_local("55 1234 5678") == "525512345678"
    assert normalizar_telefono_local("+52 55 1234 5678") == "525512345678"
    assert normalizar_telefono_local("12345") is None
    # Sin sección telefono: no se adivina nada
    negocio_test.pop("telefono")
    assert normalizar_telefono_local("900000911") is None


async def test_cumpleanos_extraido_se_guarda_en_el_perfil(entorno):
    """El cumpleaños que manda el cliente tras pagar se guarda en su perfil (antes se perdía)."""
    tel = "51955560099@s.whatsapp.net"
    await _preparar(tel)
    await guardar_venta_vendedor_pendiente(tel, "01 Pack Hogar - S/ 99", 108.0, False, None, datetime.utcnow())

    assert await main._finalizar_venta_vendedor(tel, DATOS_COMPLETOS)

    perfiles = [c.args[1] for c in entorno["upsert"].call_args_list if "nombre" in c.args[1]]
    assert perfiles and perfiles[0]["cumpleanos"] == "1984-09-10"
    assert perfiles[0]["email"] == "cliente@example.com"
