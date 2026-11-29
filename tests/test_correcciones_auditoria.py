# tests/test_correcciones_auditoria.py — Correcciones de la auditoría de código
#
# Cubre: upsert de clientes con on_conflict=telefono, token del webhook,
# prompts.yaml inválido (se conserva la versión anterior), ADMIN_NUMBERS vacío,
# seguimientos con el bot pausado globalmente, monto en el caption del grupo de
# pagos, aviso de envío por cotizar, IP del login de /asesor, datos opcionales
# del cliente configurables (cliente.pedir_*), ventana del seguimiento en el
# prompt e idioma de transcripción configurable.

import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from sqlalchemy import delete
from starlette.requests import Request

import agent.main as main
import agent.brain as brain
import agent.asesor as asesor
import agent.transcripcion as transcripcion
from agent.brain import TZ_NEGOCIO
from agent.memory import (
    inicializar_db, async_session, Mensaje, SeguimientoAbandono,
    pausar_bot_global, activar_bot_global,
)


def _request(query: str = "", headers: dict | None = None, client=("10.0.0.5", 1234)) -> Request:
    """Request real de Starlette (con query string, cabeceras e IP de conexión)."""
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/webhook",
        "query_string": query.encode(),
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        "client": client,
    }
    return Request(scope)


# ── 1. Upsert de clientes: on_conflict=telefono ─────────────────────────────

async def test_upsert_cliente_usa_on_conflict_telefono(monkeypatch):
    monkeypatch.setattr(main, "SUPABASE_URL", "https://supabase.test")
    monkeypatch.setattr(main, "SUPABASE_KEY", "clave-test")
    cliente_http = MagicMock()
    cliente_http.post = AsyncMock(return_value=MagicMock(status_code=201, text=""))
    monkeypatch.setattr(main, "get_http_client", lambda: cliente_http)

    ok = await main._upsert_cliente_supabase("51900000001@s.whatsapp.net", {"nombre": "Ana"})

    assert ok
    kwargs = cliente_http.post.call_args.kwargs
    assert kwargs["params"] == {"on_conflict": "telefono"}
    assert "merge-duplicates" in kwargs["headers"]["Prefer"]
    assert kwargs["json"] == {"nombre": "Ana", "telefono": "51900000001"}


# ── 2. Token del webhook ─────────────────────────────────────────────────────

def test_webhook_sin_token_configurado_no_exige_nada(monkeypatch):
    monkeypatch.setattr(main, "WEBHOOK_TOKEN", "")
    main._verificar_token_webhook(_request())  # no lanza


def test_webhook_token_en_query_param(monkeypatch):
    monkeypatch.setattr(main, "WEBHOOK_TOKEN", "secreto-123")
    main._verificar_token_webhook(_request("token=secreto-123"))


def test_webhook_token_en_cabecera(monkeypatch):
    monkeypatch.setattr(main, "WEBHOOK_TOKEN", "secreto-123")
    main._verificar_token_webhook(_request(headers={"X-Webhook-Token": "secreto-123"}))


def test_webhook_sin_token_responde_401(monkeypatch):
    monkeypatch.setattr(main, "WEBHOOK_TOKEN", "secreto-123")
    with pytest.raises(HTTPException) as e:
        main._verificar_token_webhook(_request())
    assert e.value.status_code == 401


def test_webhook_token_incorrecto_responde_403(monkeypatch):
    monkeypatch.setattr(main, "WEBHOOK_TOKEN", "secreto-123")
    with pytest.raises(HTTPException) as e:
        main._verificar_token_webhook(_request("token=otro"))
    assert e.value.status_code == 403


async def test_webhook_handler_rechaza_sin_token_y_no_procesa(monkeypatch):
    """El chequeo corre ANTES de leer el payload: no se procesa nada."""
    monkeypatch.setattr(main, "WEBHOOK_TOKEN", "secreto-123")
    parsear = AsyncMock(return_value=[])
    monkeypatch.setattr(main.proveedor, "parsear_webhook", parsear)
    with pytest.raises(HTTPException) as e:
        await main.webhook_handler(_request("token=malo"))
    assert e.value.status_code == 403
    parsear.assert_not_awaited()


async def test_webhook_handler_con_token_correcto_procesa(monkeypatch):
    monkeypatch.setattr(main, "WEBHOOK_TOKEN", "secreto-123")
    parsear = AsyncMock(return_value=[])
    monkeypatch.setattr(main.proveedor, "parsear_webhook", parsear)
    await main.webhook_handler(_request("token=secreto-123"))
    parsear.assert_awaited_once()


# ── 3. prompts.yaml inválido: se conserva la última versión válida ──────────

@pytest.fixture
def prompts_tmp(monkeypatch, tmp_path):
    ruta = tmp_path / "prompts.yaml"
    monkeypatch.setattr(brain, "RUTA_PROMPTS", str(ruta))
    monkeypatch.setattr(brain, "_config_cache", {})
    monkeypatch.setattr(brain, "_cache_timestamp", 0.0)
    return ruta


def test_prompts_yaml_roto_conserva_la_version_anterior(prompts_tmp, monkeypatch, caplog):
    prompts_tmp.write_text("system_prompt: Hola, soy el guion bueno\n", encoding="utf-8")
    assert brain.cargar_system_prompt() == "Hola, soy el guion bueno"

    # Alguien edita y rompe el YAML; vence la caché
    prompts_tmp.write_text("system_prompt: [sin cerrar\n  - : :\n", encoding="utf-8")
    monkeypatch.setattr(brain, "_cache_timestamp", 0.0)
    with caplog.at_level(logging.ERROR, logger="agente_ventas"):
        assert brain.cargar_system_prompt() == "Hola, soy el guion bueno"
    assert "prompts.yaml inválido, se mantiene la versión anterior" in caplog.text


def test_prompts_yaml_roto_sin_version_previa_usa_defaults(prompts_tmp, caplog):
    prompts_tmp.write_text("system_prompt: [sin cerrar\n", encoding="utf-8")
    with caplog.at_level(logging.ERROR, logger="agente_ventas"):
        prompt = brain.cargar_system_prompt()
    assert "asistente de ventas" in prompt  # texto por defecto
    assert "prompts.yaml inválido" in caplog.text


# ── 4. ADMIN_NUMBERS vacío cae a NUMERO_VENDEDOR ─────────────────────────────

def test_admin_numbers_vacio_usa_numero_vendedor(monkeypatch):
    monkeypatch.setattr(main, "NUMERO_VENDEDOR", "51900000777")
    monkeypatch.setenv("ADMIN_NUMBERS", "")
    assert main._leer_admin_numbers() == {"51900000777"}
    monkeypatch.delenv("ADMIN_NUMBERS")
    assert main._leer_admin_numbers() == {"51900000777"}
    monkeypatch.setenv("ADMIN_NUMBERS", "51911, 51922")
    assert main._leer_admin_numbers() == {"51911", "51922"}


# ── 5. Seguimientos con el bot pausado globalmente ───────────────────────────

async def test_seguimiento_no_se_envia_con_bot_pausado_global(monkeypatch):
    await inicializar_db()
    async with async_session() as session:
        await session.execute(delete(Mensaje))
        await session.execute(delete(SeguimientoAbandono))
        await session.commit()
    ahora_local = datetime(2026, 8, 10, 14, 0, 0, tzinfo=TZ_NEGOCIO)
    ahora_utc = ahora_local.astimezone(timezone.utc).replace(tzinfo=None)
    telefono = "51900000890@s.whatsapp.net"
    async with async_session() as session:
        session.add(Mensaje(telefono=telefono, role="user", content="quiero 2 macetas",
                            timestamp=ahora_utc - timedelta(minutes=90)))
        await session.commit()

    monkeypatch.setattr(main, "_tiene_venta_reciente_supabase", AsyncMock(return_value=False))
    generar = AsyncMock(return_value="¡Hola! ¿Te ayudo con tu pedido?")
    monkeypatch.setattr(main, "generar_mensaje_seguimiento", generar)
    enviar = AsyncMock(return_value=True)
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", enviar)
    monkeypatch.setattr(main, "_notificar_admins", AsyncMock())

    await pausar_bot_global()
    try:
        await main._revisar_conversaciones_abandonadas(ahora_local=ahora_local)
        enviar.assert_not_awaited()
        generar.assert_not_awaited()
    finally:
        await activar_bot_global()

    # Con el bot activo, el mismo candidato sí recibe el seguimiento
    await main._revisar_conversaciones_abandonadas(ahora_local=ahora_local)
    enviar.assert_awaited_once()
    async with async_session() as session:
        await session.execute(delete(Mensaje))
        await session.execute(delete(SeguimientoAbandono))
        await session.commit()


# ── 6. Monto leído en el caption del grupo de pagos ──────────────────────────

@pytest.fixture
def grupo_pagos(monkeypatch):
    monkeypatch.setattr(main, "GRUPO_PAGOS_ID", "120363000000000001@g.us")
    main._comprobantes_reenviados.clear()
    enviar_img = AsyncMock(return_value=True)
    monkeypatch.setattr(main.proveedor, "enviar_imagen", enviar_img)
    yield enviar_img
    main._comprobantes_reenviados.clear()


async def test_caption_incluye_monto_leido(grupo_pagos):
    await main._reenviar_comprobante(
        "51900000501@s.whatsapp.net", "B64", "image/jpeg", "IMG-MONTO-1", "Ana", monto=189.5,
    )
    caption = grupo_pagos.call_args.kwargs["caption"]
    assert "💵 Monto leído: S/189.5" in caption


async def test_caption_usa_monto_de_la_verificacion_en_cache(grupo_pagos):
    main._verificaciones_imagen["IMG-MONTO-2"] = (9e18, {"es_comprobante": True, "monto": 108.0})
    await main._reenviar_comprobante("51900000502@s.whatsapp.net", "B64", "image/jpeg", "IMG-MONTO-2", "Ana")
    assert "💵 Monto leído: S/108" in grupo_pagos.call_args.kwargs["caption"]


async def test_caption_sin_monto_conocido_no_lo_menciona(grupo_pagos):
    await main._reenviar_comprobante("51900000503@s.whatsapp.net", "B64", "image/jpeg", "IMG-MONTO-3", "Ana")
    assert "Monto" not in grupo_pagos.call_args.kwargs["caption"]


# ── 7. Aviso de envío por cotizar en el grupo de ventas ──────────────────────

@pytest.fixture
def grupo_ventas(monkeypatch):
    monkeypatch.setattr(main, "GRUPO_VENTAS_ID", "120363000000000002@g.us")
    enviar = AsyncMock(return_value=True)
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", enviar)
    return enviar


async def test_venta_con_envio_por_cotizar_avisa_en_el_grupo(grupo_ventas):
    await main._notificar_grupo_venta("51900000601@s.whatsapp.net", "2 macetas — ENVÍO POR COTIZAR", "120")
    texto = grupo_ventas.call_args.args[1]
    assert "⚠️ Falta cotizar el envío: súmalo cuando el asesor lo cotice" in texto


async def test_venta_normal_no_trae_aviso_de_envio(grupo_ventas):
    await main._notificar_grupo_venta("51900000602@s.whatsapp.net", "2 macetas + delivery", "135")
    assert "Falta cotizar el envío" not in grupo_ventas.call_args.args[1]


# ── 8. IP del login de /asesor: último valor de X-Forwarded-For ──────────────

def test_ip_asesor_usa_el_ultimo_valor_de_x_forwarded_for():
    # El primero lo puede inventar el cliente; el último lo agrega Traefik
    req = _request(headers={"X-Forwarded-For": "1.2.3.4, 203.0.113.9"})
    assert asesor._ip(req) == "203.0.113.9"


def test_ip_asesor_sin_cabecera_usa_la_ip_de_conexion():
    assert asesor._ip(_request(client=("198.51.100.7", 5555))) == "198.51.100.7"


def test_ip_asesor_falsificar_el_primer_valor_no_cambia_la_ip():
    a = asesor._ip(_request(headers={"X-Forwarded-For": "9.9.9.1, 203.0.113.9"}))
    b = asesor._ip(_request(headers={"X-Forwarded-For": "9.9.9.2, 203.0.113.9"}))
    assert a == b == "203.0.113.9"


# ── 9. Datos opcionales del cliente configurables (cliente.pedir_*) ──────────

PERFIL_SIN_OPCIONALES = {"nombre": "Ana", "documento": "1", "direccion": "Calle 1"}


def test_contexto_cliente_por_defecto_pide_todo(negocio_test):
    texto = brain.construir_contexto_cliente(PERFIL_SIN_OPCIONALES)
    assert "Es un dato obligatorio, no opcional" in texto
    assert "por los cambios recientes de WhatsApp" in texto
    assert "No tenemos su correo registrado" in texto
    assert "No tenemos su fecha de cumpleaños" in texto


def test_contexto_cliente_sin_pedir_celular_ni_cumpleanos(negocio_test):
    negocio_test["cliente"]["pedir_celular_contacto"] = False
    negocio_test["cliente"]["pedir_cumpleanos"] = False
    texto = brain.construir_contexto_cliente(PERFIL_SIN_OPCIONALES)
    assert "celular de contacto" not in texto
    assert "cambios recientes de WhatsApp" not in texto
    assert "cumpleaños" not in texto
    assert "No tenemos su correo registrado" in texto  # pedir_email sigue en true


def test_contexto_cliente_sin_pedir_email(negocio_test):
    negocio_test["cliente"]["pedir_email"] = False
    texto = brain.construir_contexto_cliente(PERFIL_SIN_OPCIONALES)
    assert "correo" not in texto
    assert "Es un dato obligatorio, no opcional" in texto


# ── 10. Ventana del seguimiento en el prompt ─────────────────────────────────

def test_directiva_seguimiento_usa_la_ventana_configurada(monkeypatch):
    assert "Han pasado entre 1 y 2 horas" in brain._directiva_seguimiento()
    monkeypatch.setattr(brain, "SEGUIMIENTO_MIN_MINUTOS", 30)
    monkeypatch.setattr(brain, "SEGUIMIENTO_MAX_MINUTOS", 90)
    assert "Han pasado entre 30 y 90 minutos" in brain._directiva_seguimiento()
    monkeypatch.setattr(brain, "SEGUIMIENTO_MIN_MINUTOS", 120)
    monkeypatch.setattr(brain, "SEGUIMIENTO_MAX_MINUTOS", 240)
    assert "Han pasado entre 2 y 4 horas" in brain._directiva_seguimiento()


# ── 11. Idioma de la transcripción ───────────────────────────────────────────

def test_transcripcion_idioma_por_defecto_y_configurable(monkeypatch):
    monkeypatch.setattr(transcripcion, "TRANSCRIPCION_IDIOMA", "es")
    assert transcripcion._datos_formulario()["language"] == "es"
    monkeypatch.setattr(transcripcion, "TRANSCRIPCION_IDIOMA", "pt")
    assert transcripcion._datos_formulario()["language"] == "pt"


def test_transcripcion_idioma_vacio_no_envia_el_campo(monkeypatch):
    monkeypatch.setattr(transcripcion, "TRANSCRIPCION_IDIOMA", "")
    datos = transcripcion._datos_formulario()
    assert "language" not in datos
    assert datos["model"] == transcripcion.TRANSCRIPCION_MODELO
