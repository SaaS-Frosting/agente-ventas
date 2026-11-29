# tests/test_dia_habil.py — Cálculo del día de entrega
# Caso real: un sábado el agente prometió entrega "mañana" (domingo). Por eso
# brain.py le da el día de entrega ya resuelto, según business.yaml →
# calendario (dias_despacho, hora_corte_despacho, feriados).

from datetime import date, datetime

from agent import brain

FERIADOS = {date(2026, 12, 8), date(2026, 12, 9), date(2026, 12, 25)}


def test_sabado_entrega_lunes():
    assert brain.siguiente_dia_habil(date(2026, 10, 10), set()) == date(2026, 10, 12)


def test_viernes_entrega_lunes():
    assert brain.siguiente_dia_habil(date(2026, 10, 9), set()) == date(2026, 10, 12)


def test_dia_normal_entrega_manana():
    assert brain.siguiente_dia_habil(date(2026, 10, 12), set()) == date(2026, 10, 13)


def test_salta_feriados_seguidos():
    # lunes 07/12 → 8 y 9 feriados → jueves 10/12
    assert brain.siguiente_dia_habil(date(2026, 12, 7), FERIADOS) == date(2026, 12, 10)


def test_dias_de_despacho_configurables():
    # Negocio que despacha de lunes a sábado: el viernes entrega el sábado
    assert brain.siguiente_dia_habil(date(2026, 10, 9), set(), {0, 1, 2, 3, 4, 5}) == date(2026, 10, 10)
    # Solo martes y jueves: el lunes entrega el martes; el martes, el jueves
    assert brain.siguiente_dia_habil(date(2026, 10, 12), set(), {1, 3}) == date(2026, 10, 13)
    assert brain.siguiente_dia_habil(date(2026, 10, 13), set(), {1, 3}) == date(2026, 10, 15)


def test_dias_de_despacho_desde_business_yaml(negocio_test):
    negocio_test["calendario"]["dias_despacho"] = [0, 1, 2, 3, 4, 5]
    assert brain.es_dia_habil(date(2026, 10, 10), set())        # sábado: ahora sí
    assert not brain.es_dia_habil(date(2026, 10, 11), set())    # domingo: no


def test_hora_de_corte():
    lunes_temprano = datetime(2026, 10, 12, 10, 0, tzinfo=brain.TZ_NEGOCIO)
    lunes_tarde = datetime(2026, 10, 12, 15, 0, tzinfo=brain.TZ_NEGOCIO)
    sabado = datetime(2026, 10, 10, 9, 0, tzinfo=brain.TZ_NEGOCIO)
    dias = {0, 1, 2, 3, 4}
    assert brain.dia_de_entrega(lunes_temprano, set(), dias, 13) == date(2026, 10, 12)  # sale hoy
    assert brain.dia_de_entrega(lunes_tarde, set(), dias, 13) == date(2026, 10, 13)     # pasó el corte
    assert brain.dia_de_entrega(sabado, set(), dias, 13) == date(2026, 10, 12)          # hoy no se despacha
    assert brain.dia_de_entrega(lunes_temprano, set(), dias, None) == date(2026, 10, 13)  # sin corte


def test_bloque_sabado_prohibe_manana():
    texto = brain.obtener_hora_local(datetime(2026, 10, 10, 18, 0, tzinfo=brain.TZ_NEGOCIO))
    assert texto.startswith("FECHA Y HORA ACTUAL: sábado 10/10/2026, 18:00")
    assert "HOY NO ES DÍA HÁBIL" in texto
    assert "ENTREGA SI EL PAGO SE CONFIRMA HOY: máximo el lunes 12/10" in texto
    assert "NO es mañana" in texto


def test_bloque_lunes_es_manana():
    texto = brain.obtener_hora_local(datetime(2026, 10, 12, 10, 0, tzinfo=brain.TZ_NEGOCIO))
    assert "máximo el martes 13/10 (es mañana)" in texto
    assert "NO ES DÍA HÁBIL" not in texto


def test_bloque_con_hora_de_corte(negocio_test):
    negocio_test["calendario"]["hora_corte_despacho"] = 13
    texto = brain.obtener_hora_local(datetime(2026, 10, 12, 10, 0, tzinfo=brain.TZ_NEGOCIO))
    assert "ENTREGA SI EL PAGO SE CONFIRMA HOY: hoy mismo (lunes 12/10)" in texto


def test_feriados_desde_business_yaml(negocio_test):
    # Fechas de YAML (date) y texto "dd/mm/aaaa" o "aaaa-mm-dd" se aceptan
    negocio_test["calendario"]["feriados"] = [date(2026, 12, 8), "28/07/2027", "2027-01-01", "no-es-fecha"]
    feriados = brain.cargar_feriados()
    assert feriados == {date(2026, 12, 8), date(2027, 7, 28), date(2027, 1, 1)}
    texto = brain.obtener_hora_local(datetime(2026, 12, 8, 10, 0, tzinfo=brain.TZ_NEGOCIO))
    assert "HOY NO ES DÍA HÁBIL (feriado)" in texto
