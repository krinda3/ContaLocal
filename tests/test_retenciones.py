"""Listado de retenciones de IRPF por tercero: lo practicado a proveedores (4751) y lo soportado de clientes (473)."""
from datetime import date
from decimal import Decimal as D

from fastapi.testclient import TestClient

from contalocal.db.modelos import Cuenta, Ejercicio, Empresa, Factura, FacturaAjuste, FacturaIva, Tercero
from contalocal.db.sesion import crear_esquema, crear_motor, nueva_sesion
from contalocal.servicios.retenciones import retenciones_por_tercero
from contalocal.web.app import crear_app
from contalocal.web.config import Configuracion


def test_acumula_por_tercero_sin_mezclar_practicadas_y_soportadas(tmp_path):
    (tmp_path / "bd").mkdir()
    motor = crear_motor(tmp_path / "bd" / "prueba.sqlite")
    crear_esquema(motor)
    s = nueva_sesion(motor)
    e = Empresa(codigo=1, nombre="Empresa de Prueba", nif="B12345678")
    ej = Ejercicio(anio=2025, fecha_inicio=date(2025, 1, 1), fecha_fin=date(2025, 12, 31), empresa=e)
    s.add_all([e, ej])
    s.flush()
    c = {k: Cuenta(empresa_id=e.id, codigo=k, nombre=k) for k in ("41000001", "43000001", "47300000", "47510000", "62100000", "62300000", "70500000")}
    s.add_all(c.values())
    s.flush()
    asesor = Tercero(empresa_id=e.id, clase="P", nombre="ASESOR", nif="11111111H", cuenta_id=c["41000001"].id)
    cliente_ = Tercero(empresa_id=e.id, clase="C", nombre="CLIENTE", nif="B22222222", cuenta_id=c["43000001"].id)
    s.add_all([asesor, cliente_])
    s.flush()

    def factura(sentido, numero, dia, tercero, contra, base, ajuste, cuenta):
        f = Factura(sentido=sentido, numero=numero, ejercicio_id=ej.id, fecha_contable=dia, fecha_factura=dia, numero_factura=f"F-{numero}", tercero_id=tercero.id,
                    cuenta_tercero_id=tercero.cuenta_id, cuenta_contrapartida_id=c[contra].id, total=D(base), notas="")
        f.ivas = [FacturaIva(base=D(base), pct_iva=D("0"), cuota_iva=D("0"), pct_recargo=D("0"), cuota_recargo=D("0"))]
        f.ajustes = [FacturaAjuste(orden=1, cuenta_id=c[cuenta].id, importe=D(ajuste), contra="G" if sentido == "R" else "C")]
        s.add(f)

    factura("R", 1, date(2025, 1, 10), asesor, "62300000", "1000", "-150", "47510000")
    factura("R", 2, date(2025, 4, 10), asesor, "62100000", "500", "-95", "47510000")
    factura("E", 1, date(2025, 2, 1), cliente_, "70500000", "2000", "300", "47300000")
    s.commit()

    practicadas, soportadas = retenciones_por_tercero(s, ej)
    assert (practicadas.nombre, practicadas.base, practicadas.retencion, practicadas.modelos) == ("ASESOR", D("1500"), D("245"), "111 y 115")
    assert (soportadas.nombre, soportadas.retencion, soportadas.modelos) == ("CLIENTE", D("300"), "")
    (solo,) = retenciones_por_tercero(s, ej, sentido="R", hasta=date(2025, 3, 31))
    assert (solo.retencion, solo.modelos) == (D("150"), "111")
    s.close()
    motor.dispose()

    cliente = TestClient(crear_app(Configuracion(datos=tmp_path / "bd", almacen=tmp_path / "almacen", copias=tmp_path / "copias")))
    base = "/e/prueba/2025/retenciones-irpf"
    assert "retenciones-irpf" in cliente.get("/e/prueba/2025").text
    tabla = cliente.get(f"{base}/tabla").text
    assert "Retenido a proveedores: 245,00 €" in tabla and "Retenido por clientes: 300,00 €" in tabla and "Totales" not in tabla
    assert "Totales" in cliente.get(f"{base}/tabla?sentido=R").text
