"""Listado «Retenciones de IRPF»: lo retenido a cada proveedor y lo que nos retiene cada cliente en un rango de fechas (`servicios/retenciones.py`)."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from contalocal.exportacion.tabla import DINERO, ENTERO, FECHA, TEXTO, Columna, Tabla, formatear
from contalocal.servicios.retenciones import retenciones_por_tercero
from contalocal.web.listados import Campo, Col, Contexto, Detalle, Fila, Listado

CERO = Decimal("0.00")
NOMBRES = {"R": "A proveedor", "E": "De cliente"}


class ListadoRetenciones(Listado):
    nombre, titulo = "retenciones-irpf", "Retenciones de IRPF"
    descripcion = ("El IRPF de las facturas en un rango de fechas contables: lo retenido a cada proveedor (4751) y lo que le retiene cada cliente (473). "
                   "No entra lo apuntado sin factura, como las nóminas: eso se ve en el Libro Mayor de la cuenta. Doble clic para ver las facturas.")
    columnas = [
        Col("tipo", "Retención", TEXTO, 1.3), Col("tercero", "Tercero", TEXTO, 4), Col("nif", "NIF", TEXTO, 1.3), Col("facturas", "Facturas", ENTERO, 0.9),
        Col("base", "Base", DINERO, 1.3), Col("retencion", "Retenido", DINERO, 1.3), Col("modelo", "Modelo", TEXTO, 0.9),
    ]
    parametros = [
        Campo("sentido", "Mostrar", "select", opciones=[("", "Proveedores y clientes"), ("R", "Sólo lo retenido a proveedores"), ("E", "Sólo lo retenido por clientes")]),
        Campo("tercero", "Nombre o NIF", ayuda="parte del nombre o del NIF"), Campo("desde", "Desde", "fecha"), Campo("hasta", "Hasta", "fecha"),
    ]

    def texto_vacio(self, ctx, params):
        return "No hay facturas con retención con esos criterios"

    def _datos(self, ctx, params):
        return retenciones_por_tercero(ctx.sesion, ctx.ejercicio, desde=params.get("desde"), hasta=params.get("hasta"), sentido=params.get("sentido") or None,
                                       texto=params.get("tercero"))

    def filas(self, ctx, params):
        rango = f"{params.get('desde') or ''}|{params.get('hasta') or ''}"  # el detalle de cada fila enseña el mismo rango que la pantalla
        return [Fila(f"{g.clave}|{rango}", dict(tipo=NOMBRES[g.sentido], tercero=g.nombre, nif=g.nif, facturas=len(g.facturas), base=g.base, retencion=g.retencion,
                                                modelo=g.modelos)) for g in self._datos(ctx, params)]

    def totales(self, filas):
        if not filas or len({f.valores["tipo"] for f in filas}) > 1:  # lo practicado y lo soportado no se suman
            return None
        return {k: sum((f.valores[k] for f in filas), CERO) for k in ("base", "retencion")} | {"facturas": sum(f.valores["facturas"] for f in filas)}

    def resumen(self, ctx, filas):
        partes = []
        for sentido, texto in (("R", "Retenido a proveedores"), ("E", "Retenido por clientes")):
            suyas = [f for f in filas if f.valores["tipo"] == NOMBRES[sentido]]
            if suyas:
                partes.append(f"{texto}: {formatear(sum((f.valores['retencion'] for f in suyas), CERO), DINERO)} €")
        return " · ".join(partes) or None

    def detalle(self, ctx, id):
        clave, _, resto = id.partition("|")
        desde, _, hasta = resto.partition("|")
        try:
            rango = dict(desde=date.fromisoformat(desde) if desde else None, hasta=date.fromisoformat(hasta) if hasta else None)
        except ValueError:
            return None
        g = next((g for g in retenciones_por_tercero(ctx.sesion, ctx.ejercicio, **rango) if g.clave == clave), None)
        if g is None:
            return None
        tabla = Tabla(
            f"{NOMBRES[g.sentido]} · {g.nombre}",
            [Columna("Documento", ancho=1), Columna("Fecha contable", FECHA, 1.2), Columna("Nº factura", ancho=1.6), Columna("Base", DINERO, 1.2), Columna("Retenido", DINERO, 1.2)],
            [[l.documento, l.fecha_contable, l.numero_factura or "", l.base, l.retencion] for l in g.facturas],
            f"Ejercicio {ctx.ejercicio.anio} · {len(g.facturas)} factura(s)", totales=["Total", None, None, g.base, g.retencion],
        )
        pantalla = "facturas-emitidas" if g.sentido == "E" else "facturas-recibidas"
        return Detalle(f"Retenciones · {g.nombre}", tabla, [("NIF", g.nif or "—")], [], [("Ir a las facturas", f"/e/{ctx.slug}/{ctx.ejercicio.anio}/{pantalla}")])
