# agent/memory.py — Memoria de conversaciones con SQLite

"""
Sistema de memoria del agente. Guarda el historial de conversaciones
por número de teléfono usando SQLite (local) o PostgreSQL (producción).
"""

import os
import re
from datetime import datetime, timedelta
from enum import Enum
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy import String, Text, DateTime, select, Integer, func, Float, Boolean
from dotenv import load_dotenv

load_dotenv()

# Configuración de base de datos
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///./agente.db")

# Si es PostgreSQL en producción, ajustar el esquema de URL
if DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+asyncpg://", 1)

engine = create_async_engine(DATABASE_URL, echo=False)
async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


TIMEOUT_PAUSA_SEGUNDOS = 86400  # 24 horas


class EstadoChat(str, Enum):
    ACTIVO = "activo"      # No pausado — procesar normalmente
    PAUSADO = "pausado"    # Pausado y vigente — ignorar mensaje
    EXPIRADO = "expirado"  # Estaba pausado pero expiró — procesar + notificar


class ChatPausado(Base):
    """Registro de chats donde el vendedor tomó el control."""
    __tablename__ = "chats_pausados"

    telefono: Mapped[str] = mapped_column(String(100), primary_key=True)
    pausado_en: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    ultimo_vendedor: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    timeout_segundos: Mapped[int] = mapped_column(Integer, default=TIMEOUT_PAUSA_SEGUNDOS)


class Mensaje(Base):
    """Modelo de mensaje en la base de datos."""
    __tablename__ = "mensajes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telefono: Mapped[str] = mapped_column(String(100), index=True)
    role: Mapped[str] = mapped_column(String(20))   # "user" o "assistant"
    content: Mapped[str] = mapped_column(Text)
    timestamp: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class BotConfig(Base):
    """Configuración global del bot (clave-valor)."""
    __tablename__ = "bot_config"

    clave: Mapped[str] = mapped_column(String(100), primary_key=True)
    valor: Mapped[str] = mapped_column(String(500), default="")


class SeguimientoAbandono(Base):
    """
    Registra el último "seguimiento" (en sentido amplio) de una conversación.

    `origen` distingue dos casos que comparten esta misma tabla como guard
    anti-duplicado, pero que NO deben pesar igual para el tope de 24h:
    - "bot": el ciclo automático realmente le mandó un mensaje al cliente.
      Esto SÍ cuenta contra SEGUIMIENTO_TOPE_24H.
    - "vendedor": un vendedor humano le escribió al cliente (ej. coordinando
      entrega) y solo estamos silenciando el auto-seguimiento para esa
      conversación — el bot no mandó nada, así que esto NO debe consumir tope.
    """
    __tablename__ = "seguimientos_abandono"

    telefono: Mapped[str] = mapped_column(String(100), primary_key=True)
    enviado_en: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    origen: Mapped[str] = mapped_column(String(20), default="bot")


class LidMapping(Base):
    """
    Mapeo aprendido @lid -> número real.

    Evolution/Baileys manda `remoteJidAlt` (el número real detrás de un @lid)
    de forma INCONSISTENTE para un mismo contacto: a veces viene, a veces no,
    sin importar la dirección del mensaje. Confirmado con evidencia real: en
    un caso de producción, los mensajes salientes del vendedor a un contacto
    @lid traían remoteJidAlt, pero los mensajes entrantes del mismo cliente
    (2 minutos después) no lo traían — el agente trató al cliente como una
    identidad nueva sin el registro de pausa que el vendedor acababa de crear.

    Cada vez que vemos remoteJidAlt en CUALQUIER evento, lo guardamos aquí. Si
    un mensaje futuro llega con el mismo @lid pero sin remoteJidAlt, se
    resuelve con este mapeo en vez de tratarlo como un contacto nuevo.

    NO resuelve retroactivamente el historial ya fragmentado antes de aprender
    el mapeo (mensajes/pausas ya guardados bajo el @lid crudo) — eso lo hace
    unificar_historial_lid() cuando se resuelve el número.
    """
    __tablename__ = "lid_mapping"

    lid: Mapped[str] = mapped_column(String(100), primary_key=True)
    numero: Mapped[str] = mapped_column(String(100))
    actualizado_en: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class VentaVendedorChat(Base):
    """
    Última venta de vendedor detectada en cada chat.

    ¿Por qué? Las ventas de vendedor pueden pasar solas de Supabase a tu
    sistema de ventas, pero el cliente casi siempre paga PRIMERO y manda sus
    datos (nombre, número, dirección) DESPUÉS. Ese sistema suele crear el
    pedido una sola vez, así que la venta
    se guarda en Supabase recién cuando llegan los datos (o a los 10 minutos).
    Mientras tanto queda aquí como 'pendiente' — así sobrevive a un reinicio
    del contenedor y una segunda imagen del mismo chat no la duplica.
    Después queda como 'registrada' (con el número final) para el mismo
    control de duplicados, porque en Supabase puede quedar con otro número
    que el del chat (el que escribió el cliente).
    """
    __tablename__ = "ventas_vendedor_chat"

    chat: Mapped[str] = mapped_column(String(100), primary_key=True)  # JID del chat (puede ser @lid)
    descripcion: Mapped[str] = mapped_column(Text)
    total: Mapped[float] = mapped_column(Float)
    mixta: Mapped[bool] = mapped_column(Boolean, default=False)
    notas: Mapped[str] = mapped_column(Text, default="")
    cotizacion_en: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # UTC sin zona
    creada_en: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)   # momento del pago
    estado: Mapped[str] = mapped_column(String(20), default="pendiente")  # pendiente | registrada


async def guardar_mapeo_lid(lid: str, numero: str):
    """Registra (upsert) que este @lid corresponde a este número real."""
    async with async_session() as session:
        registro = await session.get(LidMapping, lid)
        if registro:
            registro.numero = numero
            registro.actualizado_en = datetime.utcnow()
        else:
            session.add(LidMapping(lid=lid, numero=numero))
        await session.commit()


async def resolver_lid_cacheado(lid: str) -> str | None:
    """Retorna el número real ya aprendido para este @lid, o None si no se conoce."""
    async with async_session() as session:
        registro = await session.get(LidMapping, lid)
        return registro.numero if registro else None


async def unificar_historial_lid(lid: str, numero: str) -> int:
    """
    Mueve al número real todo lo que quedó guardado bajo el @lid crudo (la
    "Fase 2" pendiente): mensajes y, si el número no tiene pausa propia, la
    pausa del @lid. Así el agente ve UNA sola conversación — por ejemplo, la
    campaña que se le mandó al número + la respuesta que llegó como @lid.
    El mapeo queda registrado en lid_mapping (se puede rastrear qué se movió).
    Retorna cuántos mensajes se movieron.
    """
    from sqlalchemy import update, delete
    async with async_session() as session:
        resultado = await session.execute(
            update(Mensaje).where(Mensaje.telefono == lid).values(telefono=numero)
        )
        pausa_lid = await session.get(ChatPausado, lid)
        if pausa_lid:
            if await session.get(ChatPausado, numero) is None:
                session.add(ChatPausado(
                    telefono=numero,
                    pausado_en=pausa_lid.pausado_en,
                    ultimo_vendedor=pausa_lid.ultimo_vendedor,
                    timeout_segundos=pausa_lid.timeout_segundos,
                ))
            await session.execute(delete(ChatPausado).where(ChatPausado.telefono == lid))
        await session.commit()
        return resultado.rowcount or 0


# Prefijo con que se guardan los mensajes que un vendedor humano tipea desde el
# teléfono: "[VENDEDOR dd/mm/aaaa HH:MM] texto" (hora local). Ver main.py.
RE_PREFIJO_VENDEDOR = re.compile(r"^\[VENDEDOR \d{2}/\d{2}/\d{4} \d{2}:\d{2}\] ")


async def marcar_ultimo_mensaje_como_campana(telefono: str, texto: str, prefijo: str) -> bool:
    """
    Reescribe el último mensaje 'assistant' de este chat con ese texto para que
    lleve el prefijo de campaña (se usa cuando recién DESPUÉS de guardarlo nos
    damos cuenta de que era parte de una difusión masiva). El mensaje pudo
    quedar guardado como "[VENDEDOR …] texto": se le cambia ese prefijo por el
    de campaña. Retorna True si lo encontró.
    """
    async with async_session() as session:
        query = (
            select(Mensaje)
            .where(Mensaje.telefono == telefono, Mensaje.role == "assistant")
            .order_by(Mensaje.timestamp.desc())
            .limit(10)
        )
        for msg in (await session.execute(query)).scalars():
            if RE_PREFIJO_VENDEDOR.sub("", msg.content, count=1) == texto:
                msg.content = f"{prefijo}{texto}"
                await session.commit()
                return True
        return False


async def inicializar_db():
    """Crea las tablas si no existen y aplica migraciones incrementales."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # Migración: agregar timeout_segundos si la tabla ya existía sin esa columna
        try:
            await conn.execute(
                __import__("sqlalchemy").text(
                    f"ALTER TABLE chats_pausados ADD COLUMN timeout_segundos INTEGER DEFAULT {TIMEOUT_PAUSA_SEGUNDOS}"
                )
            )
        except Exception:
            pass  # La columna ya existe — ignorar
        try:
            # Migración: agregar origen a seguimientos_abandono. Las filas
            # preexistentes quedan como 'bot' por defecto (no podemos saber
            # retroactivamente cuáles fueron silencios de vendedor) — eso
            # infla el conteo de 24h una sola vez, hasta que esas filas viejas
            # expiren de la ventana de 24h.
            await conn.execute(
                __import__("sqlalchemy").text(
                    "ALTER TABLE seguimientos_abandono ADD COLUMN origen VARCHAR(20) DEFAULT 'bot'"
                )
            )
        except Exception:
            pass  # La columna ya existe — ignorar


async def guardar_mensaje(telefono: str, role: str, content: str):
    """Guarda un mensaje en el historial de conversación."""
    async with async_session() as session:
        mensaje = Mensaje(
            telefono=telefono,
            role=role,
            content=content,
            timestamp=datetime.utcnow()
        )
        session.add(mensaje)
        await session.commit()


async def obtener_historial(telefono: str, limite: int = 20) -> list[dict]:
    """
    Recupera los últimos N mensajes de una conversación.

    Args:
        telefono: Número de teléfono (JID completo o solo número)
        limite: Máximo de mensajes a recuperar (default: 20)

    Returns:
        Lista de diccionarios con role, content y timestamp (UTC, sin tz), en
        orden cronológico. brain.py usa el timestamp para marcar las pausas
        largas entre conversaciones; no se le envía a Claude.
    """
    async with async_session() as session:
        query = (
            select(Mensaje)
            .where(Mensaje.telefono == telefono)
            .order_by(Mensaje.timestamp.desc())
            .limit(limite)
        )
        result = await session.execute(query)
        mensajes = result.scalars().all()

        # Invertir para orden cronológico (los más recientes están al final)
        mensajes.reverse()

        return [
            {"role": msg.role, "content": msg.content, "timestamp": msg.timestamp}
            for msg in mensajes
        ]


async def limpiar_historial(telefono: str):
    """Borra todo el historial de una conversación."""
    async with async_session() as session:
        query = select(Mensaje).where(Mensaje.telefono == telefono)
        result = await session.execute(query)
        mensajes = result.scalars().all()
        for msg in mensajes:
            await session.delete(msg)
        await session.commit()


async def pausar_chat(telefono: str, timeout_segundos: int = TIMEOUT_PAUSA_SEGUNDOS):
    """Registra un chat como pausado. timeout_segundos define cuánto dura la pausa."""
    async with async_session() as session:
        chat = await session.get(ChatPausado, telefono)
        ahora = datetime.utcnow()
        if chat:
            chat.pausado_en = ahora
            chat.ultimo_vendedor = ahora
            chat.timeout_segundos = timeout_segundos
        else:
            session.add(ChatPausado(
                telefono=telefono,
                pausado_en=ahora,
                ultimo_vendedor=ahora,
                timeout_segundos=timeout_segundos,
            ))
        await session.commit()


async def reactivar_chat(telefono: str):
    """Elimina el registro de pausa de un chat."""
    async with async_session() as session:
        chat = await session.get(ChatPausado, telefono)
        if chat:
            await session.delete(chat)
            await session.commit()


async def verificar_pausa(telefono: str) -> EstadoChat:
    """
    Retorna el estado de pausa del chat.
    Efecto secundario: si está expirado, elimina el registro automáticamente.
    """
    async with async_session() as session:
        chat = await session.get(ChatPausado, telefono)
        if not chat:
            return EstadoChat.ACTIVO
        tiempo_inactivo = (datetime.utcnow() - chat.ultimo_vendedor).total_seconds()
        timeout = chat.timeout_segundos if chat.timeout_segundos else TIMEOUT_PAUSA_SEGUNDOS
        if tiempo_inactivo > timeout:
            await session.delete(chat)
            await session.commit()
            return EstadoChat.EXPIRADO
        return EstadoChat.PAUSADO


async def actualizar_actividad_vendedor(telefono: str):
    """Reinicia el contador de 24 horas actualizando ultimo_vendedor."""
    async with async_session() as session:
        chat = await session.get(ChatPausado, telefono)
        if chat:
            chat.ultimo_vendedor = datetime.utcnow()
            await session.commit()


# ── Pausa global del bot ─────────────────────────────────────────────────────

async def pausar_bot_global():
    """Activa el flag de pausa global — el bot deja de responder a todos los clientes."""
    async with async_session() as session:
        config = await session.get(BotConfig, "bot_pausado")
        if config:
            config.valor = "1"
        else:
            session.add(BotConfig(clave="bot_pausado", valor="1"))
        await session.commit()


async def activar_bot_global():
    """Desactiva el flag de pausa global — el bot vuelve a responder."""
    async with async_session() as session:
        config = await session.get(BotConfig, "bot_pausado")
        if config:
            config.valor = "0"
        else:
            session.add(BotConfig(clave="bot_pausado", valor="0"))
        await session.commit()


async def bot_esta_pausado() -> bool:
    """Retorna True si el bot está pausado globalmente."""
    async with async_session() as session:
        config = await session.get(BotConfig, "bot_pausado")
        return config is not None and config.valor == "1"


# ── Seguimiento automático de conversaciones sin cerrar ──────────────────────

async def obtener_conversaciones_inactivas(desde: datetime, hasta: datetime) -> list[dict]:
    """
    Candidatos a seguimiento: teléfonos cuyo ÚLTIMO mensaje (de cualquier rol)
    cayó dentro de [desde, hasta] (datetimes naive UTC, igual formato que
    Mensaje.timestamp). El cálculo de la ventana (horario de silencio,
    catch-up matutino, etc.) vive en agent/main.py — esta función solo ejecuta
    la query con los límites que le pasen.

    Retorna lista de {"telefono": str, "ultimo_mensaje": datetime}.
    """
    async with async_session() as session:
        query = (
            select(Mensaje.telefono, func.max(Mensaje.timestamp).label("ultimo"))
            .group_by(Mensaje.telefono)
            .having(func.max(Mensaje.timestamp).between(desde, hasta))
        )
        result = await session.execute(query)
        return [{"telefono": fila.telefono, "ultimo_mensaje": fila.ultimo} for fila in result.all()]


async def registrar_seguimiento_abandono(telefono: str, origen: str = "bot"):
    """
    Registra (upsert) un seguimiento/silencio para este número.

    `origen="bot"` (default): el ciclo automático mandó el mensaje — cuenta
    contra el tope de 24h. `origen="vendedor"`: solo se está silenciando el
    auto-seguimiento porque un vendedor humano ya le escribió — NO cuenta
    contra el tope (ver contar_seguimientos_ultimas_24h).
    """
    async with async_session() as session:
        registro = await session.get(SeguimientoAbandono, telefono)
        ahora = datetime.utcnow()
        if registro:
            registro.enviado_en = ahora
            registro.origen = origen
        else:
            session.add(SeguimientoAbandono(telefono=telefono, enviado_en=ahora, origen=origen))
        await session.commit()


async def obtener_ultimo_seguimiento(telefono: str) -> datetime | None:
    """Fecha del último seguimiento de abandono enviado a este número, o None."""
    async with async_session() as session:
        registro = await session.get(SeguimientoAbandono, telefono)
        return registro.enviado_en if registro else None


async def obtener_registro_seguimiento(telefono: str) -> SeguimientoAbandono | None:
    """
    Registro completo (enviado_en + origen) del último seguimiento/silencio de
    este número, o None. A diferencia de obtener_ultimo_seguimiento, expone el
    origen — necesario para decidir la ventana de silencio correcta (ver
    _revisar_conversaciones_abandonadas en main.py: 'bot' usa el guard de
    siempre contra el último mensaje, 'vendedor' usa una ventana fija).
    """
    async with async_session() as session:
        return await session.get(SeguimientoAbandono, telefono)


async def contar_seguimientos_ultimas_24h() -> int:
    """
    Cuántos números distintos recibieron un seguimiento AUTOMÁTICO (origen='bot')
    en las últimas 24h (tope del piloto). Los silencios por mensaje de vendedor
    (origen='vendedor') no cuentan — el bot no les mandó nada.
    """
    async with async_session() as session:
        desde = datetime.utcnow() - timedelta(hours=24)
        query = select(SeguimientoAbandono).where(
            SeguimientoAbandono.enviado_en >= desde,
            SeguimientoAbandono.origen == "bot",
        )
        result = await session.execute(query)
        return len(result.scalars().all())



# ── Ventas de vendedor en espera de datos del cliente ───────────────────────

async def guardar_venta_vendedor_pendiente(
    chat: str, descripcion: str, total: float, mixta: bool, notas: str | None,
    cotizacion_en: datetime | None,
):
    """Crea (o reemplaza) la venta pendiente de este chat."""
    async with async_session() as session:
        registro = await session.get(VentaVendedorChat, chat)
        if registro is None:
            registro = VentaVendedorChat(chat=chat)
            session.add(registro)
        registro.descripcion = descripcion
        registro.total = total
        registro.mixta = mixta
        registro.notas = notas or ""
        registro.cotizacion_en = cotizacion_en
        registro.creada_en = datetime.utcnow()
        registro.estado = "pendiente"
        await session.commit()


async def obtener_venta_vendedor_chat(chat: str) -> dict | None:
    """Última venta de vendedor de este chat (pendiente o registrada), o None."""
    async with async_session() as session:
        r = await session.get(VentaVendedorChat, chat)
        if r is None:
            return None
        return {
            "chat": r.chat, "descripcion": r.descripcion, "total": r.total, "mixta": r.mixta,
            "notas": r.notas or "", "cotizacion_en": r.cotizacion_en, "creada_en": r.creada_en,
            "estado": r.estado,
        }


async def actualizar_cotizacion_pendiente(chat: str, descripcion: str, total: float):
    """El vendedor corrigió la cotización antes de que la venta se guardara."""
    async with async_session() as session:
        r = await session.get(VentaVendedorChat, chat)
        if r is not None and r.estado == "pendiente":
            r.descripcion = descripcion
            r.total = total
            await session.commit()


async def marcar_venta_vendedor_registrada(chat: str):
    async with async_session() as session:
        r = await session.get(VentaVendedorChat, chat)
        if r is not None:
            r.estado = "registrada"
            await session.commit()


async def descartar_venta_vendedor(chat: str):
    """Quita la fila (se usa si el insert en Supabase falló, para permitir reintento)."""
    async with async_session() as session:
        r = await session.get(VentaVendedorChat, chat)
        if r is not None:
            await session.delete(r)
            await session.commit()


async def listar_ventas_vendedor_pendientes() -> list[str]:
    """Chats con una venta de vendedor aún sin guardar (para retomarlas al arrancar)."""
    async with async_session() as session:
        result = await session.execute(
            select(VentaVendedorChat.chat).where(VentaVendedorChat.estado == "pendiente")
        )
        return list(result.scalars().all())
