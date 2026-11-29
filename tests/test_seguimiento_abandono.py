# tests/test_seguimiento_abandono.py — Seguimiento automático a conversaciones sin cerrar
#
# Cubre: cálculo de la ventana horaria (silencio 23:00-08:00, catch-up matutino),
# la query de candidatos, el tope de 24h, y el filtrado completo en
# _revisar_conversaciones_abandonadas (bloqueados/admin, chats pausados/transferidos,
# ventas recientes, no reenviar sin actividad nueva, mensaje generado dinámicamente).
#
# IMPORTANTE sobre el tiempo en estos tests: todo se ancla a una fecha/hora
# SINTÉTICA fija (_AHORA_LOCAL_BASE), nunca al reloj real. Si mezclas una
# referencia sintética (para calcular la ventana) con timestamps basados en
# datetime.utcnow() real (para insertar mensajes), los rangos no coinciden y
# los tests quedan intermitentes según a qué hora real se ejecuten.

from datetime import datetime, timedelta, timezone
import pytest
from sqlalchemy import delete, update
from unittest.mock import AsyncMock, MagicMock
from fastapi import Request

import agent.main as main
from agent.brain import TZ_NEGOCIO
from agent.providers.base import MensajeEntrante
from agent.memory import (
    inicializar_db, limpiar_historial, obtener_historial,
    obtener_conversaciones_inactivas, registrar_seguimiento_abandono,
    obtener_ultimo_seguimiento, obtener_registro_seguimiento, contar_seguimientos_ultimas_24h,
    pausar_chat, reactivar_chat, verificar_pausa,
    async_session, Mensaje, SeguimientoAbandono, EstadoChat,
)

# Fecha/hora local sintética y fija — nunca depende de a qué hora real corran
# los tests. 14:00 es "mediodía seguro": nunca cae en silencio (23-8) ni en
# catch-up (8-12).
_AHORA_LOCAL_BASE = datetime(2026, 8, 10, 14, 0, 0, tzinfo=TZ_NEGOCIO)


def _utc_de(ahora_local: datetime) -> datetime:
    """Convierte un datetime con zona horaria local al naive-UTC que usa Mensaje.timestamp."""
    return ahora_local.astimezone(timezone.utc).replace(tzinfo=None)


@pytest.fixture(autouse=True)
async def setup_db():
    """
    _revisar_conversaciones_abandonadas() procesa TODA la tabla mensajes, no solo
    el teléfono de un test — así que hay que partir de una tabla vacía en cada
    test para que candidatos de pruebas anteriores no se cuelen y contaminen los
    asserts de otras (ej. inflando el conteo de envíos).
    """
    await inicializar_db()
    async with async_session() as session:
        await session.execute(delete(Mensaje))
        await session.execute(delete(SeguimientoAbandono))
        await session.commit()
    yield


async def _insertar_mensaje(telefono: str, role: str, content: str, hace_minutos: float, ahora_utc: datetime):
    """
    Inserta un mensaje con timestamp = ahora_utc - hace_minutos. `ahora_utc` debe
    ser la MISMA referencia (convertida con _utc_de) que se le pase como
    `ahora_local` a _revisar_conversaciones_abandonadas en el mismo test —
    si no, los rangos de tiempo no calzan.
    """
    async with async_session() as session:
        session.add(Mensaje(
            telefono=telefono,
            role=role,
            content=content,
            timestamp=ahora_utc - timedelta(minutes=hace_minutos),
        ))
        await session.commit()


async def _limpiar_seguimiento(telefono: str):
    async with async_session() as session:
        registro = await session.get(SeguimientoAbandono, telefono)
        if registro:
            await session.delete(registro)
            await session.commit()


# ── Cálculo de la ventana horaria (agent/main.py, función pura) ──────────────

def test_ventana_silencio_nocturno_retorna_none():
    for hora in (23, 0, 3, 7):
        ahora = _AHORA_LOCAL_BASE.replace(hour=hora)
        assert main._calcular_ventana_seguimiento(ahora) is None, f"hora {hora}:00 debería ser silencio"


def test_ventana_horario_normal_no_es_silencio():
    for hora in (8, 12, 18, 22):
        ahora = _AHORA_LOCAL_BASE.replace(hour=hora)
        assert main._calcular_ventana_seguimiento(ahora) is not None, f"hora {hora}:00 no debería ser silencio"


def test_ventana_normal_usa_60_120_min():
    ahora = _AHORA_LOCAL_BASE
    desde, hasta = main._calcular_ventana_seguimiento(ahora)
    ahora_utc = _utc_de(ahora)
    assert hasta == ahora_utc - timedelta(minutes=main.SEGUIMIENTO_MIN_MINUTOS)
    assert desde == ahora_utc - timedelta(minutes=main.SEGUIMIENTO_MAX_MINUTOS)


def test_ventana_catchup_matutino_retrocede_hasta_inicio_del_silencio():
    """Entre las 8 y las 12, el límite inferior debe llegar hasta las 23:00 de
    ayer — para no perder a quien quedó inactivo durante toda la noche."""
    ahora = _AHORA_LOCAL_BASE.replace(hour=9, minute=30)
    desde, hasta = main._calcular_ventana_seguimiento(ahora)

    inicio_silencio_esperado = _utc_de(_AHORA_LOCAL_BASE.replace(hour=23, minute=0) - timedelta(days=1))
    assert desde == inicio_silencio_esperado
    assert hasta == _utc_de(ahora) - timedelta(minutes=main.SEGUIMIENTO_MIN_MINUTOS)


# ── Query de candidatos (agent/memory.py) ────────────────────────────────────

async def test_conversaciones_inactivas_filtra_por_rango():
    ahora_utc = _utc_de(_AHORA_LOCAL_BASE)
    reciente = "51900000201@s.whatsapp.net"   # 30 min — demasiado nuevo
    en_ventana = "51900000202@s.whatsapp.net"  # 90 min — dentro de 60-120
    vieja = "51900000203@s.whatsapp.net"       # 150 min — demasiado vieja
    for tel in (reciente, en_ventana, vieja):
        await limpiar_historial(tel)

    await _insertar_mensaje(reciente, "user", "hola", 30, ahora_utc)
    await _insertar_mensaje(en_ventana, "user", "hola", 90, ahora_utc)
    await _insertar_mensaje(vieja, "user", "hola", 150, ahora_utc)

    candidatos = await obtener_conversaciones_inactivas(ahora_utc - timedelta(minutes=120), ahora_utc - timedelta(minutes=60))
    telefonos = {c["telefono"] for c in candidatos}

    assert en_ventana in telefonos
    assert reciente not in telefonos
    assert vieja not in telefonos


async def test_conversaciones_inactivas_usa_el_ultimo_mensaje():
    """Si hay un mensaje viejo Y uno reciente del mismo número, cuenta el más reciente."""
    ahora_utc = _utc_de(_AHORA_LOCAL_BASE)
    telefono = "51900000204@s.whatsapp.net"
    await limpiar_historial(telefono)

    await _insertar_mensaje(telefono, "user", "primer mensaje", 150, ahora_utc)  # fuera de rango
    await _insertar_mensaje(telefono, "assistant", "respuesta", 90, ahora_utc)   # dentro de rango

    candidatos = await obtener_conversaciones_inactivas(ahora_utc - timedelta(minutes=120), ahora_utc - timedelta(minutes=60))
    telefonos = {c["telefono"] for c in candidatos}
    assert telefono in telefonos


# ── Registro y tope de seguimientos (agent/memory.py) ────────────────────────

async def test_registrar_y_obtener_ultimo_seguimiento():
    telefono = "51900000205@s.whatsapp.net"
    await _limpiar_seguimiento(telefono)

    assert await obtener_ultimo_seguimiento(telefono) is None
    await registrar_seguimiento_abandono(telefono)
    ultimo = await obtener_ultimo_seguimiento(telefono)
    assert ultimo is not None
    assert (datetime.utcnow() - ultimo).total_seconds() < 5


async def test_contar_seguimientos_ultimas_24h_excluye_los_viejos():
    tel_reciente_1 = "51900000206@s.whatsapp.net"
    tel_reciente_2 = "51900000207@s.whatsapp.net"
    tel_viejo = "51900000208@s.whatsapp.net"
    for tel in (tel_reciente_1, tel_reciente_2, tel_viejo):
        await _limpiar_seguimiento(tel)

    await registrar_seguimiento_abandono(tel_reciente_1)
    await registrar_seguimiento_abandono(tel_reciente_2)
    async with async_session() as session:
        session.add(SeguimientoAbandono(telefono=tel_viejo, enviado_en=datetime.utcnow() - timedelta(hours=25), origen="bot"))
        await session.commit()

    total = await contar_seguimientos_ultimas_24h()
    assert total == 2


async def test_registrar_seguimiento_abandono_por_defecto_es_origen_bot():
    telefono = "51900000230@s.whatsapp.net"
    await _limpiar_seguimiento(telefono)

    await registrar_seguimiento_abandono(telefono)

    async with async_session() as session:
        registro = await session.get(SeguimientoAbandono, telefono)
        assert registro.origen == "bot"


async def test_registrar_seguimiento_abandono_acepta_origen_vendedor():
    telefono = "51900000231@s.whatsapp.net"
    await _limpiar_seguimiento(telefono)

    await registrar_seguimiento_abandono(telefono, origen="vendedor")

    async with async_session() as session:
        registro = await session.get(SeguimientoAbandono, telefono)
        assert registro.origen == "vendedor"


async def test_obtener_registro_seguimiento_expone_origen():
    telefono = "51900000235@s.whatsapp.net"
    await _limpiar_seguimiento(telefono)

    assert await obtener_registro_seguimiento(telefono) is None

    await registrar_seguimiento_abandono(telefono, origen="vendedor")
    registro = await obtener_registro_seguimiento(telefono)
    assert registro is not None
    assert registro.origen == "vendedor"
    assert registro.telefono == telefono


async def test_contar_seguimientos_ultimas_24h_excluye_los_de_vendedor():
    """
    El silencio por mensaje de vendedor (webhook_handler, rama es_propio) no
    debe contar contra el tope de 24h de envíos AUTOMÁTICOS — solo los
    seguimientos realmente enviados por el bot (origen='bot').
    """
    tel_bot = "51900000232@s.whatsapp.net"
    tel_vendedor_1 = "51900000233@s.whatsapp.net"
    tel_vendedor_2 = "51900000234@s.whatsapp.net"
    for tel in (tel_bot, tel_vendedor_1, tel_vendedor_2):
        await _limpiar_seguimiento(tel)

    await registrar_seguimiento_abandono(tel_bot, origen="bot")
    await registrar_seguimiento_abandono(tel_vendedor_1, origen="vendedor")
    await registrar_seguimiento_abandono(tel_vendedor_2, origen="vendedor")

    total = await contar_seguimientos_ultimas_24h()
    assert total == 1


# ── Filtrado completo en _revisar_conversaciones_abandonadas (agent/main.py) ─

MENSAJE_GENERADO = "¡Hola! 👋 Vi que no pudimos cerrar tu pedido, ¿te ayudo con algo? Sin apuro 😊"


def _preparar_mocks(monkeypatch, venta_reciente=False, enviar_ok=True, mensaje=MENSAJE_GENERADO):
    monkeypatch.setattr(main, "_tiene_venta_reciente_supabase", AsyncMock(return_value=venta_reciente))
    monkeypatch.setattr(main, "generar_mensaje_seguimiento", AsyncMock(return_value=mensaje))
    mock_enviar = AsyncMock(return_value=enviar_ok)
    monkeypatch.setattr(main.proveedor, "enviar_mensaje", mock_enviar)
    monkeypatch.setattr(main, "_notificar_admins", AsyncMock())
    return mock_enviar


async def test_revisar_envia_mensaje_generado_a_candidato_elegible(monkeypatch):
    ahora_utc = _utc_de(_AHORA_LOCAL_BASE)
    telefono = "51900000210@s.whatsapp.net"
    await limpiar_historial(telefono)
    await _limpiar_seguimiento(telefono)
    await _insertar_mensaje(telefono, "user", "quiero 2 macetas", 90, ahora_utc)

    mock_enviar = _preparar_mocks(monkeypatch)

    await main._revisar_conversaciones_abandonadas(ahora_local=_AHORA_LOCAL_BASE)

    mock_enviar.assert_awaited_once_with(telefono, MENSAJE_GENERADO)
    assert await obtener_ultimo_seguimiento(telefono) is not None
    # Nota: no verificamos que sea hist[-1] — el mensaje del cliente tiene
    # timestamp sintético (fecha de prueba fija) mientras que guardar_mensaje()
    # usa datetime.utcnow() real, así que el orden cronológico entre ambos es
    # un artefacto del arnés de pruebas, no algo que importe verificar aquí.
    hist = await obtener_historial(telefono)
    assert MENSAJE_GENERADO in [m["content"] for m in hist]


async def test_revisar_no_envia_nada_en_horario_de_silencio(monkeypatch):
    ahora_local = _AHORA_LOCAL_BASE.replace(hour=2)  # 2 AM — silencio
    ahora_utc = _utc_de(ahora_local)
    telefono = "51900000216@s.whatsapp.net"
    await limpiar_historial(telefono)
    await _limpiar_seguimiento(telefono)
    await _insertar_mensaje(telefono, "user", "quiero 2 macetas", 90, ahora_utc)

    mock_enviar = _preparar_mocks(monkeypatch)

    await main._revisar_conversaciones_abandonadas(ahora_local=ahora_local)

    mock_enviar.assert_not_awaited()


async def test_revisar_catchup_matutino_alcanza_a_quien_quedo_inactivo_de_noche(monkeypatch):
    """A las 9 AM, alguien que escribió a la 1 AM (8 horas atrás, fuera de la
    ventana normal de 120 min) SÍ debe recibir el seguimiento gracias al catch-up."""
    ahora_local = _AHORA_LOCAL_BASE.replace(hour=9, minute=0)
    ahora_utc = _utc_de(ahora_local)
    telefono = "51900000217@s.whatsapp.net"
    await limpiar_historial(telefono)
    await _limpiar_seguimiento(telefono)
    await _insertar_mensaje(telefono, "user", "buenas noches, quiero una planta", 8 * 60, ahora_utc)  # hace 8 horas

    mock_enviar = _preparar_mocks(monkeypatch)

    await main._revisar_conversaciones_abandonadas(ahora_local=ahora_local)

    mock_enviar.assert_awaited_once_with(telefono, MENSAJE_GENERADO)


async def test_revisar_omite_si_no_se_pudo_generar_mensaje(monkeypatch):
    """Si Claude falla al generar el seguimiento, se omite el envío ese ciclo
    (no se usa ningún mensaje genérico de respaldo)."""
    ahora_utc = _utc_de(_AHORA_LOCAL_BASE)
    telefono = "51900000218@s.whatsapp.net"
    await limpiar_historial(telefono)
    await _limpiar_seguimiento(telefono)
    await _insertar_mensaje(telefono, "user", "quiero 2 macetas", 90, ahora_utc)

    mock_enviar = _preparar_mocks(monkeypatch, mensaje=None)

    await main._revisar_conversaciones_abandonadas(ahora_local=_AHORA_LOCAL_BASE)

    mock_enviar.assert_not_awaited()
    assert await obtener_ultimo_seguimiento(telefono) is None  # puede reintentarse el próximo ciclo


async def test_revisar_omite_si_ya_compro(monkeypatch):
    ahora_utc = _utc_de(_AHORA_LOCAL_BASE)
    telefono = "51900000211@s.whatsapp.net"
    await limpiar_historial(telefono)
    await _limpiar_seguimiento(telefono)
    await _insertar_mensaje(telefono, "user", "quiero 2 macetas", 90, ahora_utc)

    mock_enviar = _preparar_mocks(monkeypatch, venta_reciente=True)

    await main._revisar_conversaciones_abandonadas(ahora_local=_AHORA_LOCAL_BASE)

    mock_enviar.assert_not_awaited()


async def test_revisar_omite_chat_pausado_o_transferido(monkeypatch):
    ahora_utc = _utc_de(_AHORA_LOCAL_BASE)
    telefono = "51900000212@s.whatsapp.net"
    await limpiar_historial(telefono)
    await _limpiar_seguimiento(telefono)
    await _insertar_mensaje(telefono, "user", "quiero 2 macetas", 90, ahora_utc)
    await pausar_chat(telefono)  # simula transferencia/handoff activo

    mock_enviar = _preparar_mocks(monkeypatch)

    await main._revisar_conversaciones_abandonadas(ahora_local=_AHORA_LOCAL_BASE)

    mock_enviar.assert_not_awaited()
    await reactivar_chat(telefono)


async def test_revisar_omite_numero_bloqueado(monkeypatch):
    ahora_utc = _utc_de(_AHORA_LOCAL_BASE)
    telefono = "51900000213@s.whatsapp.net"
    numero = main._normalizar_numero(telefono)
    await limpiar_historial(telefono)
    await _limpiar_seguimiento(telefono)
    await _insertar_mensaje(telefono, "user", "quiero 2 macetas", 90, ahora_utc)

    monkeypatch.setattr(main, "BLOCKED_NUMBERS", main.BLOCKED_NUMBERS | {numero})
    mock_enviar = _preparar_mocks(monkeypatch)

    await main._revisar_conversaciones_abandonadas(ahora_local=_AHORA_LOCAL_BASE)

    mock_enviar.assert_not_awaited()


async def test_revisar_no_reenvia_sin_actividad_nueva(monkeypatch):
    """
    Si pasan varios ciclos y el propio mensaje de seguimiento del bot vuelve a
    caer dentro de la ventana de 60-120 min (porque nadie escribió nada nuevo),
    el guard debe evitar re-enviarlo — si no, el bot se "auto-nudgearía" cada
    vez que su propio mensaje anterior envejece lo suficiente.
    """
    ahora_utc = _utc_de(_AHORA_LOCAL_BASE)
    telefono = "51900000214@s.whatsapp.net"
    await limpiar_historial(telefono)
    await _limpiar_seguimiento(telefono)
    await _insertar_mensaje(telefono, "user", "quiero 2 macetas", 90, ahora_utc)

    mock_enviar = _preparar_mocks(monkeypatch)

    await main._revisar_conversaciones_abandonadas(ahora_local=_AHORA_LOCAL_BASE)
    assert mock_enviar.await_count == 1

    # El primer envío guardó la respuesta del bot en `mensajes` con timestamp
    # datetime.utcnow() REAL (no sintético — así lo hace guardar_mensaje en
    # producción). Para simular que además pasó tiempo hasta caer de nuevo en
    # la ventana, retrocedemos TODOS los mensajes previos de este teléfono
    # (incluida esa respuesta) y el seguimiento a 90 min antes de la referencia
    # sintética, y verificamos que la SEGUNDA pasada (misma ahora_local) no reenvía.
    hace_90_min = ahora_utc - timedelta(minutes=90)
    async with async_session() as session:
        await session.execute(update(Mensaje).where(Mensaje.telefono == telefono).values(timestamp=hace_90_min))
        registro = await session.get(SeguimientoAbandono, telefono)
        registro.enviado_en = hace_90_min
        await session.commit()

    await main._revisar_conversaciones_abandonadas(ahora_local=_AHORA_LOCAL_BASE)
    assert mock_enviar.await_count == 1


async def test_revisar_reenvia_si_el_cliente_escribio_de_nuevo(monkeypatch):
    """Si el cliente vuelve a escribir después del seguimiento y de nuevo queda
    inactivo, sí es candidato otra vez."""
    ahora_utc = _utc_de(_AHORA_LOCAL_BASE)
    telefono = "51900000215@s.whatsapp.net"
    await limpiar_historial(telefono)
    await _limpiar_seguimiento(telefono)
    await _insertar_mensaje(telefono, "user", "quiero 2 macetas", 90, ahora_utc)

    mock_enviar = _preparar_mocks(monkeypatch)
    await main._revisar_conversaciones_abandonadas(ahora_local=_AHORA_LOCAL_BASE)
    assert mock_enviar.await_count == 1

    # El primer envío guardó la respuesta del bot en `mensajes` con timestamp
    # "ahora real" — eso la vuelve el mensaje más reciente de la conversación.
    # Retrocedemos TODOS los mensajes previos (incluida esa respuesta) y el
    # seguimiento a 200 min antes de la referencia, y luego insertamos el
    # mensaje nuevo del cliente a 90 min antes — así sí queda como el más reciente.
    hace_200_min = ahora_utc - timedelta(minutes=200)
    async with async_session() as session:
        await session.execute(update(Mensaje).where(Mensaje.telefono == telefono).values(timestamp=hace_200_min))
        registro = await session.get(SeguimientoAbandono, telefono)
        registro.enviado_en = hace_200_min
        await session.commit()

    # El cliente responde después del seguimiento, y vuelve a quedar inactivo 90 min
    await _insertar_mensaje(telefono, "user", "perdón, sigo aquí", 90, ahora_utc)

    await main._revisar_conversaciones_abandonadas(ahora_local=_AHORA_LOCAL_BASE)
    assert mock_enviar.await_count == 2


async def test_revisar_respeta_tope_24h(monkeypatch):
    ahora_utc = _utc_de(_AHORA_LOCAL_BASE)
    telefonos = [f"519000002{i}0@s.whatsapp.net" for i in range(3)]
    for tel in telefonos:
        await limpiar_historial(tel)
        await _limpiar_seguimiento(tel)
        await _insertar_mensaje(tel, "user", "quiero una planta", 90, ahora_utc)

    monkeypatch.setattr(main, "SEGUIMIENTO_TOPE_24H", 0)
    mock_enviar = _preparar_mocks(monkeypatch)

    await main._revisar_conversaciones_abandonadas(ahora_local=_AHORA_LOCAL_BASE)

    mock_enviar.assert_not_awaited()


def test_tope_24h_por_defecto_es_100():
    """
    Sube de 8 a 100/24h — el valor de 8 era demasiado conservador: el propio
    guard de vendedor (registrar_seguimiento_abandono con origen='vendedor')
    estaba consumiendo ese tope sin que el bot mandara nada, así que en la
    práctica el piloto casi nunca llegaba a mandar sus propios 8. Con el fix
    de origen separado, el tope ahora sí refleja solo envíos reales del bot.
    El default es 100/24h (suficiente muestra sin saturar) — sigue siendo ajustable vía env var sin redeploy.
    """
    assert main.SEGUIMIENTO_TOPE_24H == 100


async def test_venta_cerrada_por_vendedor_no_reabre_con_gracias_del_cliente(monkeypatch):
    """
    Caso real: un vendedor cierra la venta y coordina la
    entrega (mensaje real, silencia con origen='vendedor'). Más tarde el
    cliente agradece la entrega y el agente responde automáticamente ese
    "gracias" con un cierre normal — ese mensaje del BOT se vuelve el más
    reciente de la conversación, pero NO debe reabrir la elegibilidad dentro
    de la ventana fija de silencio por vendedor (72h por defecto), aunque sea
    más nuevo que el registro de silencio.
    """
    ahora_utc = _utc_de(_AHORA_LOCAL_BASE)
    telefono = "51900000236@s.whatsapp.net"
    await limpiar_historial(telefono)
    await _limpiar_seguimiento(telefono)

    # El vendedor coordinó la entrega hace 10 horas (bien dentro de la ventana de 72h)
    async with async_session() as session:
        session.add(SeguimientoAbandono(
            telefono=telefono, enviado_en=ahora_utc - timedelta(hours=10), origen="vendedor",
        ))
        await session.commit()

    # El cliente agradece y el agente le responde automáticamente — ese mensaje
    # queda como el más reciente de la conversación, hace 90 min (en ventana)
    await _insertar_mensaje(telefono, "user", "Muchas gracias", 91, ahora_utc)
    await _insertar_mensaje(telefono, "assistant", "¡De nada! Espero que lo disfrutes 🌱", 90, ahora_utc)

    mock_enviar = _preparar_mocks(monkeypatch)
    await main._revisar_conversaciones_abandonadas(ahora_local=_AHORA_LOCAL_BASE)

    mock_enviar.assert_not_awaited()


async def test_silencio_por_vendedor_expira_pasadas_72h(monkeypatch):
    """Pasada la ventana fija de silencio por vendedor, la conversación vuelve
    a ser elegible si hay actividad nueva sin cerrar."""
    ahora_utc = _utc_de(_AHORA_LOCAL_BASE)
    telefono = "51900000237@s.whatsapp.net"
    await limpiar_historial(telefono)
    await _limpiar_seguimiento(telefono)

    # El vendedor escribió hace 73 horas — ya pasó la ventana de 72h
    async with async_session() as session:
        session.add(SeguimientoAbandono(
            telefono=telefono, enviado_en=ahora_utc - timedelta(hours=73), origen="vendedor",
        ))
        await session.commit()

    await _insertar_mensaje(telefono, "user", "quiero otra maceta", 90, ahora_utc)

    mock_enviar = _preparar_mocks(monkeypatch)
    await main._revisar_conversaciones_abandonadas(ahora_local=_AHORA_LOCAL_BASE)

    mock_enviar.assert_awaited_once_with(telefono, MENSAJE_GENERADO)


async def test_mensajes_de_vendedor_a_muchos_clientes_no_agotan_el_tope_real(monkeypatch):
    """
    Caso que causó el bug original: un vendedor coordinando entregas le
    escribe a más clientes que el tope diario en un rato. Antes, cada uno de
    esos mensajes contaba contra SEGUIMIENTO_TOPE_24H y el ciclo automático se
    auto-bloqueaba ("tope alcanzado") aunque el bot no hubiera mandado nada.
    Con origen separado, un candidato real del ciclo automático sí debe poder
    recibir su seguimiento después.
    """
    ahora_utc = _utc_de(_AHORA_LOCAL_BASE)

    # El vendedor le escribe a más clientes que el tope configurado (5)
    monkeypatch.setattr(main, "SEGUIMIENTO_TOPE_24H", 5)
    for i in range(8):
        telefono = f"5190000024{i}@s.whatsapp.net"
        await limpiar_historial(telefono)
        await _limpiar_seguimiento(telefono)
        msg = MensajeEntrante(
            telefono=telefono,
            texto="Hola! tu pedido sale hoy en la tarde",
            mensaje_id=f"MSG-VENDEDOR-BURST-{i}",
            es_propio=True,
        )
        await _simular_webhook_con_mensaje(msg, monkeypatch)

    # El tope "real" (solo bot) sigue en 0 — nada de esto fue un envío automático
    assert await contar_seguimientos_ultimas_24h() == 0

    # Un candidato real del ciclo automático sí debe recibir su seguimiento
    candidato = "51900000250@s.whatsapp.net"
    await limpiar_historial(candidato)
    await _limpiar_seguimiento(candidato)
    await _insertar_mensaje(candidato, "user", "quiero 1 maceta", 90, ahora_utc)

    mock_enviar = _preparar_mocks(monkeypatch)
    await main._revisar_conversaciones_abandonadas(ahora_local=_AHORA_LOCAL_BASE)

    mock_enviar.assert_awaited_once_with(candidato, MENSAJE_GENERADO)


# ── generar_mensaje_seguimiento (agent/brain.py) ─────────────────────────────

class _FakeUsage:
    input_tokens = 100
    output_tokens = 20


class _FakeBlock:
    def __init__(self, text):
        self.type = "text"  # extraer_texto() solo toma bloques de tipo 'text' (desde Sonnet 5)
        self.text = text


class _FakeResponse:
    def __init__(self, text):
        self.content = [_FakeBlock(text)]
        self.usage = _FakeUsage()


async def test_generar_mensaje_seguimiento_sin_historial_no_llama_api(monkeypatch):
    import agent.brain as brain
    mock_create = AsyncMock()
    monkeypatch.setattr(brain.client.messages, "create", mock_create)

    resultado = await brain.generar_mensaje_seguimiento([])

    assert resultado is None
    mock_create.assert_not_awaited()


async def test_generar_mensaje_seguimiento_usa_historial_y_directiva(monkeypatch):
    import agent.brain as brain
    mock_create = AsyncMock(return_value=_FakeResponse("¡Hola! ¿Seguimos con tu pedido?"))
    monkeypatch.setattr(brain.client.messages, "create", mock_create)

    historial = [
        {"role": "user", "content": "quiero 2 macetas"},
        {"role": "assistant", "content": "¡Perfecto! ¿Cuáles orígenes?"},
    ]
    resultado = await brain.generar_mensaje_seguimiento(historial)

    assert resultado == "¡Hola! ¿Seguimos con tu pedido?"
    mock_create.assert_awaited_once()
    kwargs = mock_create.call_args.kwargs
    mensajes_enviados = kwargs["messages"]
    # El historial original va primero, tal cual
    assert mensajes_enviados[0] == historial[0]
    assert mensajes_enviados[1] == historial[1]
    # La directiva interna va al final, como mensaje "user" adicional
    assert mensajes_enviados[-1]["role"] == "user"
    assert "Instrucción interna" in mensajes_enviados[-1]["content"]
    assert "NO es un mensaje del cliente" in mensajes_enviados[-1]["content"]


async def test_generar_mensaje_seguimiento_retorna_none_si_claude_dice_no_aplica(monkeypatch):
    """
    Segunda red de seguridad (caso real): si el historial ya
    muestra la conversación resuelta (venta entregada, cliente agradeció),
    Claude debe poder señalar explícitamente que no corresponde seguimiento
    en vez de inventar un pendiente que ya no existe.
    """
    import agent.brain as brain
    mock_create = AsyncMock(return_value=_FakeResponse("NO_APLICA"))
    monkeypatch.setattr(brain.client.messages, "create", mock_create)

    historial = [
        {"role": "assistant", "content": "Adjuntamos el voucher de entrega"},
        {"role": "user", "content": "Muchas gracias"},
        {"role": "assistant", "content": "¡De nada! Espero que lo disfrutes 🌱"},
    ]
    resultado = await brain.generar_mensaje_seguimiento(historial)

    assert resultado is None


async def test_generar_mensaje_seguimiento_retorna_none_si_falla_la_api(monkeypatch):
    import agent.brain as brain
    mock_create = AsyncMock(side_effect=Exception("boom"))
    monkeypatch.setattr(brain.client.messages, "create", mock_create)

    resultado = await brain.generar_mensaje_seguimiento([{"role": "user", "content": "hola"}])

    assert resultado is None


# ── Mensaje real de vendedor silencia el auto-seguimiento (webhook_handler) ──

async def _simular_webhook_con_mensaje(msg: MensajeEntrante, monkeypatch):
    monkeypatch.setattr(main.proveedor, "parsear_webhook", AsyncMock(return_value=[msg]))
    request = MagicMock(spec=Request)
    await main.webhook_handler(request)


async def test_webhook_mensaje_vendedor_registra_seguimiento(monkeypatch):
    """
    Un mensaje saliente real de un vendedor (ej. coordinando la entrega, sin 👀)
    debe silenciar el auto-seguimiento de esa conversación — ver el guard en
    main.py justo después de guardar_mensaje() en la rama es_propio.
    """
    telefono = "51900000219@s.whatsapp.net"
    await limpiar_historial(telefono)
    await _limpiar_seguimiento(telefono)

    msg = MensajeEntrante(
        telefono=telefono,
        texto="Hola! tu pedido sale hoy en la tarde, cualquier cosa me avisas",
        mensaje_id="MSG-VENDEDOR-1",
        es_propio=True,
    )
    await _simular_webhook_con_mensaje(msg, monkeypatch)

    assert await obtener_ultimo_seguimiento(telefono) is not None


async def test_webhook_eco_de_bot_no_registra_seguimiento(monkeypatch):
    """El eco SEND_MESSAGE de una respuesta que el agente ya guardó NO debe
    activar el guard — solo un mensaje REAL de un vendedor humano lo activa."""
    telefono = "51900000220@s.whatsapp.net"
    await limpiar_historial(telefono)
    await _limpiar_seguimiento(telefono)

    texto = "¡Hola! Soy Asistente, del equipo de Tienda de Prueba 🌱"
    main._registrar_envio_bot(telefono, texto)  # simula que el agente ya lo envió

    msg = MensajeEntrante(telefono=telefono, texto=texto, mensaje_id="MSG-ECO-1", es_propio=True)
    await _simular_webhook_con_mensaje(msg, monkeypatch)

    assert await obtener_ultimo_seguimiento(telefono) is None


async def test_webhook_mensaje_vendedor_pausa_el_bot_sin_necesitar_ojo(monkeypatch):
    """
    Regla de operación: cualquier mensaje normal del vendedor (sin 👀) debe pausar
    al agente también, no solo silenciar el auto-seguimiento — para que el bot
    no le responda al cliente en paralelo mientras el vendedor gestiona algo.
    """
    telefono = "51900000222@s.whatsapp.net"
    await limpiar_historial(telefono)
    await _limpiar_seguimiento(telefono)
    await reactivar_chat(telefono)  # asegurar que arranca sin pausa

    assert await verificar_pausa(telefono) == EstadoChat.ACTIVO

    msg = MensajeEntrante(
        telefono=telefono,
        texto="Hola! te confirmo que hoy despachamos tu pedido",
        mensaje_id="MSG-VENDEDOR-AUTOPAUSA-1",
        es_propio=True,
    )
    await _simular_webhook_con_mensaje(msg, monkeypatch)

    assert await verificar_pausa(telefono) == EstadoChat.PAUSADO


async def test_webhook_eco_de_bot_no_pausa_el_bot(monkeypatch):
    """
    CRÍTICO: el eco de la propia respuesta del agente NO debe pausarlo — si no,
    el bot se auto-pausaría después de cada mensaje que manda y dejaría de
    responder a los clientes.
    """
    telefono = "51900000223@s.whatsapp.net"
    await limpiar_historial(telefono)
    await _limpiar_seguimiento(telefono)
    await reactivar_chat(telefono)

    texto = "¡Hola! Soy Asistente, del equipo de Tienda de Prueba 🌱"
    main._registrar_envio_bot(telefono, texto)  # simula que el agente ya lo envió

    msg = MensajeEntrante(telefono=telefono, texto=texto, mensaje_id="MSG-ECO-2", es_propio=True)
    await _simular_webhook_con_mensaje(msg, monkeypatch)

    assert await verificar_pausa(telefono) == EstadoChat.ACTIVO


async def test_webhook_ojo_reactiva_pausa_creada_por_mensaje_normal_de_vendedor(monkeypatch):
    """
    Los vendedores ya conocen el 👀 para reactivar — debe seguir funcionando
    igual aunque la pausa se haya creado automáticamente por un mensaje normal
    (sin 👀), no solo cuando el vendedor mandó 👀 para pausar.
    """
    telefono = "51900000224@s.whatsapp.net"
    await limpiar_historial(telefono)
    await _limpiar_seguimiento(telefono)
    await reactivar_chat(telefono)

    # Mensaje normal → pausa automática
    msg1 = MensajeEntrante(
        telefono=telefono, texto="Ya coordino tu entrega", mensaje_id="MSG-AUTOPAUSA-2", es_propio=True,
    )
    await _simular_webhook_con_mensaje(msg1, monkeypatch)
    assert await verificar_pausa(telefono) == EstadoChat.PAUSADO

    # 👀 reactiva, como siempre
    msg2 = MensajeEntrante(telefono=telefono, texto="👀", mensaje_id="MSG-OJO-1", es_propio=True)
    await _simular_webhook_con_mensaje(msg2, monkeypatch)
    assert await verificar_pausa(telefono) == EstadoChat.ACTIVO


async def test_webhook_imagen_saliente_no_pausa_ni_silencia(monkeypatch):
    """
    Caso real: un envío masivo/campaña (mismo número de
    negocio, pero mandado a decenas de contactos en segundos, siempre con
    imagen) se estaba tratando como si un vendedor gestionara 1 a 1 con cada
    cliente — pausaba al agente 24h y silenciaba el seguimiento en cada uno.
    Un mensaje saliente con imagen NO debe pausar ni registrar seguimiento de
    vendedor — la actividad real de vendedor (coordinar entrega, etc.) nunca
    lleva imagen.
    """
    telefono = "51900000226@s.whatsapp.net"
    await limpiar_historial(telefono)
    await _limpiar_seguimiento(telefono)
    await reactivar_chat(telefono)

    msg = MensajeEntrante(
        telefono=telefono,
        texto='📷 [El cliente envió una imagen] con mensaje: "🌱 Juan, no te pierdas la promo..."',
        mensaje_id="MSG-BROADCAST-1",
        es_propio=True,
        es_imagen=True,
    )
    await _simular_webhook_con_mensaje(msg, monkeypatch)

    assert await verificar_pausa(telefono) == EstadoChat.ACTIVO
    assert await obtener_ultimo_seguimiento(telefono) is None


async def test_webhook_mensaje_vendedor_ya_pausado_renueva_sin_recrear(monkeypatch):
    """Si ya está pausado, un mensaje normal adicional del vendedor debe
    renovar la actividad (extender las 24h), no crear un segundo registro ni
    romper nada."""
    telefono = "51900000225@s.whatsapp.net"
    await limpiar_historial(telefono)
    await _limpiar_seguimiento(telefono)
    await pausar_chat(telefono)

    msg = MensajeEntrante(
        telefono=telefono, texto="Cualquier cosa me escribes", mensaje_id="MSG-RENUEVA-1", es_propio=True,
    )
    await _simular_webhook_con_mensaje(msg, monkeypatch)

    assert await verificar_pausa(telefono) == EstadoChat.PAUSADO


async def test_vendedor_coordina_entrega_y_cliente_no_recibe_seguimiento(monkeypatch):
    """
    Caso real: un vendedor coordina la entrega días después
    de la compra (fuera de la ventana de 24h de _tiene_venta_reciente_supabase).
    El cliente no responde en 60-120 min. Sin este fix, el agente le habría
    escrito "¿seguimos con tu pedido?" — con el fix, el mensaje del vendedor
    silencia el auto-seguimiento y el agente no le escribe nada.
    """
    ahora_utc = _utc_de(_AHORA_LOCAL_BASE)
    telefono = "51900000221@s.whatsapp.net"
    await limpiar_historial(telefono)
    await _limpiar_seguimiento(telefono)

    # El vendedor coordina la entrega (mensaje real, no eco)
    msg = MensajeEntrante(
        telefono=telefono,
        texto="Hola! te confirmo que hoy despachamos tu pedido, llega en la tarde",
        mensaje_id="MSG-ENTREGA-1",
        es_propio=True,
    )
    await _simular_webhook_con_mensaje(msg, monkeypatch)

    # El mensaje del vendedor se guardó con datetime.utcnow() real — lo
    # retrocedemos a la referencia sintética de prueba (90 min atrás) junto con
    # el seguimiento que el fix registró, para simular que ya pasó el tiempo.
    hace_90_min = ahora_utc - timedelta(minutes=90)
    async with async_session() as session:
        await session.execute(update(Mensaje).where(Mensaje.telefono == telefono).values(timestamp=hace_90_min))
        registro = await session.get(SeguimientoAbandono, telefono)
        registro.enviado_en = hace_90_min
        await session.commit()

    mock_enviar = _preparar_mocks(monkeypatch, venta_reciente=False)  # la venta ya no se "ve" (>24h)

    await main._revisar_conversaciones_abandonadas(ahora_local=_AHORA_LOCAL_BASE)

    mock_enviar.assert_not_awaited()
