"""Retenciones de IRPF de las facturas, por tercero: las que se **practican** a los proveedores (4751, facturas recibidas) y las que **practican** los clientes (473, emitidas).

Sale de los ajustes de cada factura, por su **fecha contable**. Lo retenido sin factura (nóminas apuntadas a mano, por ejemplo) no está aquí: se ve en el Mayor de la cuenta.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from contalocal.db.modelos import Ejercicio, Factura
from contalocal.domain.facturas import RETENCION_SOPORTADA

CERO = Decimal("0.00")
RETENCION_PRACTICADA = "4751"


@dataclass
class LineaRetenida:
    documento: str
    fecha_contable: date
    numero_factura: str | None
    base: Decimal
    retencion: Decimal
    alquiler: bool  # practicada sobre un alquiler (621): va al 115 y no al 111


@dataclass
class Retenido:
    clave: str
    sentido: str  # R practicadas a proveedores · E practicadas por clientes
    nombre: str
    nif: str | None
    facturas: list[LineaRetenida] = field(default_factory=list)

    @property
    def base(self) -> Decimal:
        return sum((l.base for l in self.facturas), CERO)

    @property
    def retencion(self) -> Decimal:
        return sum((l.retencion for l in self.facturas), CERO)

    @property
    def modelos(self) -> str:
        if self.sentido == "E":
            return ""
        return " y ".join(sorted({"115" if l.alquiler else "111" for l in self.facturas}))


def retenciones_por_tercero(
    sesion: Session, ejercicio: Ejercicio, *, desde: date | None = None, hasta: date | None = None, sentido: str | None = None, texto: str | None = None,
) -> list[Retenido]:
    """Un renglón por tercero (y sentido): primero las practicadas a proveedores y después las de clientes, por nombre."""
    consulta = select(Factura).where(Factura.ejercicio_id == ejercicio.id).order_by(Factura.fecha_contable, Factura.numero)
    if desde is not None:
        consulta = consulta.where(Factura.fecha_contable >= desde)
    if hasta is not None:
        consulta = consulta.where(Factura.fecha_contable <= hasta)
    if sentido in ("E", "R"):
        consulta = consulta.where(Factura.sentido == sentido)
    grupos: dict[str, Retenido] = {}
    for f in sesion.scalars(consulta):
        prefijo = RETENCION_PRACTICADA if f.sentido == "R" else RETENCION_SOPORTADA
        ajustes = [a.importe for a in f.ajustes if a.cuenta.codigo.startswith(prefijo)]
        if not ajustes:
            continue
        retencion = -sum(ajustes, CERO) if f.sentido == "R" else sum(ajustes, CERO)  # en recibidas el ajuste resta del total
        t = f.tercero
        if t is not None:
            clave, nombre, nif = f"{f.sentido}:t{t.id}", t.nombre, t.nif
        else:
            clave, nombre, nif = f"{f.sentido}:c{f.cuenta_tercero_id}", f.cuenta_tercero.nombre if f.cuenta_tercero else "(sin tercero)", None
        contrapartida = f.cuenta_contrapartida
        grupos.setdefault(clave, Retenido(clave, f.sentido, nombre, nif)).facturas.append(LineaRetenida(
            f"{f.sentido} {f.numero}", f.fecha_contable, f.numero_factura, sum((i.base for i in f.ivas), CERO), retencion,
            f.sentido == "R" and contrapartida is not None and contrapartida.codigo.startswith("621")))
    resultado = list(grupos.values())
    if texto and texto.strip():
        buscado = texto.strip().lower()
        resultado = [g for g in resultado if buscado in g.nombre.lower() or buscado in (g.nif or "").lower()]
    return sorted(resultado, key=lambda g: (g.sentido != "R", g.nombre))
