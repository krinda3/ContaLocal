"""Cuándo se declara una retención: al **pagar** la renta (art. 78.1 del Reglamento del IRPF), no en la fecha de la factura. Lo usan el 111 y el 115 (y, a través de ellos, el 190 y el 180).

- La fecha de pago sale de los cobros y pagos de los **vencimientos** de la factura (o del apunte, en un asiento manual). Con un pago parcial, entra la parte proporcional.
- Un vencimiento que quedó pendiente al cerrar el ejercicio se sigue en la apertura del siguiente.
- Sin vencimientos no se sabe cuándo se pagó: se toma la fecha del asiento (la pantalla lo señala).
- **Lo que se declaró antes de este cambio se calculó por la fecha del asiento**: si el trimestre del asiento tiene una declaración así presentada, se sigue contando allí para no declararlo dos veces.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from contalocal.db.modelos import PRESENTADA, SUSTITUIDA, Apunte, Asiento, Cuenta, DeclaracionPresentada, Ejercicio, PresentacionAeat, Vencimiento
from contalocal.domain.tesoreria import cuenta_efectiva

CERO = Decimal("0.00")
POR_PAGO = "pago"  # `PresentacionAeat.criterio` de lo calculado con esta regla
FUERA_DEL_PROGRAMA = "fuera"  # anotada a mano: no se sabe con qué regla se calculó


def asientos_con(sesion: Session, empresa_id: int, prefijos: tuple[str, ...], excluidos: tuple[str, ...]) -> list[Asiento]:
    """Asientos de **todos** los ejercicios de la empresa que tocan alguna de esas cuentas: una factura de un año se puede pagar en otro."""
    con_cuenta = select(Apunte.asiento_id).join(Cuenta).where(Cuenta.empresa_id == empresa_id, or_(*(Cuenta.codigo.startswith(p) for p in prefijos)))
    return list(sesion.scalars(
        select(Asiento).join(Ejercicio, Asiento.ejercicio_id == Ejercicio.id).where(
            Ejercicio.empresa_id == empresa_id, Asiento.id.in_(con_cuenta), Asiento.subtipo.is_(None) | Asiento.subtipo.not_in(excluidos),
        ).order_by(Asiento.fecha, Asiento.tipo, Asiento.numero)
    ))


def _vencimientos(sesion: Session, asiento: Asiento, factura) -> list[Vencimiento]:
    if factura is not None:
        return list(sesion.scalars(select(Vencimiento).where(Vencimiento.factura_id == factura.id).order_by(Vencimiento.id)))
    apuntes = [a.id for a in asiento.apuntes if a.cuenta.codigo.startswith(("40", "41"))]
    return list(sesion.scalars(select(Vencimiento).where(Vencimiento.apunte_id.in_(apuntes)).order_by(Vencimiento.id))) if apuntes else []


def _continuacion(sesion: Session, v: Vencimiento, pendiente: Decimal) -> Vencimiento | None:
    """El vencimiento que arrastra lo pendiente de éste en la apertura del ejercicio siguiente."""
    enlazado = sesion.scalars(select(Vencimiento).where(Vencimiento.anterior_id == v.id)).first()
    if enlazado is not None:
        return enlazado
    # aperturas hechas antes de guardar el enlace: misma cuenta, fecha e importe en la apertura del año siguiente
    ejercicio = sesion.get(Ejercicio, v.ejercicio_id)
    cuenta = cuenta_efectiva(v)
    siguiente = sesion.scalars(select(Ejercicio).where(Ejercicio.empresa_id == ejercicio.empresa_id, Ejercicio.fecha_inicio == date.fromordinal(ejercicio.fecha_fin.toordinal() + 1))).first()
    if siguiente is None or cuenta is None:
        return None
    candidatos = [
        s for s in sesion.scalars(select(Vencimiento).join(Apunte, Vencimiento.apunte_id == Apunte.id).join(Asiento, Apunte.asiento_id == Asiento.id).where(
            Vencimiento.ejercicio_id == siguiente.id, Asiento.subtipo == "A", Vencimiento.importe == pendiente, Vencimiento.anterior_id.is_(None),
        ).order_by(Vencimiento.id)) if s.fecha == v.fecha and cuenta_efectiva(s).codigo == cuenta.codigo
    ]
    gemelos = [  # facturas iguales (misma cuenta, fecha e importe): a cada una, el suyo por orden
        o.id for o in sesion.scalars(select(Vencimiento).where(Vencimiento.ejercicio_id == v.ejercicio_id, Vencimiento.importe == v.importe).order_by(Vencimiento.id))
        if o.fecha == v.fecha and cuenta_efectiva(o) is not None and cuenta_efectiva(o).codigo == cuenta.codigo
    ]
    n = gemelos.index(v.id) if v.id in gemelos else 0
    return candidatos[n] if n < len(candidatos) else None


def _pagos(sesion: Session, v: Vencimiento) -> list[tuple[date, Decimal]]:
    pagos = [(p.movimiento.fecha, p.importe) for p in v.pagos]
    pendiente = v.importe - sum((i for _, i in pagos), CERO)
    if pendiente:
        siguiente = _continuacion(sesion, v, pendiente)
        if siguiente is not None:
            pagos += _pagos(sesion, siguiente)
    return pagos


class Declaradas:
    """Trimestres de un modelo con declaración presentada, según con qué regla se calculó."""

    def __init__(self, sesion: Session, empresa_id: int, modelo: str):
        self.por_fecha: set[tuple[int, int]] = {
            (d.anio, d.periodo) for d in sesion.scalars(select(DeclaracionPresentada).where(DeclaracionPresentada.empresa_id == empresa_id, DeclaracionPresentada.modelo == modelo))
        }
        self.fuera: set[tuple[int, int]] = set()
        for p in sesion.scalars(select(PresentacionAeat).where(PresentacionAeat.empresa_id == empresa_id, PresentacionAeat.modelo == modelo, PresentacionAeat.estado.in_((PRESENTADA, SUSTITUIDA)))):
            clave = (p.anio, int(p.periodo[0]))
            if p.criterio == FUERA_DEL_PROGRAMA or (p.observaciones or "").startswith("Presentada fuera del programa"):
                self.fuera.add(clave)
            elif p.criterio != POR_PAGO:
                self.por_fecha.add(clave)


def repartir(sesion: Session, ejercicio: Ejercicio, modelo: str, documentos: list, campos: tuple[str, str], desde: date, hasta: date, avisos: list[str]) -> list:
    """De las retenciones de cada documento, `(línea, asiento, factura)`, deja lo que toca declarar entre `desde` y `hasta`. `campos` son los dos importes de la línea: (base, retención)."""
    declaradas = Declaradas(sesion, ejercicio.empresa_id, modelo)
    salida, sin_pagar = [], []
    base_de, retencion_de = campos
    for linea, asiento, factura in documentos:
        nombre = linea.asiento if asiento.ejercicio_id == ejercicio.id else f"{linea.asiento} ({asiento.fecha.year})"
        linea = replace(linea, asiento=nombre, fecha_documento=asiento.fecha)
        trimestre = (asiento.fecha.year, (asiento.fecha.month - 1) // 3 + 1)
        en_periodo = desde <= asiento.fecha <= hasta
        vencimientos = _vencimientos(sesion, asiento, factura)
        total = sum((v.importe for v in vencimientos), CERO)
        if trimestre in declaradas.por_fecha:  # ya se declaró (o se va a complementar) por la fecha del asiento
            if en_periodo:
                salida.append(linea)
            elif any(desde <= f <= hasta for v in vencimientos for f, _ in _pagos(sesion, v)):
                avisos.append(f"{linea.perceptor} ({nombre}): pagada en este trimestre, pero su retención ya iba en la declaración presentada del {trimestre[1]}T {trimestre[0]} (hecha por fecha de factura): no se repite")
            continue
        if not total:
            if en_periodo:
                salida.append(replace(linea, sin_vencimiento=True))
            continue
        importes = {c: getattr(linea, c) for c in campos}
        hecho = dict.fromkeys(campos, CERO)
        acumulado = CERO
        for fecha, importe in sorted((p for v in vencimientos for p in _pagos(sesion, v)), key=lambda p: p[0]):
            if fecha > hasta:
                break
            acumulado += importe
            proporcion = min(max(acumulado / total, Decimal(0)), Decimal(1))
            parte = {c: (importes[c] * proporcion).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) - hecho[c] for c in campos}
            hecho = {c: hecho[c] + parte[c] for c in campos}
            if fecha >= desde and (parte[base_de] or parte[retencion_de]):
                salida.append(replace(linea, fecha=fecha, **parte))
                if trimestre in declaradas.fuera and not en_periodo:
                    avisos.append(f"{linea.perceptor} ({nombre}): el {trimestre[1]}T {trimestre[0]} se presentó fuera del programa: compruebe que esta retención no se declaró ya allí")
        pendiente = importes[retencion_de] - hecho[retencion_de]
        if pendiente and asiento.fecha <= hasta:
            sin_pagar.append((f"{linea.perceptor} ({nombre})", pendiente))
    if sin_pagar:
        detalle = ", ".join(f"{n}: {p}" for n, p in sin_pagar[:5]) + (f" y {len(sin_pagar) - 5} más" if len(sin_pagar) > 5 else "")
        avisos.append(f"Sin pagar al final del trimestre, no se declaran todavía (retención {sum((p for _, p in sin_pagar), CERO)}): {detalle}")
    return sorted(salida, key=lambda l: (l.fecha, l.asiento))
