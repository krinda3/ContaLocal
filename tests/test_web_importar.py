"""Importación de facturas desde Excel por la web: formulario → vista previa → importación."""
import re
from datetime import date
from decimal import Decimal
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy import create_engine, event, select
from sqlalchemy.pool import StaticPool

from contalocal.db.modelos import Asiento, Banco, Cuenta, Ejercicio, Empresa, Factura, MovimientoBanco, Tercero, TipoIva
from contalocal.db.sesion import crear_esquema, nueva_sesion
from contalocal.web.app import crear_app
from contalocal.web.config import Configuracion

D = Decimal
BASE = "/e/prueba/2026/facturas-recibidas"
CABECERA = ["Nombre archivo", "Empresa", "CIF", "Fecha factura", "Num. factura", "Base imponible", "% IVA", "Monto IVA", "Monto total", "Ruta completa", "Fecha Contable",
            "% IVA 2", "Monto IVA 2", "% IVA 3", "Monto IVA 3", "Fecha Pago", "Concepto Pago", "Subcuenta de Pago", "Desc. Subcuenta"]


def excel(filas) -> bytes:
    libro = Workbook()
    libro.active.append(CABECERA)
    for f in filas:
        libro.active.append(f)
    sal = BytesIO()
    libro.save(sal)
    return sal.getvalue()


@pytest.fixture
def cliente(tmp_path):
    motor = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})

    @event.listens_for(motor, "connect")
    def _pragmas(conexion, _):
        conexion.execute("PRAGMA foreign_keys=ON")

    crear_esquema(motor)
    s = nueva_sesion(motor)
    emp = Empresa(codigo=2, nombre="Empresa de Prueba")
    ej = Ejercicio(anio=2026, fecha_inicio=date(2026, 1, 1), fecha_fin=date(2026, 12, 31), empresa=emp)
    s.add_all([emp, ej])
    s.flush()
    c = {k: Cuenta(empresa_id=emp.id, codigo=k, nombre=k) for k in ("41000001", "62800000", "62900000", "47200000", "55100002")}
    s.add_all(c.values())
    s.flush()
    s.add(TipoIva(empresa_id=emp.id, sentido="R", numero=1, texto="General", pct_iva=D("21.00"), cuenta_iva_id=c["47200000"].id, por_defecto=True))
    s.add(Tercero(empresa_id=emp.id, clase="P", nombre="PROVEEDOR UNO", nif="B13521992", cuenta_id=c["41000001"].id, cuenta_gasto_id=c["62800000"].id))
    s.add(Banco(empresa_id=emp.id, numero=1, clase="B", nombre="Banco Javier", cuenta_id=c["55100002"].id))
    s.commit()
    s.close()
    return TestClient(crear_app(Configuracion(datos=tmp_path / "bd", almacen=tmp_path / "almacen", motores={"prueba": motor})))


def _filas():
    return excel([
        ["", "PROVEEDOR UNO", "B-13521992", "21/07/2026", "A-1", 100, 21, 21, 121, "", "30/09/2026", None, None, None, None, "22/07/2026", "Pago A-1", "55100002", ""],
        ["", "NUEVO SA", "A99999999", "03/07/2026", "N-1", 50, 21, 10.5, 60.5, "", "30/09/2026", None, None, None, None, None, None, None, ""],
    ])


def test_el_listado_ofrece_importar_y_el_formulario_se_abre(cliente):
    assert "Importar Excel" in cliente.get(BASE).text
    assert "Importar Excel" not in cliente.get("/e/prueba/2026/movimientos").text
    f = cliente.get(f"{BASE}/importar")
    assert f.status_code == 200 and 'type="file"' in f.text and "Ver qué se importaría" in f.text
    assert cliente.get("/e/prueba/2026/movimientos/importar").status_code == 404


def test_vista_previa_e_importacion(cliente):
    vista = cliente.post(f"{BASE}/importar", files={"fichero": ("conciliacion.xlsx", _filas(), "application/vnd.ms-excel")})
    assert vista.status_code == 200 and "Importar desde «conciliacion.xlsx»" in vista.text and "Importar 2 facturas" in vista.text
    assert "Se creará el proveedor" in vista.text and 'name="gasto_A99999999"' in vista.text and "Banco Javier" in vista.text
    token = re.search(r'name="token" value="([^"]+)"', vista.text).group(1)
    # la vista previa no ha grabado nada
    s = cliente.app.state.config.sesion("prueba")
    assert s.scalar(select(Factura.id)) is None
    s.close()
    r = cliente.post(f"{BASE}/importar", data={"paso": "confirmar", "token": token, "gasto_A99999999": "62900000"})
    assert r.status_code == 200 and "Importación terminada" in r.text and "NUEVO SA (41000002)" in r.text
    s = cliente.app.state.config.sesion("prueba")
    facturas = s.scalars(select(Factura).order_by(Factura.numero)).all()
    assert [(f.numero_factura, f.total) for f in facturas] == [("N-1", D("60.50")), ("A-1", D("121.00"))]
    assert facturas[0].cuenta_contrapartida.codigo == "62900000" and len(s.scalars(select(MovimientoBanco)).all()) == 1
    s.close()
    # la vista previa se gasta: confirmar otra vez no repite nada; y un Excel igual sale todo duplicado
    assert "caducado" in cliente.post(f"{BASE}/importar", data={"paso": "confirmar", "token": token}).text
    otra = cliente.post(f"{BASE}/importar", files={"fichero": ("c.xlsx", _filas(), "application/vnd.ms-excel")})
    assert "Importar 0 facturas" in otra.text and otra.text.count("<strong>Ya existe</strong>") == 2 and "disabled" in otra.text


def test_una_subcuenta_que_no_existe_no_pierde_la_vista_previa(cliente):
    vista = cliente.post(f"{BASE}/importar", files={"fichero": ("c.xlsx", _filas(), "application/vnd.ms-excel")})
    token = re.search(r'name="token" value="([^"]+)"', vista.text).group(1)
    for _ in range(2):  # se puede insistir: la vista previa no caduca por un error
        r = cliente.post(f"{BASE}/importar", data={"paso": "confirmar", "token": token, "gasto_A99999999": "62200000"})
        assert "No se ha importado nada" in r.text and "La subcuenta 62200000 no existe" in r.text and "Importar 2 facturas" in r.text
        assert 'value="62200000"' in r.text and 'aria-invalid="true"' in r.text and token in r.text
    s = cliente.app.state.config.sesion("prueba")
    assert s.scalar(select(Factura.id)) is None
    s.close()
    assert "Importación terminada" in cliente.post(f"{BASE}/importar", data={"paso": "confirmar", "token": token, "gasto_A99999999": "62800000"}).text


def test_errores_del_fichero(cliente):
    assert "Elija el fichero" in cliente.post(f"{BASE}/importar", data={}).text
    mal = cliente.post(f"{BASE}/importar", files={"fichero": ("x.xlsx", b"no es un excel", "application/vnd.ms-excel")})
    assert "No se puede abrir el Excel" in mal.text and 'type="file"' in mal.text


@pytest.mark.parametrize("puesta, esperada", [("", "41000002"), ("400", "40000001"), ("41000050", "41000050")])
def test_se_elige_la_cuenta_del_proveedor_nuevo(cliente, puesta, esperada):
    vista = cliente.post(f"{BASE}/importar", files={"fichero": ("c.xlsx", _filas(), "application/vnd.ms-excel")})
    assert 'name="cuenta_A99999999"' in vista.text
    token = re.search(r'name="token" value="([^"]+)"', vista.text).group(1)
    r = cliente.post(f"{BASE}/importar", data={"paso": "confirmar", "token": token, "cuenta_A99999999": puesta, "gasto_A99999999": "62900000"})
    assert "Importación terminada" in r.text and f"NUEVO SA ({esperada})" in r.text


@pytest.mark.parametrize("puesta, motivo", [("4100", "no vale"), ("43000001", "empieza por 40 o 41"), ("abc", "no vale")])
def test_una_cuenta_de_proveedor_mal_puesta_no_importa_nada(cliente, puesta, motivo):
    vista = cliente.post(f"{BASE}/importar", files={"fichero": ("c.xlsx", _filas(), "application/vnd.ms-excel")})
    token = re.search(r'name="token" value="([^"]+)"', vista.text).group(1)
    r = cliente.post(f"{BASE}/importar", data={"paso": "confirmar", "token": token, "cuenta_A99999999": puesta, "gasto_A99999999": "62900000"})
    assert "No se ha importado nada" in r.text and motivo in r.text and f'value="{puesta}"' in r.text and "Importar 2 facturas" in r.text
    s = cliente.app.state.config.sesion("prueba")
    assert s.scalar(select(Factura.id)) is None
    s.close()


def test_cambiar_la_cuenta_de_las_marcadas_y_desde_la_ficha(cliente):
    vista = cliente.post(f"{BASE}/importar", files={"fichero": ("c.xlsx", _filas(), "application/vnd.ms-excel")})
    token = re.search(r'name="token" value="([^"]+)"', vista.text).group(1)
    cliente.post(f"{BASE}/importar", data={"paso": "confirmar", "token": token})
    assert "Cambiar cuenta de las marcadas" in cliente.get(BASE).text
    s = cliente.app.state.config.sesion("prueba")
    ids = [str(f.id) for f in s.scalars(select(Factura))]
    tercero = s.scalar(select(Tercero).where(Tercero.nombre == "PROVEEDOR UNO"))
    s.close()
    elegir = cliente.post(f"{BASE}/accion/cuenta", data={"ids": ids})
    assert "Nueva cuenta de gasto" in elegir.text and "2 factura(s) marcada(s)" in elegir.text
    mal = cliente.post(f"{BASE}/accion/cuenta", data={"ids": ids, "cuenta": "41000001", "tercero": ""})
    assert "No se ha cambiado nada" in mal.text and "no es una cuenta de gasto" in mal.text
    bien = cliente.post(f"{BASE}/accion/cuenta", data={"ids": ids, "cuenta": "62800000", "tercero": ""})
    assert "1 factura(s) cambiada(s)" in bien.headers["HX-Trigger"]  # la otra ya estaba en la 628
    s = cliente.app.state.config.sesion("prueba")
    assert {f.cuenta_contrapartida.codigo for f in s.scalars(select(Factura))} == {"62800000"}
    s.close()
    terceros = "/e/prueba/2026/proveedores"
    assert 'name="pasar_facturas"' in cliente.get(f"{terceros}/f/{tercero.id}").text and 'name="pasar_facturas"' not in cliente.get(f"{terceros}/nuevo").text


def test_guardar_la_ficha_con_la_casilla_pasa_las_facturas_a_la_cuenta_nueva(cliente):
    vista = cliente.post(f"{BASE}/importar", files={"fichero": ("c.xlsx", _filas(), "application/vnd.ms-excel")})
    token = re.search(r'name="token" value="([^"]+)"', vista.text).group(1)
    cliente.post(f"{BASE}/importar", data={"paso": "confirmar", "token": token})  # crea la 41000002 y paga la factura A-1
    s = cliente.app.state.config.sesion("prueba")
    tercero = s.scalar(select(Tercero).where(Tercero.nombre == "PROVEEDOR UNO")).id
    s.close()
    r = cliente.post("/e/prueba/2026/proveedores/guardar", data={"id": str(tercero), "nombre": "PROVEEDOR UNO", "nif": "B13521992", "cuenta": "41000002", "cuenta_gasto": "62800000",
                                                              "pct_iva_deducible": "100", "pasar_facturas": "on"})
    assert r.status_code == 200 and "error" not in r.headers.get("HX-Trigger", ""), r.text[:600]
    s = cliente.app.state.config.sesion("prueba")
    factura = s.scalar(select(Factura).where(Factura.numero_factura == "A-1"))
    assert factura.cuenta_tercero.codigo == "41000002"
    apuntes = {a.cuenta.codigo for m in s.scalars(select(Asiento)) for a in m.apuntes}
    assert "41000001" not in apuntes
    s.close()


def test_renumerar_por_fecha_desde_el_listado(cliente):
    vista = cliente.post(f"{BASE}/importar", files={"fichero": ("c.xlsx", _filas(), "application/vnd.ms-excel")})
    token = re.search(r'name="token" value="([^"]+)"', vista.text).group(1)
    cliente.post(f"{BASE}/importar", data={"paso": "confirmar", "token": token})  # N-1 (3/07) y A-1 (21/07): ya van por fecha
    assert "Renumerar por fecha" in cliente.get(BASE).text
    assert "no hay nada que cambiar" in cliente.get(f"{BASE}/accion/renumerar").text
    s = cliente.app.state.config.sesion("prueba")
    primera = s.scalar(select(Factura).where(Factura.numero_factura == "N-1"))
    primera.numero = 7  # la desordenamos
    for a in s.scalars(select(Asiento).where(Asiento.tipo == 2, Asiento.numero == 1)):
        a.numero = 7
    s.commit()
    s.close()
    previa = cliente.get(f"{BASE}/accion/renumerar").text
    assert "cambian de número" in previa and "N-1" in previa
    r = cliente.post(f"{BASE}/accion/renumerar", data={"confirmar": "1"})
    assert "factura(s) renumerada(s)" in r.headers["HX-Trigger"]
    s = cliente.app.state.config.sesion("prueba")
    assert [f.numero_factura for f in s.scalars(select(Factura).order_by(Factura.numero))] == ["N-1", "A-1"]
    s.close()


def test_una_emitida_con_retencion_a_mano(cliente):
    s = cliente.app.state.config.sesion("prueba")
    emp = s.scalar(select(Empresa.id))
    for codigo in ("43000001", "47300000", "47700000", "70500000"):
        s.add(Cuenta(empresa_id=emp, codigo=codigo, nombre=codigo))
    s.commit()
    s.close()
    datos = {"fecha_contable": "010726", "numero_factura": "E-1", "cuenta_tercero": "43000001", "contrapartida": "70500000", "iva-0-base": "1000,00", "iva-0-pct": "21,00", "iva-0-cuota": "210,00",
             "iva-0-cuenta": "47700000", "iva-0-deducible": "on", "aj-0-cuenta": "47300000", "aj-0-importe": "-150", "aj-0-contra": "I", "plazos_auto": "1"}  # mal signo y mala contrapartida: se corrigen solos
    r = cliente.post("/e/prueba/2026/facturas-emitidas/guardar", data=datos)
    assert r.status_code == 200
    s = cliente.app.state.config.sesion("prueba")
    f = s.scalar(select(Factura).where(Factura.sentido == "E"))
    assert f is not None, r.text[:900]
    assert f.total == D("1210.00") and [(a.importe, a.contra) for a in f.ajustes] == [(D("150.00"), "C")]
    apuntes = {ap.cuenta.codigo: ap.debe - ap.haber for a in s.scalars(select(Asiento)) for ap in a.apuntes}
    assert apuntes == {"43000001": D("1060.00"), "47300000": D("150.00"), "47700000": D("-210.00"), "70500000": D("-1000.00")}
    s.close()
