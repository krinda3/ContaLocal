"""Cierre del ejercicio: regularización, asiento de cierre y apertura del siguiente (el análisis interno de MGD, nº 07 §2).

Sigue `CierreContable` y `RegulIngresosGastos` de MGD:
1. **Regularización de ingresos y gastos**: salda las cuentas de los grupos de gastos (6) e ingresos (7) contra Pérdidas y
   Ganancias, que queda con el resultado. No cuenta regularizaciones ni cierres anteriores, así que se puede repetir.
2. **Asiento de cierre**: salda todas las cuentas con saldo. Exige que el Diario cuadre y que ingresos y gastos estén a cero.
3. **Apertura del ejercicio siguiente**: abre cada cuenta con el saldo que tenía **antes del cierre** y arrastra los
   vencimientos pendientes (cada uno en una línea de su cuenta, con su texto) para que sigan siendo exigibles.

`cerrar_ejercicio` lo encadena y exige una auditoría sin errores. Todo es idempotente: repetirlo sustituye los asientos.
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from contalocal.db.modelos import (
    TIPO_AUTOMATICO,
    Apunte,
    Asiento,
    Cuenta,
    Ejercicio,
    Factura,
    MovimientoBanco,
    Parametro,
    Vencimiento,
)
from contalocal.domain.errores import ErrorContable
from contalocal.domain.tesoreria import cuenta_efectiva, pendiente
from contalocal.servicios.extras import LineaManual, ResultadoExtra, eliminar_extra, grabar_extra
from contalocal.servicios.vencimientos import PlazoVencimiento

CERO = Decimal("0.00")
SUBTIPO_APERTURA, SUBTIPO_REGULARIZACION, SUBTIPO_CIERRE = "A", "R", "Z"


# ------------------------------------------------------------------------------------------------ saldos


def _parametro(sesion: Session, ejercicio: Ejercicio, clave: str, defecto: str = "") -> str:
    valor = sesion.scalar(select(Parametro.valor).where(Parametro.empresa_id == ejercicio.empresa_id, Parametro.clave == clave))
    return valor.strip() if valor and valor.strip() else defecto


def prefijos_ingresos_y_gastos(sesion: Session, ejercicio: Ejercicio) -> tuple[str, ...]:
    """Grupos de ingresos y de gastos (`G_INGRESOS`, `G_GASTOS`; por defecto 7 y 6), como prefijos de cuenta."""
    texto = f"{_parametro(sesion, ejercicio, 'G_GASTOS', '6')},{_parametro(sesion, ejercicio, 'G_INGRESOS', '7')}"
    return tuple(p.strip() for p in texto.split(",") if p.strip())


def saldos_del_ejercicio(
    sesion: Session, ejercicio: Ejercicio, *, hasta: date | None = None, excluir: tuple[str, ...] = ()
) -> dict[str, Decimal]:
    """Saldo (debe − haber) de cada cuenta con movimientos del ejercicio, sin los asientos de los subtipos `excluir`."""
    consulta = (
        select(Cuenta.codigo, func.sum(Apunte.debe), func.sum(Apunte.haber))
        .join(Apunte, Apunte.cuenta_id == Cuenta.id)
        .join(Asiento, Asiento.id == Apunte.asiento_id)
        .where(Asiento.ejercicio_id == ejercicio.id)
        .group_by(Cuenta.codigo)
    )
    if hasta is not None:
        consulta = consulta.where(Asiento.fecha <= hasta)
    if excluir:
        consulta = consulta.where(func.coalesce(Asiento.subtipo, "").not_in(excluir))
    saldos = {}
    for codigo, debe, haber in sesion.execute(consulta):
        neto = (debe or CERO) - (haber or CERO)
        if neto != 0:
            saldos[codigo] = neto
    return saldos


def _buscar(sesion: Session, ejercicio: Ejercicio, subtipo: str, fecha: date | None = None) -> Asiento | None:
    consulta = select(Asiento).where(
        Asiento.ejercicio_id == ejercicio.id, Asiento.tipo == TIPO_AUTOMATICO, Asiento.subtipo == subtipo
    )
    if fecha is not None:
        consulta = consulta.where(Asiento.fecha == fecha)
    return sesion.scalars(consulta.order_by(Asiento.numero)).first()


def _nombre(sesion: Session, ejercicio: Ejercicio, codigo: str) -> str:
    return sesion.scalars(select(Cuenta.nombre).where(Cuenta.empresa_id == ejercicio.empresa_id, Cuenta.codigo == codigo)).first() or ""


def _lineas_de(sesion: Session, ejercicio: Ejercicio, importes: dict[str, Decimal]) -> list[LineaManual]:
    """Debe primero y haber después; los importes con signo (debe +)."""
    ordenadas = sorted(importes.items(), key=lambda kv: (kv[1] < 0, kv[0]))
    return [LineaManual(c, "D" if i > 0 else "H", abs(i), _nombre(sesion, ejercicio, c)) for c, i in ordenadas if i != 0]


# ------------------------------------------------------------------------------------------------ regularización


def regularizar_ingresos_gastos(sesion: Session, ejercicio: Ejercicio, fecha: date | None = None) -> ResultadoExtra:
    """Asiento de regularización (tipo 9, subtipo R). Solo cuentan los movimientos que no son regularizaciones ni cierres."""
    fecha = fecha or ejercicio.fecha_fin
    pyg = _parametro(sesion, ejercicio, "PYG")
    if not pyg or sesion.scalar(select(func.count()).select_from(Cuenta).where(Cuenta.empresa_id == ejercicio.empresa_id, Cuenta.codigo == pyg)) == 0:
        raise ErrorContable(f"No existe la cuenta de Pérdidas y Ganancias ({pyg or 'parámetro PYG sin definir'})")
    prefijos = prefijos_ingresos_y_gastos(sesion, ejercicio)
    saldos = {
        c: s
        for c, s in saldos_del_ejercicio(sesion, ejercicio, hasta=fecha, excluir=(SUBTIPO_REGULARIZACION, SUBTIPO_CIERRE)).items()
        if c.startswith(prefijos)
    }
    existente = _buscar(sesion, ejercicio, SUBTIPO_REGULARIZACION, fecha)
    if not saldos:
        if existente is not None:  # ya no hay nada que regularizar: se quita la antigua
            eliminar_extra(sesion, ejercicio, existente)
        raise ErrorContable("No hay ingresos ni gastos que regularizar")
    importes = {c: -s for c, s in saldos.items()}  # cada cuenta se salda
    importes[pyg] = importes.get(pyg, CERO) + sum(saldos.values(), CERO)  # y P y G recoge el resultado
    return grabar_extra(
        sesion, ejercicio, fecha=fecha, texto="REGUL. DE INGRESOS Y GASTOS", lineas=_lineas_de(sesion, ejercicio, importes),
        numero=existente.numero if existente else None, tipo=TIPO_AUTOMATICO, subtipo=SUBTIPO_REGULARIZACION,
    )


# ------------------------------------------------------------------------------------------------ cierre


def asiento_de_cierre(sesion: Session, ejercicio: Ejercicio, fecha: date | None = None) -> ResultadoExtra:
    """Asiento de cierre (tipo 9, subtipo Z): salda todas las cuentas con saldo."""
    fecha = fecha or ejercicio.fecha_fin
    saldos = saldos_del_ejercicio(sesion, ejercicio, hasta=fecha, excluir=(SUBTIPO_CIERRE,))
    descuadre = sum(saldos.values(), CERO)
    if descuadre != 0:
        raise ErrorContable(f"El Diario está descuadrado ({descuadre}); no se puede cerrar. Ejecute la auditoría de integridad.")
    prefijos = prefijos_ingresos_y_gastos(sesion, ejercicio)
    for cuenta, saldo in sorted(saldos.items()):
        if cuenta.startswith(prefijos):
            raise ErrorContable(
                f"La cuenta {cuenta} de ingresos y gastos tiene saldo ({saldo}): probablemente está pendiente la regularización de ingresos y gastos"
            )
    if not saldos:
        raise ErrorContable("No hay saldos que cerrar")
    existente = _buscar(sesion, ejercicio, SUBTIPO_CIERRE)
    return grabar_extra(
        sesion, ejercicio, fecha=fecha, texto="ASIENTO DE CIERRE",
        lineas=_lineas_de(sesion, ejercicio, {c: -s for c, s in saldos.items()}),
        numero=existente.numero if existente else None, tipo=TIPO_AUTOMATICO, subtipo=SUBTIPO_CIERRE,
    )


# ------------------------------------------------------------------------------------------------ apertura


def _texto_de_vencimiento(v: Vencimiento) -> str:
    if v.factura is not None and v.factura.tercero is not None:
        tercero = v.factura.tercero.nombre
    elif v.apunte is not None:
        tercero = v.apunte.asiento.concepto
    else:
        tercero = ""
    return f"{v.origen_tipo} {v.origen_numero} {tercero}".strip().upper()[:64]


@dataclass
class ResultadoApertura:
    ejercicio: Ejercicio
    extra: ResultadoExtra
    vencimientos_arrastrados: int = 0
    advertencias: list[str] = field(default_factory=list)


def ejercicio_siguiente(sesion: Session, ejercicio: Ejercicio) -> Ejercicio:
    """El ejercicio que empieza el día siguiente al fin de éste; se crea si no existe."""
    inicio = date.fromordinal(ejercicio.fecha_fin.toordinal() + 1)
    existente = sesion.scalars(select(Ejercicio).where(Ejercicio.empresa_id == ejercicio.empresa_id, Ejercicio.anio == inicio.year)).first()
    if existente is not None:
        return existente
    fin = date(inicio.year, 12, 31) if inicio.month == 1 else date(inicio.year + 1, inicio.month - 1, calendar.monthrange(inicio.year + 1, inicio.month - 1)[1])
    nuevo = Ejercicio(empresa_id=ejercicio.empresa_id, anio=inicio.year, fecha_inicio=inicio, fecha_fin=fin, cerrado=False)
    sesion.add(nuevo)
    sesion.flush()
    return nuevo


def _casar_vencimientos(sesion: Session, apertura: Asiento, anteriores: list[tuple[Vencimiento, Decimal]]) -> dict[int, list[Vencimiento]]:
    """Al rehacer una apertura: qué vencimientos de la que había continúan cada vencimiento pendiente del ejercicio anterior.

    Los cobros y pagos anotados en el año nuevo cuelgan de ellos, así que se conservan los mismos registros en vez de crear otros.
    """
    viejos = sorted(sesion.scalars(select(Vencimiento).where(Vencimiento.apunte_id.in_([a.id for a in apertura.apuntes]))), key=lambda o: o.id)
    casados: dict[int, list[Vencimiento]] = {}
    libres = []
    ids = {v.id for v, _ in anteriores}
    for o in viejos:
        if o.anterior_id in ids:
            casados.setdefault(o.anterior_id, []).append(o)
        else:
            libres.append(o)
    for v, pte in anteriores:  # aperturas sin el enlace guardado: misma cuenta, fecha e importe
        if v.id in casados:
            continue
        for o in libres:
            if o.anterior_id is None and o.importe == pte and o.fecha == v.fecha and cuenta_efectiva(o).codigo == cuenta_efectiva(v).codigo:
                casados[v.id] = [o]
                libres.remove(o)
                break
    for o in libres:
        if o.pagos:
            raise ErrorContable(
                f"La apertura del {apertura.fecha.year} tiene un vencimiento de {_euros(o.importe)} (cuenta {cuenta_efectiva(o).codigo}) con cobros o pagos, "
                f"pero en {apertura.fecha.year - 1} ya no figura pendiente. Si anotó el mismo cobro o pago en los dos años, quite uno."
            )
        sesion.delete(o)
    sesion.flush()
    return casados


def _plazos_de_apertura(v: Vencimiento, pte: Decimal, viejos: list[Vencimiento]) -> list[PlazoVencimiento]:
    """Los plazos con que un vencimiento pendiente pasa a la apertura. Si ya estaba en ella se respetan sus fechas y bancos."""
    if not viejos:
        return [PlazoVencimiento(importe=pte, fecha=v.fecha, banco=v.banco_previsto, forma_pago=v.forma_pago, anterior_id=v.id)]
    importes = [o.importe for o in viejos]
    importes[-1] += pte - sum(importes, CERO)
    for o, importe in zip(viejos, importes):
        pagado = sum((p.importe for p in o.pagos), CERO)
        if pagado and (importe * pagado < 0 or abs(importe) < abs(pagado)):
            raise ErrorContable(
                f"El vencimiento {v.origen_tipo} {v.origen_numero} ya tiene {_euros(abs(pagado))} cobrados o pagados en el año siguiente y ahora solo quedarían "
                f"{_euros(abs(importe))} pendientes. Si anotó el mismo cobro o pago en los dos años, quite uno."
            )
    return [
        PlazoVencimiento(importe=importe, fecha=o.fecha, banco=o.banco_previsto, forma_pago=o.forma_pago, anterior_id=v.id, id_existente=o.id)
        for o, importe in zip(viejos, importes)
    ]


def _cambios_de_apertura(antes: dict[str, Decimal], ahora: dict[str, Decimal], anio: int) -> list[str]:
    distintas = [f"{c} (de {_euros(antes.get(c, CERO))} a {_euros(ahora.get(c, CERO))})" for c in sorted(set(antes) | set(ahora)) if antes.get(c, CERO) != ahora.get(c, CERO)]
    if not distintas:
        return []
    mas = f" y {len(distintas) - 8} más" if len(distintas) > 8 else ""
    return [f"La apertura de {anio} se ha actualizado y cambian estas cuentas: {', '.join(distintas[:8])}{mas}. Si ya aplicó el resultado o ajustó alguna en {anio}, revíselo"]


def abrir_ejercicio(sesion: Session, ejercicio: Ejercicio) -> ResultadoApertura:
    """Asiento de apertura del ejercicio siguiente (tipo 9, subtipo A, nº 1) con los vencimientos pendientes (`AsientoAperturaOtra`).

    Cada cuenta se abre con el saldo que tenía antes del cierre. Cada vencimiento pendiente va en una línea de su cuenta
    con su texto y su fecha, y la línea base de la cuenta baja en ese importe; si la cuenta no tiene saldo se compensa con
    una línea «COMPENSACION». Los vencimientos de una cuenta que acaba con saldo 0 no se pueden colgar de ningún apunte:
    se avisa.
    """
    saldos = saldos_del_ejercicio(sesion, ejercicio, excluir=(SUBTIPO_CIERRE,))
    if not saldos:
        raise ErrorContable("No hay saldos que abrir en el ejercicio siguiente")
    nuevo = ejercicio_siguiente(sesion, ejercicio)

    existente = _buscar(sesion, nuevo, SUBTIPO_APERTURA)
    anteriores = [(v, pte) for v in sesion.scalars(select(Vencimiento).where(Vencimiento.ejercicio_id == ejercicio.id).order_by(Vencimiento.id)) if (pte := pendiente(sesion, v)) != 0]
    viejos = _casar_vencimientos(sesion, existente, anteriores) if existente is not None else {}
    saldos_antes = {a.cuenta.codigo: a.debe - a.haber for a in existente.apuntes} if existente is not None else None

    base: dict[str, Decimal] = dict(saldos)
    detalle: list[tuple[str, Decimal, str, Vencimiento | None]] = []  # cuenta, importe, texto, vencimiento
    for v, pte in anteriores:
        cuenta = cuenta_efectiva(v)
        if cuenta is None:
            raise ErrorContable(f"El vencimiento {v.origen_tipo} {v.origen_numero} no tiene cuenta")
        texto = _texto_de_vencimiento(v)
        detalle.append((cuenta.codigo, pte, texto, v))
        if cuenta.codigo in saldos:
            base[cuenta.codigo] -= pte
        else:
            detalle.append((cuenta.codigo, -pte, "COMPENSACION " + texto, None))

    lineas: list[LineaManual] = []
    for cuenta, importe in base.items():
        if importe != 0:
            lineas.append(LineaManual(cuenta, "D" if importe > 0 else "H", abs(importe), _nombre(sesion, ejercicio, cuenta)))
    advertencias = []
    arrastrados = 0
    for cuenta, importe, texto, v in detalle:
        plazos = None
        if v is not None:
            plazos = _plazos_de_apertura(v, importe, viejos.get(v.id, []))
            arrastrados += 1
        lineas.append(LineaManual(cuenta, "D" if importe > 0 else "H", abs(importe), texto, plazos))

    # Cuentas que acaban en saldo 0 tras agrupar: sus vencimientos no tienen apunte al que colgarse
    neto = {c: CERO for c in {l.cuenta for l in lineas}}
    for l in lineas:
        neto[l.cuenta] += l.importe if l.dh == "D" else -l.importe
    for cuenta, n in neto.items():
        if n == 0:
            for l in lineas:
                if l.cuenta == cuenta and l.vencimientos:
                    advertencias.append(f"La cuenta {cuenta} tiene vencimientos pendientes pero su saldo de apertura es 0: no se arrastran ({l.ayuda})")
                    for p in l.vencimientos:
                        viejo = sesion.get(Vencimiento, p.id_existente) if p.id_existente else None
                        if viejo is not None:
                            if viejo.pagos:
                                raise ErrorContable(f"La cuenta {cuenta} se abriría con saldo 0 y tiene un vencimiento con cobros o pagos en {nuevo.anio}: no se puede rehacer la apertura")
                            sesion.delete(viejo)
                    sesion.flush()
                    l.vencimientos = None
                    arrastrados -= 1

    ordenadas = sorted(lineas, key=lambda l: (l.dh == "H", l.cuenta))
    extra = grabar_extra(
        sesion, nuevo, fecha=nuevo.fecha_inicio, texto="ASIENTO DE APERTURA", lineas=ordenadas,
        numero=existente.numero if existente else 1, tipo=TIPO_AUTOMATICO, subtipo=SUBTIPO_APERTURA,
    )
    # No se propagan los avisos de «los vencimientos no suman el apunte»: en una apertura es normal, porque el apunte
    # agrupa la línea base de la cuenta y las de sus vencimientos (incluso de signo contrario).
    if saldos_antes is not None:
        advertencias += _cambios_de_apertura(saldos_antes, {a.cuenta.codigo: a.debe - a.haber for a in extra.asiento.apuntes}, nuevo.anio)
    return ResultadoApertura(nuevo, extra, arrastrados, advertencias)


# ------------------------------------------------------------------------------------------------ orquestación


@dataclass
class ResultadoCierre:
    regularizacion: ResultadoExtra | None
    cierre: ResultadoExtra
    apertura: ResultadoApertura | None
    resultado: Decimal  # beneficio (positivo) o pérdida (negativo) del ejercicio
    advertencias: list[str] = field(default_factory=list)


# ------------------------------------------------------------------------------------------------ vista previa y cambios a mano


@dataclass
class LineaPropuesta:
    """Un apunte de un asiento de cierre tal como se verá, para revisarlo o cambiarlo antes de aplicarlo."""

    cuenta: str
    nombre: str
    texto: str
    debe: Decimal = CERO
    haber: Decimal = CERO
    fija: bool = False  # tiene vencimientos colgando: no se cambia


def lineas_del_asiento(sesion: Session, asiento: Asiento) -> list[LineaPropuesta]:
    con_vencimientos = set(sesion.scalars(select(Vencimiento.apunte_id).where(Vencimiento.apunte_id.in_([a.id for a in asiento.apuntes]))))
    return [LineaPropuesta(a.cuenta.codigo, a.cuenta.nombre, a.concepto or "", a.debe, a.haber, a.id in con_vencimientos) for a in sorted(asiento.apuntes, key=lambda a: a.orden)]


def proponer_cierre(sesion: Session, ejercicio: Ejercicio) -> dict[str, list[LineaPropuesta]]:
    """Los asientos que crearía el cierre, por subtipo (R regularización, Z cierre, A apertura del siguiente), **sin grabar nada**: termina con un `rollback`, así que la sesión no debe tener cambios pendientes."""
    try:
        r = cerrar_ejercicio(sesion, ejercicio, exigir_auditoria=False)
        regularizacion = r.regularizacion.asiento if r.regularizacion else _buscar(sesion, ejercicio, SUBTIPO_REGULARIZACION)
        asientos = {SUBTIPO_REGULARIZACION: regularizacion, SUBTIPO_CIERRE: r.cierre.asiento, SUBTIPO_APERTURA: r.apertura.extra.asiento}
        return {subtipo: lineas_del_asiento(sesion, a) for subtipo, a in asientos.items() if a is not None}
    finally:
        sesion.rollback()


def _sustituir(sesion: Session, ejercicio: Ejercicio, asiento: Asiento, lineas: list[LineaManual]) -> ResultadoExtra:
    """Regraba un asiento del cierre con las líneas revisadas a mano (tiene que cuadrar)."""
    nuevas = {l.cuenta for l in lineas if l.importe}
    for a in lineas_del_asiento(sesion, asiento):
        if a.fija:
            neto = sum((l.importe if l.dh == "D" else -l.importe for l in lineas if l.cuenta == a.cuenta), CERO)
            if a.cuenta not in nuevas or neto != a.debe - a.haber:
                raise ErrorContable(f"La cuenta {a.cuenta} tiene vencimientos pendientes en la apertura: su importe no se puede cambiar")
    return grabar_extra(sesion, ejercicio, fecha=asiento.fecha, texto=asiento.concepto, lineas=lineas, numero=asiento.numero, tipo=TIPO_AUTOMATICO, subtipo=asiento.subtipo)


def _euros(importe: Decimal) -> str:
    return f"{importe:,.2f}".translate(str.maketrans(",.", ".,"))


def diferencias_del_cierre(sesion: Session, ejercicio: Ejercicio, apertura: ResultadoApertura | None) -> list[str]:
    """Lo que, tras cambiar los asientos a mano, no casa: cuentas que el cierre no deja a cero y aperturas distintas del saldo con que se cerró."""
    avisos = [f"La cuenta {c} no queda a cero con el asiento de cierre (queda en {_euros(s)})" for c, s in sorted(saldos_del_ejercicio(sesion, ejercicio).items())]
    if apertura is not None:
        antes = saldos_del_ejercicio(sesion, ejercicio, excluir=(SUBTIPO_CIERRE,))
        abierto = {a.cuenta: a.debe - a.haber for a in lineas_del_asiento(sesion, apertura.extra.asiento)}
        for c in sorted(set(antes) | set(abierto)):
            if antes.get(c, CERO) != abierto.get(c, CERO):
                avisos.append(f"La cuenta {c} se abre con {_euros(abierto.get(c, CERO))} y su saldo al cerrar era {_euros(antes.get(c, CERO))}")
    return avisos


def cerrar_ejercicio(
    sesion: Session, ejercicio: Ejercicio, *, abrir_siguiente: bool = True, exigir_auditoria: bool = True, cambios: dict[str, list[LineaManual]] | None = None
) -> ResultadoCierre:
    """Regulariza (si hace falta), cierra, abre el siguiente y marca el ejercicio como cerrado.

    La auditoría de integridad debe estar **sin errores**: el cierre no se hace sobre una contabilidad incoherente.
    """
    if ejercicio.cerrado:
        raise ErrorContable(f"El ejercicio {ejercicio.anio} ya está cerrado")
    if exigir_auditoria:
        from contalocal.auditoria import ERROR, auditar

        errores = [h for h in auditar(sesion, ejercicio) if h.gravedad == ERROR]
        if errores:
            resumen = "; ".join(f"{h.referencia}: {h.mensaje}" for h in errores[:5])
            raise ErrorContable(f"La auditoría tiene {len(errores)} error(es); corríjalos antes de cerrar. {resumen}")

    prefijos = prefijos_ingresos_y_gastos(sesion, ejercicio)
    # Los movimientos de ingresos y gastos *sin contar la regularización anterior*: si queda alguno hay que (re)regularizar, y la
    # regularización es idempotente, así que una antigua —de antes de reabrir y añadir algo— se sustituye en vez de quedarse desfasada.
    sin_regularizar = {
        c: s
        for c, s in saldos_del_ejercicio(sesion, ejercicio, excluir=(SUBTIPO_REGULARIZACION, SUBTIPO_CIERRE)).items()
        if c.startswith(prefijos)
    }
    regularizacion = None
    if sin_regularizar:
        regularizacion = regularizar_ingresos_gastos(sesion, ejercicio)
    cambios = cambios or {}
    if SUBTIPO_REGULARIZACION in cambios:
        antigua = regularizacion.asiento if regularizacion else _buscar(sesion, ejercicio, SUBTIPO_REGULARIZACION)
        if antigua is not None:
            regularizacion = _sustituir(sesion, ejercicio, antigua, cambios[SUBTIPO_REGULARIZACION])
    cierre = asiento_de_cierre(sesion, ejercicio)  # sale ya de la regularización revisada
    if SUBTIPO_CIERRE in cambios:
        cierre = _sustituir(sesion, ejercicio, cierre.asiento, cambios[SUBTIPO_CIERRE])
    pyg = _parametro(sesion, ejercicio, "PYG")
    regul = regularizacion.asiento if regularizacion else _buscar(sesion, ejercicio, SUBTIPO_REGULARIZACION)
    # El resultado del año es lo que la regularización lleva a P y G (el saldo de P y G puede arrastrar el del año anterior)
    resultado = -sum((ap.debe - ap.haber for ap in (regul.apuntes if regul else []) if ap.cuenta.codigo == pyg), CERO)
    # Si el año siguiente ya tiene apertura (se reabrió éste), se rehace aunque no se pida: si no, quedaría desfasada
    abrir_siguiente = abrir_siguiente or apertura_del_siguiente(sesion, ejercicio) is not None
    apertura = abrir_ejercicio(sesion, ejercicio) if abrir_siguiente else None
    if apertura is not None and SUBTIPO_APERTURA in cambios:
        apertura.extra = _sustituir(sesion, apertura.ejercicio, apertura.extra.asiento, cambios[SUBTIPO_APERTURA])
    ejercicio.cerrado = True
    sesion.flush()
    avisos = list(apertura.advertencias) if apertura else []
    return ResultadoCierre(regularizacion, cierre, apertura, resultado, avisos)


def _siguiente_de(sesion: Session, ejercicio: Ejercicio) -> Ejercicio | None:
    return sesion.scalars(
        select(Ejercicio).where(Ejercicio.empresa_id == ejercicio.empresa_id, Ejercicio.fecha_inicio == date.fromordinal(ejercicio.fecha_fin.toordinal() + 1))
    ).first()


def apertura_del_siguiente(sesion: Session, ejercicio: Ejercicio) -> Asiento | None:
    siguiente = _siguiente_de(sesion, ejercicio)
    return _buscar(sesion, siguiente, SUBTIPO_APERTURA) if siguiente is not None else None


def _tiene_actividad(sesion: Session, ejercicio: Ejercicio) -> bool:
    """¿Hay en el ejercicio algo más que su asiento de apertura?"""
    consultas = (
        select(func.count()).select_from(Asiento).where(Asiento.ejercicio_id == ejercicio.id, func.coalesce(Asiento.subtipo, "") != SUBTIPO_APERTURA),
        select(func.count()).select_from(Factura).where(Factura.ejercicio_id == ejercicio.id),
        select(func.count()).select_from(MovimientoBanco).where(MovimientoBanco.ejercicio_id == ejercicio.id),
    )
    return any(sesion.scalar(c) for c in consultas)


def reabrir_ejercicio(sesion: Session, ejercicio: Ejercicio) -> bool:
    """Deshace el cierre: borra el asiento de cierre y la regularización de ingresos y gastos. Al volver a cerrar se regulariza de nuevo.

    Si el ejercicio siguiente no tiene más que su apertura, también se borra. Si ya se está trabajando en él, **se conserva
    entero**, apertura incluida, y el próximo cierre la actualiza. Devuelve `True` en este segundo caso.
    """
    if not ejercicio.cerrado:
        raise ErrorContable(f"El ejercicio {ejercicio.anio} no está cerrado")
    siguiente = _siguiente_de(sesion, ejercicio)
    if siguiente is not None and siguiente.cerrado:
        raise ErrorContable(f"El ejercicio {siguiente.anio} también está cerrado: reábralo primero y después {ejercicio.anio}")
    ejercicio.cerrado = False
    sesion.flush()
    conservado = siguiente is not None and _tiene_actividad(sesion, siguiente)
    if siguiente is not None and not conservado:
        apertura = _buscar(sesion, siguiente, SUBTIPO_APERTURA)
        if apertura is not None:
            eliminar_extra(sesion, siguiente, apertura)
        sesion.delete(siguiente)
        sesion.flush()
    for subtipo in (SUBTIPO_CIERRE, SUBTIPO_REGULARIZACION):  # primero el cierre y luego la regularización
        asiento = _buscar(sesion, ejercicio, subtipo)
        if asiento is not None:
            eliminar_extra(sesion, ejercicio, asiento)
    return conservado
