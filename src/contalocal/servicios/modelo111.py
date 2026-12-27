"""Modelo 111 (retenciones e ingresos a cuenta del IRPF): cálculo del trimestre desde los libros.

Regla seguida (la de las declaraciones presentadas hasta ahora, comprobada con `tools/comparar_111.py`):

- **Retención practicada** = abono neto a las cuentas 4751 (Hacienda Pública acreedora por retenciones practicadas) en los asientos **del trimestre** que no son de apertura, cierre,
  regularización ni de liquidación de IVA, ni movimientos de banco (los pagos a Hacienda cargan la 4751 y no cuentan).
- **Percepción** = el rendimiento sobre el que se retiene. Si el asiento es el de una factura recibida: la **base imponible, sin IVA** ni recargo de equivalencia. La **compensación** del régimen
  especial agrario (12 % y 10,5 %, o proveedor marcado como REAGP) no es IVA y **sí** forma parte de la percepción. Sin factura (apunte a mano) no se sabe qué parte es IVA: se toma lo devengado
  a favor del perceptor antes de retener (abono neto a sus cuentas 40 y 41 más la retención).
- **Rectificativas**: la retención negativa de una factura recibida **resta** en su trimestre (un abono a la 4751 a mano no: sería el pago a Hacienda). Si en el trimestre se resta más de lo retenido,
  las casillas salen a cero y se avisa: el 111 no admite importes negativos.
- **Nóminas** (rendimientos del trabajo, casillas 01-03): el asiento que carga la **640** (sueldos). La percepción es el sueldo **bruto** cargado a la 640; la retención, lo abonado a la 4751; cada subcuenta
  **465** (remuneraciones pendientes de pago) es un trabajador. Cuentan también las nóminas sin retención (son rentas sujetas) y las pagadas en un movimiento de banco.
- **Perceptores** = cuentas de acreedor distintas en esos asientos, sin contar las que quedan a cero.
- Lo demás se declara como **actividades económicas, rendimientos dinerarios** (casillas 07, 08 y 09): profesionales, agricultores y ganaderos. Si aparecen premios
  u otras claves habrá que distinguirlas (casillas 13-15…): el cálculo lo avisa cuando el porcentaje de retención no es uno de los habituales (1, 2, 7 y 15 %).
- **28** = suma de retenciones (03 + 09) · **29** = resultado de anteriores declaraciones (sólo en una complementaria) · **30** = resultado a ingresar = 28 − 29. Sin retenciones, el trimestre se presenta
  **negativa / sin actividad** (tipo N), que es lo habitual.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from contalocal.db.modelos import Apunte, Asiento, Cuenta, Ejercicio, Factura, Tercero
from contalocal.domain.errores import ErrorContable
from contalocal.servicios.pago_de_retenciones import asientos_con, repartir
from contalocal.servicios.modelo303 import periodo_de_fechas
from contalocal.servicios.modelo390 import COMPENSACION_AGRARIA

CERO = Decimal("0.00")
SUBTIPOS_QUE_NO_SON_OPERACIONES = ("A", "P", "R", "Z")
TIPO_TESORERIA = 3
PORCENTAJES_HABITUALES = (Decimal("1"), Decimal("2"), Decimal("7"), Decimal("15"))  # ganaderos (1 y 2), agricultores (2), profesionales nuevos (7) y profesionales (15)
MARGEN_DE_REDONDEO = Decimal("0.02")
TIPO_RECIBIDAS = 2  # los asientos de facturas recibidas llevan de número el de la factura
CUENTA_DE_SUELDOS = "640"
CUENTA_DE_PAGO_DE_NOMINA = "465"  # una subcuenta por trabajador
CUENTA_DE_ALQUILERES = "621"  # arrendamientos y cánones: sus retenciones van al modelo 115 (`servicios/modelo115.py`), no al 111


def es_nomina(asiento) -> bool:
    return any(ap.cuenta.codigo.startswith(CUENTA_DE_SUELDOS) and ap.debe != ap.haber for ap in asiento.apuntes)


def es_de_alquiler(asiento) -> bool:
    return any(ap.cuenta.codigo.startswith(CUENTA_DE_ALQUILERES) and ap.debe != ap.haber for ap in asiento.apuntes)


@dataclass
class Linea111:
    """Una retención practicada: de dónde sale cada importe."""

    asiento: str
    fecha: date
    cuenta: str
    perceptor: str
    nif: str | None
    percepcion: Decimal
    retencion: Decimal
    trabajo: bool = False  # nómina: casillas 01-03
    fecha_documento: date | None = None  # la del asiento; `fecha` es la del pago
    sin_vencimiento: bool = False  # no consta cuándo se pagó: `fecha` es la del asiento

    @property
    def porcentaje(self) -> Decimal:
        return (self.retencion / self.percepcion * 100).quantize(Decimal("0.01")) if self.percepcion else CERO

    @property
    def porcentaje_habitual(self) -> bool:
        return any(abs(self.percepcion * p / 100 - self.retencion) <= MARGEN_DE_REDONDEO for p in PORCENTAJES_HABITUALES)


@dataclass
class Calculo111:
    anio: int
    periodo: int
    desde: date
    hasta: date
    casillas: dict[int, Decimal] = field(default_factory=dict)
    lineas: list[Linea111] = field(default_factory=list)
    avisos: list[str] = field(default_factory=list)

    def __getitem__(self, casilla: int) -> Decimal:
        return self.casillas.get(casilla, CERO)


def _dec(v) -> Decimal:
    return Decimal(v).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def factura_del_asiento(sesion: Session, asiento: Asiento) -> Factura | None:
    if asiento.tipo != TIPO_RECIBIDAS:
        return None
    return sesion.scalar(select(Factura).where(Factura.ejercicio_id == asiento.ejercicio_id, Factura.sentido == "R", Factura.numero == asiento.numero))


def base_de_retencion(factura: Factura) -> Decimal | None:
    """Bases de la factura, más la compensación agraria (que no es IVA). `None` si la factura no tiene desglose."""
    if not factura.ivas:
        return None
    reagp = bool(factura.tercero and factura.tercero.reagp)
    return sum((i.base + (i.cuota_iva if reagp or i.pct_iva in COMPENSACION_AGRARIA else CERO) for i in factura.ivas), CERO)


def perceptores_con_importe(lineas) -> set[str]:
    """Cuentas cuya retención no queda a cero (una factura anulada por su rectificativa no hace perceptor)."""
    netos: dict[str, Decimal] = defaultdict(lambda: CERO)
    for l in lineas:
        netos[l.cuenta] += l.percepcion if getattr(l, "trabajo", False) else l.retencion  # una nómina sin retención también hace perceptor
    return {cuenta for cuenta, neto in netos.items() if neto}


def aviso_de_negativo(modelo: str, importe: Decimal) -> str:
    return (f"Las rectificativas restan {importe} más de lo retenido en el trimestre. El {modelo} no admite importes negativos y sale a cero: lo ingresado de más se recupera pidiendo "
            "la rectificación de la declaración en que se ingresó (consúltelo con su asesor)")


def lineas_de_nomina(sesion: Session, ejercicio: Ejercicio, asiento: Asiento, retencion: Decimal) -> list[Linea111]:
    """Una línea por trabajador (subcuenta 465) del asiento de nómina; con varios, bruto y retención se reparten según lo que se abona a cada uno."""
    bruto = sum((ap.debe - ap.haber for ap in asiento.apuntes if ap.cuenta.codigo.startswith(CUENTA_DE_SUELDOS)), CERO)
    netos: dict[str, Decimal] = defaultdict(lambda: CERO)
    for ap in asiento.apuntes:
        if ap.cuenta.codigo.startswith(CUENTA_DE_PAGO_DE_NOMINA):
            netos[ap.cuenta.codigo] += ap.haber - ap.debe
    netos = {c: n for c, n in netos.items() if n} or {"": Decimal(1)}
    total, resto_bruto, resto_retencion = sum(netos.values(), CERO), _dec(bruto), _dec(retencion)
    lineas = []
    for i, (cuenta, neto) in enumerate(netos.items()):
        ultimo = i == len(netos) - 1 or not total
        parte_bruto = resto_bruto if ultimo else _dec(bruto * neto / total)
        parte_retencion = resto_retencion if ultimo else _dec(retencion * neto / total)
        resto_bruto, resto_retencion = resto_bruto - parte_bruto, resto_retencion - parte_retencion
        cuenta_db = sesion.scalar(select(Cuenta).where(Cuenta.empresa_id == ejercicio.empresa_id, Cuenta.codigo == cuenta)) if cuenta else None
        tercero = sesion.scalar(select(Tercero).where(Tercero.cuenta_id == cuenta_db.id)) if cuenta_db else None
        nombre = tercero.nombre if tercero else cuenta_db.nombre if cuenta_db else "(sin subcuenta 465)"
        lineas.append(Linea111(asiento.identificador, asiento.fecha, cuenta, nombre, tercero.nif if tercero else None, parte_bruto, parte_retencion, trabajo=True))
        if not total:
            break
    return lineas


def calcular_111(sesion: Session, ejercicio: Ejercicio, periodo: int, *, anterior_30: Decimal | None = None) -> Calculo111:
    """Casillas del 111 del trimestre. Con `anterior_30` (resultado a ingresar de la declaración que se complementa) se rellena la casilla 29 con su signo cambiado."""
    desde, hasta = periodo_de_fechas(ejercicio.anio, periodo)
    c = Calculo111(ejercicio.anio, periodo, desde, hasta)
    asientos = asientos_con(sesion, ejercicio.empresa_id, ("4751", CUENTA_DE_SUELDOS), SUBTIPOS_QUE_NO_SON_OPERACIONES)
    documentos: list = []  # (línea, asiento, factura) de las retenciones que se declaran al pagar
    lineas_de_factura: dict[tuple[int, str], Linea111] = {}  # una factura puede repartirse en varios asientos: su base cuenta una sola vez
    for a in asientos:
        retencion = sum((ap.haber - ap.debe for ap in a.apuntes if ap.cuenta.codigo.startswith("4751")), CERO)
        if es_nomina(a):
            if desde <= a.fecha <= hasta:
                c.lineas += lineas_de_nomina(sesion, ejercicio, a, retencion)
            continue
        if a.tipo == TIPO_TESORERIA:  # un movimiento de banco sólo cuenta si es una nómina
            continue
        if not retencion or (retencion < 0 and factura_del_asiento(sesion, a) is None):  # en negativo sólo restan las rectificativas, no los pagos
            continue
        if es_de_alquiler(a):  # retención de un alquiler: va al 115
            continue
        acreedores: dict[str, Decimal] = defaultdict(lambda: CERO)
        for ap in a.apuntes:
            if ap.cuenta.codigo.startswith(("40", "41")):
                acreedores[ap.cuenta.codigo] += ap.haber - ap.debe
        if not acreedores:
            if desde <= a.fecha <= hasta:
                c.avisos.append(f"El asiento {a.identificador} retiene {retencion} pero no tiene ninguna cuenta de acreedor (40 o 41): no se sabe quién es el perceptor")
            continue
        total_acreedores = sum(acreedores.values(), CERO)
        factura = factura_del_asiento(sesion, a)
        base = base_de_retencion(factura) if factura is not None else None
        for cuenta, neto in acreedores.items():
            parte = (retencion * neto / total_acreedores) if total_acreedores else retencion / len(acreedores)  # reparto si hay varios perceptores en el asiento
            cuenta_db = sesion.scalar(select(Cuenta).where(Cuenta.empresa_id == ejercicio.empresa_id, Cuenta.codigo == cuenta))
            tercero = sesion.scalar(select(Tercero).where(Tercero.cuenta_id == cuenta_db.id)) if cuenta_db else None
            if base is None:
                percepcion = neto + parte
            else:
                percepcion = base * (parte / retencion)
                anterior = lineas_de_factura.get((factura.id, cuenta))
                if anterior is not None:
                    anterior.retencion += _dec(parte)
                    continue
            documentos.append((Linea111(a.identificador, a.fecha, cuenta, (tercero.nombre if tercero else cuenta_db.nombre if cuenta_db else cuenta), tercero.nif if tercero else None,
                                        _dec(percepcion), _dec(parte)), a, factura))
            if base is not None:
                lineas_de_factura[(factura.id, cuenta)] = documentos[-1][0]
    c.lineas += repartir(sesion, ejercicio, "111", documentos, ("percepcion", "retencion"), desde, hasta, c.avisos)
    retenciones = CERO
    for trabajo, (perceptores, percepciones, retenido) in ((True, (1, 2, 3)), (False, (7, 8, 9))):
        lineas = [l for l in c.lineas if l.trabajo is trabajo]
        importe = sum((l.retencion for l in lineas), CERO)
        if importe < 0:
            c.avisos.append(aviso_de_negativo("111", -importe))
            continue
        percibido = sum((l.percepcion for l in lineas), CERO)
        if not (importe or (trabajo and percibido > 0)):
            continue
        c.casillas[perceptores] = Decimal(len(perceptores_con_importe(lineas)))
        c.casillas[percepciones] = percibido
        c.casillas[retenido] = importe
        retenciones += importe
    c.casillas[28] = retenciones
    if anterior_30 is not None and anterior_30:
        c.casillas[29] = -_dec(anterior_30)
    c.casillas[30] = _dec(retenciones + c[29])
    if any(l.trabajo and l.cuenta in ("", "46500000") for l in c.lineas):
        c.avisos.append("Hay nóminas sin una subcuenta 465 por trabajador: compruebe el número de perceptores de la casilla 01")
    for l in c.lineas:
        if not l.trabajo and not l.porcentaje_habitual:
            c.avisos.append(f"{l.perceptor} ({l.asiento}): la retención es el {l.porcentaje} % de la percepción y lo habitual es el 1, 2, 7 o 15 %: ¿es otro tipo de rendimiento (nómina, premio…) que va a otras casillas?")
    if any(not l.nif and not l.trabajo for l in c.lineas):
        c.avisos.append("Hay perceptores sin NIF en su ficha: hará falta para el modelo 190 (resumen anual)")
    return c
