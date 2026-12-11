"""Corregir el tercero y la cuenta de gasto o de ingreso de facturas ya contabilizadas, sin tocar importes, IVA ni fechas.

Una factura mal clasificada (un recibo de gas que está como agua, una gasolinera como gas) se corrige cambiando su tercero y su cuenta de gasto. Como el IVA, el total y las fechas no cambian, no se altera
ningún 303 presentado y se permite aunque el trimestre ya esté presentado; el ejercicio, eso sí, tiene que estar abierto. Se regeneran el asiento de la factura y los de los movimientos de banco que la pagan.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from contalocal.db.modelos import Cuenta, Ejercicio, Factura, Pago, Tercero, Vencimiento
from contalocal.domain.errores import ErrorContable
from contalocal.servicios.facturas import grabar_factura
from contalocal.servicios.presentacion303 import presentada_del_periodo
from contalocal.servicios.tesoreria import regenerar_asiento


def _exigir_modelos_libres(sesion: Session, ejercicio: Ejercicio, factura: Factura, cambia_tercero: bool, gasto: Cuenta | None) -> None:
    """El 303 no cambia, pero otros modelos sí dependen de quién es el tercero (347, 180, 190) o de si el gasto es un alquiler (621: 111 y 115)."""
    afectados: list[tuple[str, int]] = []
    if cambia_tercero:
        afectados.append(("347", 0))
        if factura.ajustes:
            afectados += [("190", 0), ("180", 0)]
    if gasto is not None and factura.ajustes and factura.cuenta_contrapartida.codigo.startswith("621") != gasto.codigo.startswith("621"):
        trimestre = (factura.fecha_contable.month - 1) // 3 + 1
        afectados += [("111", trimestre), ("115", trimestre)]
    for modelo, periodo in afectados:
        if presentada_del_periodo(sesion, ejercicio.empresa_id, ejercicio.anio, periodo, modelo) is not None:
            raise ErrorContable(f"La factura nº {factura.numero} cuenta en el modelo {modelo}{f' del {periodo}T' if periodo else ''} de {ejercicio.anio}, ya presentado: no se puede cambiar")


def cambiar_proveedor_y_gasto(sesion: Session, ejercicio: Ejercicio, factura: Factura, *, tercero: Tercero | None = None, gasto: Cuenta | None = None) -> bool:
    """Devuelve `True` si ha cambiado algo. Vale para recibidas (proveedor y gasto) y emitidas (cliente e ingreso). No hace commit."""
    if ejercicio.cerrado:
        raise ErrorContable(f"El ejercicio {ejercicio.anio} está cerrado: la factura nº {factura.numero} no se toca")
    cuenta_anterior = factura.cuenta_tercero_id
    cambia_tercero = tercero is not None and (tercero.id != factura.tercero_id or tercero.cuenta_id != factura.cuenta_tercero_id)
    cambia_gasto = gasto is not None and gasto.id != factura.cuenta_contrapartida_id
    if not cambia_tercero and not cambia_gasto:
        return False
    if cambia_tercero and tercero.cuenta_id is None:
        raise ErrorContable(f"«{tercero.nombre}» no tiene subcuenta contable")
    _exigir_modelos_libres(sesion, ejercicio, factura, cambia_tercero, gasto if cambia_gasto else None)
    if cambia_tercero:
        factura.tercero_id, factura.cuenta_tercero_id = tercero.id, tercero.cuenta_id
        factura.tercero, factura.cuenta_tercero = tercero, sesion.get(Cuenta, tercero.cuenta_id)
    if cambia_gasto:
        factura.cuenta_contrapartida_id, factura.cuenta_contrapartida = gasto.id, gasto
    vencimientos = list(sesion.scalars(select(Vencimiento).where(Vencimiento.factura_id == factura.id)))
    if cambia_tercero:  # lo que apuntaba a la cuenta del tercero anterior pasa a la nueva: de ahí sale la cuenta de sus pagos
        for v in vencimientos:
            if v.cuenta_id == cuenta_anterior:
                v.cuenta_id, v.cuenta = factura.cuenta_tercero_id, factura.cuenta_tercero
            if v.cuenta_defecto_id == cuenta_anterior:
                v.cuenta_defecto_id, v.cuenta_defecto = factura.cuenta_tercero_id, factura.cuenta_tercero
    grabar_factura(sesion, ejercicio, factura, solo_cuentas=True)
    sesion.flush()
    if cambia_tercero and vencimientos:  # los asientos de los cobros y pagos se rehacen, cada uno en su ejercicio
        for movimiento in {p.movimiento for p in sesion.scalars(select(Pago).where(Pago.vencimiento_id.in_([v.id for v in vencimientos])))}:
            suyo = sesion.get(Ejercicio, movimiento.ejercicio_id)
            if suyo.cerrado:
                raise ErrorContable(f"La factura nº {factura.numero} tiene un pago en {suyo.anio}, que está cerrado: no se puede cambiar de tercero")
            regenerar_asiento(sesion, suyo, movimiento)
    return True


def pasar_a_la_cuenta_del_tercero(sesion: Session, tercero: Tercero, *, gasto: Cuenta | None = None) -> int:
    """Pasa las facturas del tercero de los ejercicios abiertos a la cuenta que tiene ahora en su ficha (y a `gasto`, si se da). Devuelve cuántas cambian. No hace commit."""
    cambiadas = 0
    for ejercicio in sesion.scalars(select(Ejercicio).where(Ejercicio.empresa_id == tercero.empresa_id).order_by(Ejercicio.anio)):
        if ejercicio.cerrado:
            continue
        for factura in sesion.scalars(select(Factura).where(Factura.ejercicio_id == ejercicio.id, Factura.tercero_id == tercero.id).order_by(Factura.numero)).all():
            cambiadas += cambiar_proveedor_y_gasto(sesion, ejercicio, factura, tercero=tercero, gasto=gasto)
    return cambiadas
