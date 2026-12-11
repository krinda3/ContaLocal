"""Renumerar por fecha las facturas de un ejercicio (la columna «Nº» del programa; el número de factura del documento no cambia).

Las recibidas y las emitidas se numeran por separado. Las facturas quedan por orden de fecha contable (a igualdad, fecha de la factura y número que tenían), y con ellas se
renumeran sus asientos y sus vencimientos. No se toca lo que ya no puede cambiar: las facturas de un trimestre con el 303 presentado conservan su número, y no se renumera
nada en un ejercicio cerrado ni con los libros ya legalizados (el diario enviado al Registro lleva esos números).
"""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from contalocal.db.modelos import ENVIADA, Asiento, Ejercicio, Factura, Legalizacion, Vencimiento
from contalocal.domain.errores import ErrorContable
from contalocal.servicios.bloqueo import declaracion_con_la_factura, trimestre_presentado
from contalocal.servicios.facturas import TIPO_ASIENTO


@dataclass
class Cambio:
    factura: Factura
    antes: int
    despues: int


@dataclass
class PlanDeRenumeracion:
    cambios: list[Cambio] = field(default_factory=list)
    total: int = 0  # facturas del ejercicio
    fijas: int = 0  # las que conservan su número por estar presentadas


def planificar_renumeracion(sesion: Session, ejercicio: Ejercicio, sentido: str) -> PlanDeRenumeracion:
    """Qué número cambiaría a cuál. No toca nada; levanta `ErrorContable` si no se puede renumerar."""
    if ejercicio.cerrado:
        raise ErrorContable(f"El ejercicio {ejercicio.anio} está cerrado: no se renumera")
    leg = sesion.scalar(select(Legalizacion).where(Legalizacion.empresa_id == ejercicio.empresa_id, Legalizacion.anio == ejercicio.anio))
    if leg is not None and leg.estado == ENVIADA:
        raise ErrorContable(f"Los libros de {ejercicio.anio} ya están legalizados: no se renumera")
    todas = sesion.scalars(select(Factura).where(Factura.ejercicio_id == ejercicio.id, Factura.sentido == sentido)).all()
    fijas = [f for f in todas if trimestre_presentado(sesion, ejercicio.empresa_id, f.fecha_contable) or declaracion_con_la_factura(sesion, f.id)]
    ids_fijas = {f.id for f in fijas}
    libres = sorted((f for f in todas if f.id not in ids_fijas), key=lambda f: (f.fecha_contable, f.fecha_factura or f.fecha_contable, f.numero))
    plan = PlanDeRenumeracion(total=len(todas), fijas=len(fijas))
    if not libres:
        return plan
    actuales = {f.numero for f in libres}
    ocupados = {f.numero for f in fijas}
    # un asiento de ese tipo sin factura detrás también tiene su número cogido
    ocupados |= set(sesion.scalars(select(Asiento.numero).where(Asiento.ejercicio_id == ejercicio.id, Asiento.tipo == TIPO_ASIENTO[sentido]))) - actuales
    tope = max((f.numero for f in fijas), default=0)
    if min(actuales) > tope:  # detrás de lo presentado (o sin nada presentado): correlativos, sin huecos
        siguiente, numeros = (tope + 1 if tope else min(actuales)), []
        while len(numeros) < len(libres):
            if siguiente not in ocupados:
                numeros.append(siguiente)
            siguiente += 1
    else:  # hay facturas sin presentar intercaladas con las presentadas: sólo se reordenan los números que ya tienen
        numeros = sorted(actuales)
    plan.cambios = [Cambio(f, f.numero, n) for f, n in zip(libres, numeros) if f.numero != n]
    return plan


def renumerar(sesion: Session, ejercicio: Ejercicio, sentido: str) -> PlanDeRenumeracion:
    """Aplica el plan. No hace commit."""
    plan = planificar_renumeracion(sesion, ejercicio, sentido)
    if not plan.cambios:
        return plan
    asientos = {c.factura.id: sesion.scalars(select(Asiento).where(Asiento.ejercicio_id == ejercicio.id, Asiento.tipo == TIPO_ASIENTO[sentido], Asiento.numero == c.antes)).all()
                for c in plan.cambios}
    # en dos pasos, pasando por números negativos: dos facturas pueden intercambiarse el número y no puede haber repetidos ni un momento
    for c in plan.cambios:
        c.factura.numero = -c.factura.id
        for a in asientos[c.factura.id]:
            a.numero = -a.id
    sesion.flush()
    for c in plan.cambios:
        c.factura.numero = c.despues
        for a in asientos[c.factura.id]:
            a.numero = c.despues
        for v in sesion.scalars(select(Vencimiento).where(Vencimiento.factura_id == c.factura.id)):
            v.origen_numero = c.despues
    sesion.flush()
    return plan
