"""Volver a cargar el Excel del trimestre corregido: lo que no está contabilizado toma los datos nuevos y conserva lo elegido en el programa."""
from datetime import date
from decimal import Decimal as D
from io import BytesIO

from openpyxl import Workbook
from sqlalchemy import select

from contalocal.db.modelos import Ejercicio, Empresa, FacturaTrimestre
from contalocal.servicios import trimestre as tri


def _excel(base, pct_irpf, cuota_irpf, total=850, veces=1):
    libro = Workbook()
    hoja = libro.active
    hoja.append(["Empresa", "CIF", "Fecha factura", "Num factura", "Base imponible", "IVA", "Monto IVA", "IRPF", "Cuota IRPF", "Monto total"])
    for _ in range(veces):
        hoja.append(["ASESOR", "11111111H", "10/10/2026", "A-1", base, None, None, pct_irpf, cuota_irpf, total])
    salida = BytesIO()
    libro.save(salida)
    return salida.getvalue()


def test_recargar_el_excel_corregido(sesion):
    empresa = Empresa(codigo=1, nombre="Empresa de Prueba", nif="B12345678")
    sesion.add_all([empresa, Ejercicio(anio=2026, fecha_inicio=date(2026, 1, 1), fecha_fin=date(2026, 12, 31), empresa=empresa)])
    sesion.flush()

    tri.cargar_recibidas(sesion, empresa.id, "mal.xlsx", _excel(1000, None, None))
    factura = sesion.scalar(select(FacturaTrimestre))
    factura.crear_proveedor = True

    igual = tri.cargar_recibidas(sesion, empresa.id, "mal.xlsx", _excel(1000, None, None))
    assert (igual.repetidas, igual.actualizadas, igual.nuevas) == (1, 0, 0)

    corregida = tri.cargar_recibidas(sesion, empresa.id, "bien.xlsx", _excel(1000, 15, 150))
    assert (corregida.actualizadas, corregida.nuevas) == (1, 0)
    assert (factura.irpf_cuota, factura.fichero, factura.crear_proveedor) == (D("150"), "bien.xlsx", True)

    tri.descartar(sesion, empresa.id, [factura.id])
    vuelta = tri.cargar_recibidas(sesion, empresa.id, "otra.xlsx", _excel(900, 15, 135))
    assert (vuelta.recuperadas, vuelta.actualizadas) == (1, 0)
    assert (factura.descartada, factura.base, factura.irpf_cuota) == (False, D("900"), D("135"))

    repetida = tri.cargar_recibidas(sesion, empresa.id, "dos.xlsx", _excel(900, 15, 135, veces=2))
    assert (repetida.repetidas, repetida.actualizadas) == (2, 0)

    factura.descartada, factura.descartada_por = True, "duplicada"
    quitada = tri.cargar_recibidas(sesion, empresa.id, "bien.xlsx", _excel(1000, 15, 150))
    assert quitada.repetidas == 1 and factura.base == D("900") and factura.descartada
