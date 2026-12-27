"""Cálculo del 111 desde los libros: retenciones de la 4751 por trimestre, perceptores y percepciones."""
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select

from contalocal.db.modelos import Cuenta, Ejercicio, Empresa, Factura, FacturaAjuste, FacturaIva, Tercero
from contalocal.servicios.asientos import LineaAsiento, grabar_asiento
from contalocal.servicios.facturas import grabar_factura
from contalocal.servicios.modelo190 import calcular_190
from contalocal.servicios.presentacion190 import controlar_190
from contalocal.servicios.modelo111 import calcular_111
from contalocal.servicios.modelo115 import calcular_115
from contalocal.servicios.modelo190 import calcular_190

D = Decimal


@pytest.fixture
def ej(sesion):
    e = Empresa(codigo=1, nombre="Prueba S.L.", nif="B12345678")
    ej = Ejercicio(anio=2026, fecha_inicio=date(2026, 1, 1), fecha_fin=date(2026, 12, 31), empresa=e)
    sesion.add_all([e, ej])
    sesion.flush()
    for codigo, nombre in (("62300000", "SERVICIOS"), ("47200000", "IVA SOPORTADO"), ("47510000", "H.P. ACREEDORA POR RETENCIONES"), ("41000132", "AGRICULTOR UNO"), ("41000133", "AGRICULTOR DOS"),
                           ("57200001", "BANCO"), ("62900000", "OTROS")):
        sesion.add(Cuenta(empresa_id=e.id, codigo=codigo, nombre=nombre))
    sesion.flush()
    for codigo, nif in (("41000132", "12345678Z"), ("41000133", None)):
        cuenta = sesion.scalars(select(Cuenta).where(Cuenta.codigo == codigo)).one()
        sesion.add(Tercero(empresa_id=e.id, clase="P", nombre=cuenta.nombre, nif=nif, cuenta_id=cuenta.id))
    sesion.flush()
    return ej


def asiento(sesion, ej, fecha, lineas, *, tipo=4, numero=None, subtipo=None):
    return grabar_asiento(sesion, ej, tipo=tipo, numero=numero or len(sesion.scalars(select(Cuenta)).all()) * 100 + int(fecha.strftime("%m%d")), sub=0, fecha=fecha, concepto="prueba",
                          subtipo=subtipo, lineas=[LineaAsiento(c, D(i)) for c, i in lineas])


def compra_a_agricultor(sesion, ej, fecha, cuenta, base, iva, retencion, numero):
    """Como se contabiliza en la empresa: el proveedor se abona por el total y se le carga la retención."""
    total = D(base) + D(iva)
    return asiento(sesion, ej, fecha, [("62300000", base), ("47200000", iva), ("47510000", f"-{retencion}"), (cuenta, retencion), (cuenta, f"-{total}")], tipo=2, numero=numero)


def test_un_trimestre_sin_retenciones_es_sin_actividad(sesion, ej):
    c = calcular_111(sesion, ej, 1)
    assert c.casillas == {28: D("0.00"), 30: D("0.00")} and c.lineas == [] and c.avisos == []


def test_las_retenciones_del_trimestre_van_a_actividades_economicas(sesion, ej):
    compra_a_agricultor(sesion, ej, date(2026, 11, 2), "41000132", "865.22", "103.83", "19.38", 78)
    compra_a_agricultor(sesion, ej, date(2026, 12, 10), "41000133", "576.00", "69.12", "12.90", 94)
    c = calcular_111(sesion, ej, 4)
    assert (c[7], c[8], c[9], c[28], c[30]) == (D("2"), D("1614.17"), D("32.28"), D("32.28"), D("32.28"))  # dos perceptores; 969,05 + 645,12 de percepciones
    assert [(l.perceptor, l.percepcion, l.retencion, l.porcentaje) for l in c.lineas] == [("AGRICULTOR UNO", D("969.05"), D("19.38"), D("2.00")), ("AGRICULTOR DOS", D("645.12"), D("12.90"), D("2.00"))]
    assert c.avisos == ["Hay perceptores sin NIF en su ficha: hará falta para el modelo 190 (resumen anual)"]
    assert calcular_111(sesion, ej, 3).casillas == {28: D("0.00"), 30: D("0.00")}  # en otro trimestre no cuentan


def test_un_mismo_perceptor_cuenta_una_vez(sesion, ej):
    compra_a_agricultor(sesion, ej, date(2026, 11, 2), "41000132", "100.00", "12.00", "2.24", 1)
    compra_a_agricultor(sesion, ej, date(2026, 11, 20), "41000132", "200.00", "24.00", "4.48", 2)
    c = calcular_111(sesion, ej, 4)
    assert (c[7], c[8], c[9]) == (D("1"), D("336.00"), D("6.72"))


def test_el_pago_a_hacienda_la_apertura_y_el_cierre_no_cuentan_como_retencion(sesion, ej):
    compra_a_agricultor(sesion, ej, date(2026, 11, 2), "41000132", "100.00", "12.00", "2.24", 1)
    asiento(sesion, ej, date(2026, 12, 20), [("47510000", "2.24"), ("57200001", "-2.24")], tipo=3, numero=5)  # el ingreso: carga la 4751
    asiento(sesion, ej, date(2026, 10, 1), [("47510000", "-50.00"), ("62900000", "50.00")], numero=6, subtipo="A")  # apertura con saldo de la 4751
    asiento(sesion, ej, date(2026, 12, 31), [("47510000", "-9.00"), ("62900000", "9.00")], numero=7, subtipo="Z")
    c = calcular_111(sesion, ej, 4)
    assert (c[9], c[28]) == (D("2.24"), D("2.24")) and len(c.lineas) == 1


def test_avisa_si_la_retencion_no_es_la_habitual(sesion, ej):
    compra_a_agricultor(sesion, ej, date(2026, 11, 2), "41000132", "1000.00", "0.00", "190.00", 1)  # un 19 %: no es de actividades
    assert any("19.00 %" in a and "15 %" in a for a in calcular_111(sesion, ej, 4).avisos)


def test_una_retencion_sin_acreedor_no_se_inventa_perceptor(sesion, ej):
    asiento(sesion, ej, date(2026, 11, 2), [("62900000", "10.00"), ("47510000", "-10.00")], numero=1)
    c = calcular_111(sesion, ej, 4)
    assert c[28] == D("0.00") and any("no tiene ninguna cuenta de acreedor" in a for a in c.avisos)


def test_complementaria_resta_lo_ingresado_en_la_anterior(sesion, ej):
    compra_a_agricultor(sesion, ej, date(2026, 11, 2), "41000132", "100.00", "12.00", "2.24", 1)
    c = calcular_111(sesion, ej, 4, anterior_30=D("1.00"))
    assert (c[28], c[29], c[30]) == (D("2.24"), D("-1.00"), D("1.24"))


def factura_recibida(sesion, ej, cuenta, base, pct, cuota, retencion, *, fecha=date(2026, 11, 5), gasto="62300000"):
    cuentas = {c.codigo: c for c in sesion.scalars(select(Cuenta))}
    tercero = sesion.scalars(select(Tercero).where(Tercero.cuenta_id == cuentas[cuenta].id)).one()
    f = Factura(sentido="R", numero=0, fecha_contable=fecha, tercero_id=tercero.id, cuenta_tercero_id=cuentas[cuenta].id, cuenta_contrapartida_id=cuentas[gasto].id,
                total=D(base) + D(cuota) - D(retencion))
    f.ivas.append(FacturaIva(base=D(base), pct_iva=D(pct), cuota_iva=D(cuota), cuenta_iva_id=cuentas["47200000"].id))
    f.ajustes.append(FacturaAjuste(cuenta_id=cuentas["47510000"].id, importe=-D(retencion), contra="G"))
    grabar_factura(sesion, ej, f)
    return f


@pytest.mark.parametrize("retencion", ["150.00", "70.00"])
def test_la_percepcion_de_un_profesional_es_la_base_sin_iva(sesion, ej, retencion):
    factura_recibida(sesion, ej, "41000132", "1000.00", "21", "210.00", retencion)
    c = calcular_111(sesion, ej, 4)
    assert (c[8], c[9]) == (D("1000.00"), D(retencion)) and c.avisos == []


def test_la_compensacion_agraria_si_forma_parte_de_la_percepcion(sesion, ej):
    factura_recibida(sesion, ej, "41000132", "865.22", "12", "103.83", "19.38")
    c = calcular_111(sesion, ej, 4)
    assert (c[8], c[9]) == (D("969.05"), D("19.38")) and c.avisos == []


def rectificar(sesion, ej, base, cuota, retencion, *, cuenta="41000132", fecha=date(2026, 11, 20)):
    return factura_recibida(sesion, ej, cuenta, f"-{base}", "21", f"-{cuota}", f"-{retencion}", fecha=fecha)


def test_la_rectificativa_resta_y_no_se_cuenta_dos_veces(sesion, ej):
    factura_recibida(sesion, ej, "41000132", "1000.00", "21", "210.00", "150.00", fecha=date(2026, 5, 2))  # la que estaba mal, ya declarada en el 2T
    rectificar(sesion, ej, "1000.00", "210.00", "150.00")
    factura_recibida(sesion, ej, "41000132", "1200.00", "21", "252.00", "180.00", fecha=date(2026, 11, 20))
    c = calcular_111(sesion, ej, 4)
    assert (c[7], c[8], c[9], c[30]) == (D("1"), D("200.00"), D("30.00"), D("30.00")) and c.avisos == []
    assert calcular_111(sesion, ej, 2)[9] == D("150.00")


def test_una_factura_anulada_en_el_mismo_trimestre_no_deja_perceptor(sesion, ej):
    factura_recibida(sesion, ej, "41000132", "1000.00", "21", "210.00", "150.00")
    rectificar(sesion, ej, "1000.00", "210.00", "150.00")
    c = calcular_111(sesion, ej, 4)
    assert c.casillas == {28: D("0.00"), 30: D("0.00")} and c.avisos == []
    assert calcular_190(sesion, ej).perceptores == []


def test_si_se_resta_mas_de_lo_retenido_sale_a_cero_y_avisa(sesion, ej):
    rectificar(sesion, ej, "1000.00", "210.00", "150.00")
    c = calcular_111(sesion, ej, 4)
    assert c.casillas == {28: D("0.00"), 30: D("0.00")} and any("150.00 más de lo retenido" in a for a in c.avisos)
    assert any("queda en negativo" in a for a in calcular_190(sesion, ej).avisos)


def test_la_rectificativa_de_un_alquiler_resta_en_el_115_y_no_en_el_111(sesion, ej):
    sesion.add(Cuenta(empresa_id=ej.empresa_id, codigo="62100000", nombre="ARRENDAMIENTOS"))
    sesion.flush()
    for base, cuota, ret, fecha in (("1000.00", "210.00", "190.00", date(2026, 11, 2)), ("-100.00", "-21.00", "-19.00", date(2026, 11, 20))):
        factura_recibida(sesion, ej, "41000132", base, "21", cuota, ret, fecha=fecha, gasto="62100000")
    c = calcular_115(sesion, ej, 4)
    assert (c[1], c[2], c[3]) == (D("1"), D("900.00"), D("171.00"))
    assert calcular_111(sesion, ej, 4).lineas == []


def nomina(sesion, ej, trabajadores, *, bruto, retencion, ss="63.50", tipo=4, numero=900):
    """Asiento de nómina; `trabajadores` es {subcuenta 465: líquido}."""
    for codigo in ("64000000", "47600000", *trabajadores):
        if not sesion.scalar(select(Cuenta).where(Cuenta.codigo == codigo)):
            sesion.add(Cuenta(empresa_id=ej.empresa_id, codigo=codigo, nombre=codigo))
    sesion.flush()
    lineas = [("64000000", bruto), ("47600000", f"-{ss}"), *((c, f"-{l}") for c, l in trabajadores.items())]
    if D(retencion):
        lineas.append(("47510000", f"-{retencion}"))
    return asiento(sesion, ej, date(2026, 11, 30), lineas, tipo=tipo, numero=numero)


def test_las_nominas_van_a_rendimientos_del_trabajo(sesion, ej):
    nomina(sesion, ej, {"46500001": "1200.00", "46500002": "1136.50"}, bruto="2600.00", retencion="200.00")
    compra_a_agricultor(sesion, ej, date(2026, 11, 2), "41000132", "100.00", "12.00", "2.24", 1)
    c = calcular_111(sesion, ej, 4)
    assert (c[1], c[2], c[3]) == (2, D("2600.00"), D("200.00")) and (c[7], c[8], c[9]) == (1, D("112.00"), D("2.24"))
    assert c[28] == c[30] == D("202.24") and c.avisos == []


def test_una_nomina_sin_retencion_tambien_cuenta(sesion, ej):
    nomina(sesion, ej, {"46500001": "936.50"}, bruto="1000.00", retencion="0")
    c = calcular_111(sesion, ej, 4)
    assert (c[1], c[2], c[3], c[30]) == (1, D("1000.00"), D("0.00"), D("0.00"))


def test_avisa_si_la_nomina_no_distingue_trabajadores(sesion, ej):
    nomina(sesion, ej, {"46500000": "836.50"}, bruto="1000.00", retencion="100.00")
    assert any("casilla 01" in a for a in calcular_111(sesion, ej, 4).avisos)


def test_las_nominas_no_entran_en_el_190_y_se_avisa(sesion, ej):
    nomina(sesion, ej, {"46500001": "836.50"}, bruto="1000.00", retencion="100.00")
    c = calcular_190(sesion, ej)
    assert c.perceptores == [] and c.nominas == D("1000.00") and any("clave A" in a for a in c.avisos)
    assert "nominas_sin_implementar" in {h.codigo for h in controlar_190(sesion, ej, c)}
