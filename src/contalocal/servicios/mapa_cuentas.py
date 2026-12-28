"""Cambios que hace cada empresa al reparto de cuentas del Balance y de la cuenta de Pérdidas y ganancias.

El reparto de partida es el del plan contable (`cuentas_anuales` y `cuentas_anuales_esfl`). La empresa puede llevar las cuentas que
empiezan de cierta forma a otra línea; lo que ella cambia manda sobre el reparto oficial. Se guarda como un parámetro de la empresa,
`{comienzo de cuenta: id de la línea}`, y vale para todos sus ejercicios.
"""
from __future__ import annotations

import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from contalocal.db.modelos import Parametro

CLAVE = "CUENTAS_ANUALES"


def _fila(sesion: Session, empresa_id: int) -> Parametro | None:
    return sesion.scalar(select(Parametro).where(Parametro.empresa_id == empresa_id, Parametro.clave == CLAVE))


def cambios(sesion: Session, empresa_id: int) -> dict[str, str]:
    fila = _fila(sesion, empresa_id)
    return json.loads(fila.valor) if fila is not None and fila.valor else {}


def guardar(sesion: Session, empresa_id: int, nuevos: dict[str, str]) -> None:
    fila = _fila(sesion, empresa_id)
    if fila is None:
        if not nuevos:
            return
        fila = Parametro(empresa_id=empresa_id, clave=CLAVE)
        sesion.add(fila)
    fila.valor = json.dumps(nuevos, sort_keys=True) if nuevos else None
    sesion.flush()


def linea_cambiada(cuenta: str, propios: dict[str, str]) -> str | None:
    """La línea a la que la empresa lleva la cuenta (gana el comienzo más largo), o `None` si sigue el reparto oficial."""
    for n in range(len(cuenta), 0, -1):
        if cuenta[:n] in propios:
            return propios[cuenta[:n]]
    return None
