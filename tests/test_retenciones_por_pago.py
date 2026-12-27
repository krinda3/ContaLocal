"""La retención se declara en el trimestre en que se paga (art. 78 del Reglamento del IRPF), no en el de la factura."""
from datetime import date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select

from contalocal.db.modelos import PRESENTADA, Banco, Cuenta, Ejercicio, Empresa, MovimientoBanco, Pago, PresentacionAeat, Vencimiento
from contalocal.servicios.cierre import abrir_ejercicio
from contalocal.servicios.extras import LineaManual, grabar_extra
from contalocal.servicios.modelo111 import calcular_111
from contalocal.servicios.pago_de_retenciones import POR_PAGO
from contalocal.servicios.vencimientos import PlazoVencimiento

D = Decimal


@pytest.fixture
def ej(sesion):
    e = Empresa(codigo=1, nombre="Prueba S.L.", nif="B12345678")
    ej = Ejercicio(anio=2025, fecha_inicio=date(2025, 1, 1), fecha_fin=date(2025, 12, 31), empresa=e)
    sesion.add_all([e, ej])
    sesion.flush()
    for codigo in ("62300000", "47510000", "41000001", "57200001"):
        sesion.add(Cuenta(empresa_id=e.id, codigo=codigo, nombre=f"CUENTA {codigo}"))
    sesion.add(Banco(empresa_id=e.id, numero=1, nombre="BANCO"))
    sesion.flush()
    return ej


def factura_de_profesional(sesion, ej, fecha):
    """1.000,00 de base y 150,00 de retención, con un vencimiento de 850,00 a favor del profesional."""
    lineas = [LineaManual("62300000", "D", D("1000.00")), LineaManual("47510000", "H", D("150.00")), LineaManual("41000001", "H", D("850.00"), vencimientos=[PlazoVencimiento(importe=D("-850.00"), fecha=fecha)])]
    grabar_extra(sesion, ej, fecha=fecha, texto="FACTURA", lineas=lineas)


def pagar(sesion, ej, fecha, importe, numero=1):
    """Paga parte del vencimiento pendiente del ejercicio `ej`."""
    v = sesion.scalars(select(Vencimiento).where(Vencimiento.ejercicio_id == ej.id)).one()
    banco = sesion.scalars(select(Banco)).one()
    sesion.add(MovimientoBanco(ejercicio_id=ej.id, banco_id=banco.id, numero=numero, fecha=fecha, pagos=[Pago(importe=-D(importe), vencimiento_id=v.id)]))
    sesion.flush()
    sesion.expire(v, ["pagos"])


def retenido(sesion, ej, periodo):
    return calcular_111(sesion, ej, periodo)[28]


def test_sin_pagar_no_se_declara_y_se_avisa(sesion, ej):
    factura_de_profesional(sesion, ej, date(2025, 3, 20))
    c = calcular_111(sesion, ej, 1)
    assert c.lineas == [] and c[28] == 0 and any("Sin pagar" in a and "150.00" in a for a in c.avisos)


def test_cada_pago_lleva_su_parte_al_trimestre_en_que_se_hace(sesion, ej):
    factura_de_profesional(sesion, ej, date(2025, 3, 20))
    pagar(sesion, ej, date(2025, 4, 5), "300.00", 1)
    pagar(sesion, ej, date(2025, 8, 1), "550.00", 2)
    assert [retenido(sesion, ej, t) for t in (1, 2, 3, 4)] == [D("0.00"), D("52.94"), D("97.06"), D("0.00")]
    linea = calcular_111(sesion, ej, 2).lineas[0]
    assert (linea.fecha, linea.fecha_documento, linea.percepcion) == (date(2025, 4, 5), date(2025, 3, 20), D("352.94"))


def test_lo_que_se_paga_al_ano_siguiente_se_declara_ese_ano(sesion, ej):
    factura_de_profesional(sesion, ej, date(2025, 12, 20))
    siguiente = abrir_ejercicio(sesion, ej).ejercicio
    pagar(sesion, siguiente, date(2026, 1, 15), "850.00")
    assert retenido(sesion, ej, 4) == D("0.00") and retenido(sesion, siguiente, 1) == D("150.00")
    # una apertura hecha antes de guardar el enlace con el vencimiento anterior se sigue igual
    for v in sesion.scalars(select(Vencimiento)):
        v.anterior_id = None
    sesion.flush()
    assert retenido(sesion, siguiente, 1) == D("150.00")


@pytest.mark.parametrize("criterio,en_el_1t,en_el_2t", [(None, "150.00", "0.00"), (POR_PAGO, "0.00", "150.00")])
def test_lo_declarado_antes_por_fecha_de_factura_no_se_repite(sesion, ej, criterio, en_el_1t, en_el_2t):
    factura_de_profesional(sesion, ej, date(2025, 3, 20))
    pagar(sesion, ej, date(2025, 4, 5), "850.00")
    sesion.add(PresentacionAeat(empresa_id=ej.empresa_id, modelo="111", anio=2025, periodo="1T", estado=PRESENTADA, criterio=criterio, presentada_en=datetime(2025, 4, 20)))
    sesion.flush()
    assert (retenido(sesion, ej, 1), retenido(sesion, ej, 2)) == (D(en_el_1t), D(en_el_2t))
