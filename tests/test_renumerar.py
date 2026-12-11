"""Renumerar por fecha: orden, asientos y vencimientos que siguen a su factura, y lo que no se puede tocar."""
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select

from contalocal import auditoria
from contalocal.db.modelos import Asiento, Cuenta, DeclaracionPresentada, Ejercicio, Empresa, Factura, FacturaIva, Vencimiento
from contalocal.domain.errores import ErrorContable
from contalocal.servicios.facturas import grabar_factura
from contalocal.servicios.renumerar import planificar_renumeracion, renumerar
from contalocal.servicios.vencimientos import definir_vencimientos, plazos_por_defecto

D = Decimal


@pytest.fixture
def entorno(sesion):
    emp = Empresa(codigo=2, nombre="Empresa A")
    ej = Ejercicio(anio=2026, fecha_inicio=date(2026, 1, 1), fecha_fin=date(2026, 12, 31), empresa=emp)
    sesion.add_all([emp, ej])
    sesion.flush()
    c = {k: Cuenta(empresa_id=emp.id, codigo=k, nombre=k) for k in ("41000001", "47200000", "62900000")}
    sesion.add_all(c.values())
    sesion.flush()
    return sesion, ej, c


def factura(sesion, ej, c, mes, nombre):
    f = Factura(sentido="R", fecha_contable=date(2026, mes, 3), fecha_factura=date(2026, mes, 3), numero_factura=nombre, cuenta_tercero_id=c["41000001"].id,
                cuenta_contrapartida_id=c["62900000"].id, total=D("121.00"), ivas=[FacturaIva(base=D("100.00"), pct_iva=D("21.00"), cuota_iva=D("21.00"), cuenta_iva_id=c["47200000"].id)])
    grabar_factura(sesion, ej, f)
    definir_vencimientos(sesion, ej, f, plazos_por_defecto(f))
    return f


def orden(sesion):
    return [(f.numero, f.numero_factura) for f in sesion.scalars(select(Factura).order_by(Factura.numero))]


def test_quedan_por_fecha_y_arrastran_asientos_y_vencimientos(entorno):
    sesion, ej, c = entorno
    for mes, nombre in ((9, "SEP"), (11, "NOV"), (2, "FEB"), (5, "MAY")):
        factura(sesion, ej, c, mes, nombre)
    plan = planificar_renumeracion(sesion, ej, "R")
    assert [(x.antes, x.despues) for x in plan.cambios] == [(3, 1), (4, 2), (1, 3), (2, 4)] and orden(sesion)[0] == (1, "SEP")  # planificar no toca
    renumerar(sesion, ej, "R")
    assert orden(sesion) == [(1, "FEB"), (2, "MAY"), (3, "SEP"), (4, "NOV")]
    for f in sesion.scalars(select(Factura)):
        (a,) = sesion.scalars(select(Asiento).where(Asiento.tipo == 2, Asiento.numero == f.numero))
        assert a.fecha == f.fecha_contable and a.concepto.startswith(f.numero_factura)
        assert [v.origen_numero for v in sesion.scalars(select(Vencimiento).where(Vencimiento.factura_id == f.id))] == [f.numero]
    assert not [h for h in auditoria.auditar(sesion, ej) if h.gravedad == auditoria.ERROR]
    assert renumerar(sesion, ej, "R").cambios == []  # repetir no hace nada


def test_cierra_los_huecos(entorno):
    sesion, ej, c = entorno
    facturas = [factura(sesion, ej, c, mes, str(mes)) for mes in (1, 2, 3)]
    for a in sesion.scalars(select(Asiento).where(Asiento.numero == 2, Asiento.tipo == 2)):
        sesion.delete(a)
    for v in sesion.scalars(select(Vencimiento).where(Vencimiento.factura_id == facturas[1].id)):
        sesion.delete(v)
    sesion.delete(facturas[1])
    sesion.flush()
    renumerar(sesion, ej, "R")
    assert orden(sesion) == [(1, "1"), (2, "3")]


def test_lo_presentado_conserva_su_numero(entorno):
    sesion, ej, c = entorno
    for mes, nombre in ((2, "FEB"), (11, "NOV"), (8, "AGO")):
        factura(sesion, ej, c, mes, nombre)
    sesion.add(DeclaracionPresentada(empresa_id=ej.empresa_id, modelo="303", anio=2026, periodo=1, tipo=1))
    sesion.flush()
    plan = renumerar(sesion, ej, "R")
    assert plan.fijas == 1 and orden(sesion) == [(1, "FEB"), (2, "AGO"), (3, "NOV")]


def test_un_ejercicio_cerrado_no_se_renumera(entorno):
    sesion, ej, c = entorno
    factura(sesion, ej, c, 3, "A")
    ej.cerrado = True
    with pytest.raises(ErrorContable, match="cerrado"):
        planificar_renumeracion(sesion, ej, "R")
