"""Llevar cuentas del Balance y de PyG a otra línea."""
from datetime import date
from decimal import Decimal

from contalocal.db.modelos import Cuenta, Ejercicio, Empresa
from contalocal.servicios import mapa_cuentas
from contalocal.servicios.asientos import LineaAsiento, grabar_asiento
from contalocal.servicios.cuentas_anuales import balance_pymes, lineas_asignables, ACTIVO, pyg_pymes

D = Decimal


def _empresa(sesion):
    e = Empresa(codigo=1, nombre="Prueba")
    ej = Ejercicio(anio=2026, fecha_inicio=date(2026, 1, 1), fecha_fin=date(2026, 12, 31), empresa=e)
    sesion.add_all([e, ej])
    sesion.flush()
    for codigo in ("10000000", "57200001", "55100001", "62900000"):
        sesion.add(Cuenta(empresa_id=e.id, codigo=codigo, nombre="C" + codigo))
    sesion.flush()
    grabar_asiento(sesion, ej, tipo=4, numero=1, fecha=date(2026, 1, 2), lineas=[LineaAsiento("57200001", D("1000")), LineaAsiento("10000000", D("-1000"))])
    grabar_asiento(sesion, ej, tipo=4, numero=2, fecha=date(2026, 2, 2), lineas=[LineaAsiento("62900000", D("100")), LineaAsiento("55100001", D("-100"))])
    return ej


def test_lo_que_cambia_la_empresa_manda_y_el_balance_sigue_cuadrando(sesion):
    ej = _empresa(sesion)
    antes = balance_pymes(sesion, ej)
    assert antes.importe("PC.II.3") == D("100.00") and antes.importe("B.VI") == D("1000.00")
    mapa_cuentas.guardar(sesion, ej.empresa_id, {"551": "PC.III", "572": "A.VII", "629": "8"})
    balance, pyg = balance_pymes(sesion, ej), pyg_pymes(sesion, ej)
    assert balance.importe("PC.II.3") == 0 and balance.importe("PC.III") == D("100.00")
    assert balance.importe("A.VII") == D("1000.00") and balance.importe("B.VI") == 0  # una línea que de partida no tenía cuentas
    assert balance.importe("TA") == balance.importe("TP") == D("1000.00")
    assert pyg.importe("7") == 0 and pyg.importe("8") == D("-100.00")
    mapa_cuentas.guardar(sesion, ej.empresa_id, {})
    assert balance_pymes(sesion, ej).importe("B.VI") == D("1000.00")


def test_gana_el_comienzo_mas_largo():
    propios = {"55": "PC.III", "551000": "PC.II.3"}
    assert mapa_cuentas.linea_cambiada("55100001", propios) == "PC.II.3"
    assert mapa_cuentas.linea_cambiada("55200001", propios) == "PC.III"
    assert mapa_cuentas.linea_cambiada("57200001", propios) is None


def test_solo_se_ofrecen_lineas_con_cuentas_propias():
    ids = [i for i, _ in lineas_asignables(ACTIVO)]
    assert "B.VI" in ids and "A.VII" in ids and "B.II" not in ids and "TA" not in ids
