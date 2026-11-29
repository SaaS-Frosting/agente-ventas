# tests/test_asesor.py — Redactor para asesores (/asesor)
#
# Página para que los asesores humanos redacten mensajes con la voz del agente.
# Se prueba: login/tokens, bloqueo por intentos, búsqueda del historial por
# número, armado del pedido a Claude y limpieza de la salida (ALERTA / IMAGEN).

import json
import pytest
from types import SimpleNamespace
from fastapi import FastAPI
from fastapi.testclient import TestClient

import agent.asesor as asesor
from agent.memory import inicializar_db, guardar_mensaje, limpiar_historial

TEL = "51911222333@s.whatsapp.net"


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setenv("ASESORES", "Ana:clave-a,Luis:clave-l")
    monkeypatch.setenv("ASESOR_SECRET", "secreto-test")
    asesor._intentos_fallidos.clear()
    a = FastAPI()
    a.include_router(asesor.router)
    return a


def _login(c, usuario="Ana", clave="clave-a"):
    return c.post("/asesor/login", json={"usuario": usuario, "clave": clave})


class _StreamFalso:
    """Imita client.messages.stream(...): manda el texto en 2 trozos y guarda los kwargs."""

    def __init__(self, texto, error=None):
        self.texto, self.error, self.kwargs = texto, error, None

    def __call__(self, **kwargs):
        self.kwargs = kwargs
        return self

    async def __aenter__(self):
        if self.error:
            raise self.error
        return self

    async def __aexit__(self, *a):
        return False

    @property
    async def text_stream(self):
        mitad = len(self.texto) // 2
        for trozo in (self.texto[:mitad], self.texto[mitad:]):
            yield trozo

    async def get_final_message(self):
        usage = SimpleNamespace(input_tokens=10, output_tokens=5, cache_read_input_tokens=0, cache_creation_input_tokens=0)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=self.texto)], usage=usage)


def _eventos(r):
    return [json.loads(l) for l in r.text.splitlines() if l.strip()]


# ── Autenticación ────────────────────────────────────────────────────────────

def test_pagina_desactivada_sin_asesores(monkeypatch, app):
    monkeypatch.setenv("ASESORES", "")
    c = TestClient(app)
    assert c.get("/asesor").status_code == 404
    assert _login(c).status_code == 404


def test_pagina_usa_nombres_de_business_yaml(app):
    html = TestClient(app).get("/asesor").text
    assert "<title>Asistente Redactor · Tienda de Prueba</title>" in html
    assert "{{AGENTE}}" not in html and "{{NEGOCIO}}" not in html


def test_login_ok_case_insensitive(app):
    c = TestClient(app)
    r = _login(c, usuario="ana")
    assert r.status_code == 200
    assert r.json()["nombre"] == "Ana"
    assert r.json()["token"]


def test_login_clave_incorrecta_y_bloqueo(app):
    c = TestClient(app)
    for _ in range(asesor.INTENTOS_MAX):
        assert _login(c, clave="mala").status_code == 401
    # Bloqueado aunque ahora ponga la clave correcta
    assert _login(c).status_code == 429


def test_redactar_sin_token_401(app):
    c = TestClient(app)
    assert c.post("/asesor/redactar", data={"intencion": "hola"}).status_code == 401
    assert c.post("/asesor/redactar", data={"intencion": "hola"},
                  headers={"Authorization": "Bearer basura.xx"}).status_code == 401


def test_token_invalido_si_cambia_la_clave(monkeypatch, app):
    c = TestClient(app)
    token = _login(c).json()["token"]
    monkeypatch.setenv("ASESORES", "Ana:otra-clave")
    r = c.post("/asesor/redactar", data={"intencion": "hola"}, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401


# ── Helpers ──────────────────────────────────────────────────────────────────

def test_normalizar_telefono():
    assert asesor.normalizar_telefono("999 888 777")[0] == "51999888777@s.whatsapp.net"
    assert asesor.normalizar_telefono("+51 999-888-777")[0] == "51999888777@s.whatsapp.net"
    assert asesor.normalizar_telefono("") == []


def test_formatear_historial_distingue_roles():
    txt = asesor.formatear_historial([
        {"role": "user", "content": "hola"},
        {"role": "assistant", "content": "¡Hola! Soy Asistente"},
        {"role": "assistant", "content": "[VENDEDOR 10/10/2026 11:00] te separo el pack"},
        {"role": "assistant", "content": "[CAMPAÑA 01/10/2026] Pack de temporada"},
    ])
    assert "Cliente: hola" in txt
    assert "Asistente (bot): ¡Hola!" in txt
    assert "Asesor: [VENDEDOR" in txt
    assert "Campaña masiva: [CAMPAÑA" in txt


def test_procesar_salida_separa_alertas_foto_y_tags(negocio_test):
    negocio_test["imagenes"] = {"pack_hogar": "knowledge/pack-hogar.jpg"}
    r = asesor.procesar_salida(
        "¡Hola Ana! 🌱 Tu pedido sale el lunes 🚚\n[IMAGEN:pack_hogar]\n"
        "[VENTA: 3 macetas | S/295]\n⚠️ ALERTA: el Pack Hogar está a S/210, no S/190"
    )
    assert r["mensaje"] == "¡Hola Ana! 🌱 Tu pedido sale el lunes 🚚"
    assert r["foto"] == "pack_hogar"
    assert r["alertas"] == ["el Pack Hogar está a S/210, no S/190"]


def test_modo_asesor_usa_datos_del_negocio(monkeypatch):
    from agent import brain
    # Sin clave modo_asesor en prompts.yaml → texto por defecto con nombre del negocio y agente
    monkeypatch.setattr(brain, "cargar_config_prompts", lambda: {})
    texto = asesor._cargar_modo_asesor()
    assert "Tienda de Prueba" in texto and "Asistente" in texto and "{agente}" not in texto
    # Con modo_asesor personalizado en prompts.yaml → se usa ese, con marcadores reemplazados
    monkeypatch.setattr(brain, "cargar_config_prompts", lambda: {"modo_asesor": "Redacta como {agente} de {negocio} {llaves}"})
    assert asesor._cargar_modo_asesor() == "Redacta como Asistente de Tienda de Prueba {llaves}"


def test_procesar_salida_ignora_foto_desconocida():
    assert asesor.procesar_salida("hola [IMAGEN:no_existe]")["foto"] is None


# ── Endpoint completo (Claude simulado) ──────────────────────────────────────

async def test_redactar_con_historial_e_imagen(monkeypatch, app):
    await inicializar_db()
    await limpiar_historial(TEL)
    await guardar_mensaje(TEL, "user", "¿cuándo llega mi pedido?")

    falso = _StreamFalso("¡Hola! Tu pedido sale el lunes 🚚🌱\nALERTA: ojo con el precio")
    monkeypatch.setattr(asesor.client.messages, "stream", falso)

    c = TestClient(app)
    token = _login(c).json()["token"]
    r = c.post(
        "/asesor/redactar",
        data={"intencion": "dile que sale el lunes", "telefono": "911 222 333"},
        files=[("imagenes", ("cap.png", b"\x89PNG fake", "image/png"))],
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200, r.text
    eventos = _eventos(r)
    assert "".join(e["d"] for e in eventos if "d" in e).startswith("¡Hola!")
    d = eventos[-1]["fin"]
    assert d["mensaje"] == "¡Hola! Tu pedido sale el lunes 🚚🌱"
    assert d["alertas"] == ["ojo con el precio"]
    assert d["cliente_encontrado"] == 1

    kwargs = falso.kwargs
    contenido = kwargs["messages"][0]["content"]
    assert contenido[0]["type"] == "image"
    texto = contenido[-1]["text"]
    assert "Cliente: ¿cuándo llega mi pedido?" in texto
    assert "ANA QUIERE DECIRLE" in texto and "dile que sale el lunes" in texto
    # El system prompt del agente va primero y cacheado; el modo asesor al final
    assert kwargs["system"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert "MODO REDACTOR PARA ASESOR" in kwargs["system"][-1]["text"]
    await limpiar_historial(TEL)


async def test_redactar_ajuste_incluye_borrador(monkeypatch, app):
    falso = _StreamFalso("Tu pedido sale el lunes 🌱")
    monkeypatch.setattr(asesor.client.messages, "stream", falso)
    c = TestClient(app)
    token = _login(c).json()["token"]
    r = c.post(
        "/asesor/redactar",
        data={"intencion": "sale el lunes", "ajuste": "corto", "borrador_anterior": "Texto largo..."},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200
    assert _eventos(r)[-1]["fin"]["cliente_encontrado"] is None
    texto = falso.kwargs["messages"][0]["content"][-1]["text"]
    assert "BORRADOR ANTERIOR:\nTexto largo..." in texto
    assert asesor.AJUSTES["corto"] in texto


def test_redactar_rechaza_archivo_no_imagen(monkeypatch, app):
    monkeypatch.setattr(asesor.client.messages, "stream", _StreamFalso("x"))
    c = TestClient(app)
    token = _login(c).json()["token"]
    r = c.post(
        "/asesor/redactar", data={"intencion": "hola"},
        files=[("imagenes", ("x.pdf", b"%PDF", "application/pdf"))],
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 400


def test_redactar_error_de_api_llega_como_evento(monkeypatch, app):
    monkeypatch.setattr(asesor.client.messages, "stream", _StreamFalso("", error=RuntimeError("529")))
    c = TestClient(app)
    token = _login(c).json()["token"]
    r = c.post("/asesor/redactar", data={"intencion": "hola"}, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    assert "error" in _eventos(r)[-1]
