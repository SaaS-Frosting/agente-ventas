import os

# Establecer DB de test ANTES de cualquier import de agent.memory
# Así el módulo se inicializa apuntando a la DB de test, no a la de producción
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./test_agente.db"
# El cliente de Anthropic exige una llave al importarse. Las pruebas nunca
# llaman a la API real: si no hay llave, se pone una falsa.
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-test-falsa")

import pytest
from unittest.mock import AsyncMock

# ¿Hay una llave REAL? (las reales empiezan con "sk-ant-"). Solo entonces corren
# los smoke tests que llaman a la API de verdad.
API_REAL = os.environ.get("ANTHROPIC_API_KEY", "").startswith("sk-ant-")

# Negocio de prueba: las pruebas NO dependen del contenido de config/business.yaml
# (que cada negocio edita). Si una prueba necesita otro valor, lo cambia con
# monkeypatch.setitem sobre este dict (se copia limpio en cada test).
NEGOCIO_TEST = {
    "negocio": {"nombre": "Tienda de Prueba", "rubro": "tienda de prueba", "bandera": "🇵🇪"},
    "agente": {"nombre": "Asistente", "emoji_pausa": "👀"},
    "calendario": {
        "zona_horaria": "America/Lima",
        "dias_despacho": [0, 1, 2, 3, 4],
        "hora_corte_despacho": None,   # sin corte: siempre al siguiente día de despacho
        "feriados": [],
    },
    "moneda": {"simbolo": "S/", "codigo": "PEN", "nombre": "soles"},
    "cliente": {"documento_identidad": "DNI", "documento_empresa": "RUC", "division_envio": "distrito"},
    "pagos": {"metodos": ["transferencia bancaria", "tarjeta"]},
    "telefono": {"codigo_pais": "51", "largo_nacional": 9, "prefijo_celular": "9"},
    "imagenes": {},
}


@pytest.fixture(autouse=True)
def negocio_test(monkeypatch):
    """Reemplaza business.yaml por NEGOCIO_TEST (copia profunda por test)."""
    import copy
    from agent import negocio
    config = copy.deepcopy(NEGOCIO_TEST)
    monkeypatch.setattr(negocio, "cargar_negocio", lambda: config)
    return config


@pytest.fixture(autouse=True)
def _sin_haiku_real(monkeypatch):
    """
    Ningún test debe llamar a la API real para verificar comprobantes: por
    defecto el verificador responde "no se pudo verificar" (None). Los tests
    que necesitan otro resultado lo vuelven a parchear. También se limpia la
    caché de verificaciones para que no se filtre entre tests.
    """
    import agent.main as main
    monkeypatch.setattr(main, "verificar_comprobante", AsyncMock(return_value=None))
    # Por defecto las ventas de vendedor se guardan al instante y sin Haiku
    # real; tests/test_venta_vendedor_datos.py prueba la espera de datos.
    monkeypatch.setattr(main, "VENTA_VENDEDOR_ESPERA_DATOS_SEGUNDOS", 0)
    monkeypatch.setattr(main, "extraer_datos_cliente", AsyncMock(return_value=None))
    main._verificaciones_imagen.clear()
    yield
    main._verificaciones_imagen.clear()


def pytest_sessionfinish(session, exitstatus):
    """Borra la base SQLite de prueba al terminar."""
    for ruta in ("test_agente.db", "test_agente.db-journal"):
        try:
            os.remove(ruta)
        except FileNotFoundError:
            pass
