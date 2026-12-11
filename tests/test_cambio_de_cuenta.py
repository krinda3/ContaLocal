"""Cambiar la cuenta de gasto o el tercero de facturas ya grabadas: asientos, pagos, ejercicios cerrados y modelos presentados."""
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select

from contalocal.db.modelos import Apunte, Asiento, Banco, Cuenta, DeclaracionPresentada, Ejercicio, Empresa, Factura, FacturaIva, Tercero
from contalocal.domain.errores import ErrorContable
from contalocal.servicios.correcciones import cambiar_proveedor_y_gasto, pasar_a_la_cuenta_del_tercero
from contalocal.servicios.facturas import grabar_factura
from contalocal.servicios.tesoreria import LineaPago, registrar_movimiento
from contalocal.servicios.vencimientos import definir_vencimientos, plazos_por_defecto

D = Decimal


@pytest.fixture
def entorno(sesion):
    emp = Empresa(codigo=2, nombre="Empresa A")
    ej = Ejercicio(anio=2026, fecha_inicio=date(2026, 1, 1), fecha_fin=date(2026, 12, 31), empresa=emp)
    sesion.add_all([emp, ej])
    sesion.flush()
    c = {k: Cuenta(empresa_id=emp.id, codigo=k, nombre=k) for k in ("41000001", "41000002", "43000001", "47200000", "47700000", "55100001", "62800000", "62900000", "70500000", "70500001")}
    sesion.add_all(c.values())
    sesion.flush()
    uno = Tercero(empresa_id=emp.id, clase="P", nombre="UNO", cuenta_id=c["41000001"].id, cuenta_gasto_id=c["62900000"].id)
    cliente = Tercero(empresa_id=emp.id, clase="C", nombre="CLIENTE", cuenta_id=c["43000001"].id)
    banco = Banco(empresa_id=emp.id, numero=1, clase="B", nombre="Socio", cuenta_id=c["55100001"].id)
    sesion.add_all([uno, cliente, banco])
    sesion.flush()
    return sesion, ej, c, uno, cliente, banco


def factura(sesion, ej, c, tercero, banco, sentido="R", contra="62900000", iva="47200000"):
    f = Factura(sentido=sentido, fecha_contable=date(2026, 5, 3), fecha_factura=date(2026, 5, 3), numero_factura="A-1", tercero_id=tercero.id, cuenta_tercero_id=tercero.cuenta_id,
                cuenta_contrapartida_id=c[contra].id, total=D("121.00"), ivas=[FacturaIva(base=D("100.00"), pct_iva=D("21.00"), cuota_iva=D("21.00"), cuenta_iva_id=c[iva].id)])
    grabar_factura(sesion, ej, f)
    (v,) = definir_vencimientos(sesion, ej, f, plazos_por_defecto(f))
    registrar_movimiento(sesion, ej, banco, date(2026, 5, 4), [LineaPago(importe=D("-121.00" if sentido == "R" else "121.00"), vencimiento=v)], texto="pago")
    return f


def saldos(sesion):
    total: dict[str, Decimal] = {}
    for a in sesion.scalars(select(Apunte)):
        total[a.cuenta.codigo] = total.get(a.cuenta.codigo, D("0")) + a.debe - a.haber
    return {k: v for k, v in total.items() if v}


def test_cambiar_la_cuenta_de_gasto(entorno):
    sesion, ej, c, uno, _, banco = entorno
    f = factura(sesion, ej, c, uno, banco)
    assert cambiar_proveedor_y_gasto(sesion, ej, f, gasto=c["62800000"])
    assert saldos(sesion) == {"62800000": D("100.00"), "47200000": D("21.00"), "55100001": D("-121.00")}
    assert not cambiar_proveedor_y_gasto(sesion, ej, f, gasto=c["62800000"])


def test_cambiar_la_cuenta_del_proveedor_en_su_ficha_mueve_tambien_los_pagos(entorno):
    sesion, ej, c, uno, _, banco = entorno
    factura(sesion, ej, c, uno, banco)
    uno.cuenta_id = c["41000002"].id
    sesion.flush()
    assert pasar_a_la_cuenta_del_tercero(sesion, uno) == 1
    cuentas = {a.cuenta.codigo for a in sesion.scalars(select(Apunte))}
    assert "41000001" not in cuentas and "41000002" in cuentas
    assert saldos(sesion) == {"62900000": D("100.00"), "47200000": D("21.00"), "55100001": D("-121.00")}
    assert len(sesion.scalars(select(Asiento)).all()) == 2


def test_tambien_las_emitidas(entorno):
    sesion, ej, c, _, cliente, banco = entorno
    f = factura(sesion, ej, c, cliente, banco, "E", "70500000", "47700000")
    assert cambiar_proveedor_y_gasto(sesion, ej, f, gasto=c["70500001"])
    assert saldos(sesion) == {"70500001": D("-100.00"), "47700000": D("-21.00"), "55100001": D("121.00")}


def test_no_se_toca_un_ejercicio_cerrado_ni_un_347_presentado(entorno):
    sesion, ej, c, uno, _, banco = entorno
    f = factura(sesion, ej, c, uno, banco)
    otro = Tercero(empresa_id=ej.empresa_id, clase="P", nombre="DOS", cuenta_id=c["41000002"].id)
    sesion.add(otro)
    sesion.add(DeclaracionPresentada(empresa_id=ej.empresa_id, modelo="347", anio=2026, periodo=0, tipo=1))
    sesion.flush()
    with pytest.raises(ErrorContable, match="347"):
        cambiar_proveedor_y_gasto(sesion, ej, f, tercero=otro)
    assert cambiar_proveedor_y_gasto(sesion, ej, f, gasto=c["62800000"])  # la cuenta de gasto no afecta al 347
    ej.cerrado = True
    with pytest.raises(ErrorContable, match="cerrado"):
        cambiar_proveedor_y_gasto(sesion, ej, f, gasto=c["62900000"])
