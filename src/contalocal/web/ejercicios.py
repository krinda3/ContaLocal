"""Cierre y apertura del ejercicio en la web.

Un listado con los ejercicios de la empresa y, en la ficha de cada uno, la lista de comprobación previa al cierre (auditoría, IVA,
amortizaciones, cartera de vencimientos), el resultado provisional y los botones de **cerrar** (regulariza, cierra y abre el siguiente),
**reabrir** (deshace el cierre) y la creación de un ejercicio nuevo.
"""
from __future__ import annotations

import calendar
from collections import Counter
from datetime import date
from decimal import Decimal

from sqlalchemy import func, select

from contalocal.auditoria import ERROR, auditar
from contalocal.db.modelos import Asiento, Ejercicio, Vencimiento
from contalocal.domain.errores import ErrorContable
from contalocal.exportacion.tabla import DINERO, ENTERO, FECHA, TEXTO
from contalocal.servicios import bienes as svc_bienes
from contalocal.servicios import cierre as svc
from contalocal.web import iva as web_iva
from contalocal.servicios.extras import LineaManual
from contalocal.web.comun import texto_dinero
from contalocal.web.listados import Col, Contexto, Fila, Listado, parsear_dinero
from contalocal.web.tesoreria import _vencimientos_con_pendiente

CERO = Decimal("0.00")


def _contexto_de(ctx: Contexto, ejercicio: Ejercicio) -> Contexto:
    return Contexto(ctx.sesion, ctx.empresa, ejercicio, ctx.slug, ctx.config)


def _resultado(ctx: Contexto, ej: Ejercicio) -> Decimal:
    """Beneficio (positivo) o pérdida (negativo) del ejercicio: lo que suman las cuentas de ingresos y gastos sin contar regularización ni cierre."""
    prefijos = svc.prefijos_ingresos_y_gastos(ctx.sesion, ej)
    saldos = svc.saldos_del_ejercicio(ctx.sesion, ej, excluir=(svc.SUBTIPO_REGULARIZACION, svc.SUBTIPO_CIERRE))
    return -sum((s for c, s in saldos.items() if c.startswith(prefijos)), CERO)


def _asiento(ctx: Contexto, ej: Ejercicio, subtipo: str) -> Asiento | None:
    return ctx.sesion.scalars(select(Asiento).where(Asiento.ejercicio_id == ej.id, Asiento.subtipo == subtipo).order_by(Asiento.numero)).first()


def _siguiente(ctx: Contexto, ej: Ejercicio) -> Ejercicio | None:
    inicio = date.fromordinal(ej.fecha_fin.toordinal() + 1)
    return ctx.sesion.scalars(select(Ejercicio).where(Ejercicio.empresa_id == ej.empresa_id, Ejercicio.fecha_inicio == inicio)).first()


TITULOS = {svc.SUBTIPO_REGULARIZACION: "Regularización de ingresos y gastos", svc.SUBTIPO_CIERRE: "Asiento de cierre", svc.SUBTIPO_APERTURA: "Apertura del ejercicio siguiente"}


def _filas_tecleadas(items: list) -> dict[str, list[dict]]:
    """Las líneas de los asientos revisados, tal como llegan del formulario (`l_<subtipo>_<campo>`, una por fila)."""
    filas = {}
    for subtipo in TITULOS:
        columnas = [[v for k, v in items if k == f"l_{subtipo}_{campo}"] for campo in ("cuenta", "texto", "debe", "haber", "fija")]
        if columnas[0]:
            filas[subtipo] = [dict(zip(("cuenta", "texto", "debe", "haber", "fija"), fila)) for fila in zip(*columnas)]
    return filas


def _lineas_manuales(subtipo: str, filas: list[dict]) -> list[LineaManual]:
    lineas = []
    for f in filas:
        cuenta = f["cuenta"].strip()
        try:
            debe, haber = (parsear_dinero(f[c]) if f[c].strip() else CERO for c in ("debe", "haber"))
        except ValueError:
            raise ErrorContable(f"{TITULOS[subtipo]}: importe no válido en la cuenta {cuenta or '(sin cuenta)'}") from None
        if not cuenta:
            if debe or haber:
                raise ErrorContable(f"{TITULOS[subtipo]}: hay un importe sin cuenta")
            continue
        if debe and haber:
            raise ErrorContable(f"{TITULOS[subtipo]}: la cuenta {cuenta} lleva importe en el Debe y en el Haber de la misma línea")
        if debe or haber:
            lineas.append(LineaManual(cuenta, "D" if debe else "H", debe or haber, f["texto"].strip()))
    return lineas


def _resumen(lineas) -> list:
    return sorted((l.cuenta, l.importe if l.dh == "D" else -l.importe, l.ayuda) for l in lineas)


class ListadoEjercicios(Listado):
    nombre, titulo = "ejercicios", "Cierre del ejercicio"
    descripcion = "Ejercicios de la empresa. Doble clic para ver la lista de comprobación, cerrar el ejercicio (y abrir el siguiente) o reabrirlo."
    formulario_propio = True
    editable = True
    acciones_extra = [("＋ Nuevo ejercicio", "accion/nuevo")]
    columnas = [
        Col("anio", "Ejercicio", ENTERO, 1), Col("desde", "Desde", FECHA, 1.1), Col("hasta", "Hasta", FECHA, 1.1), Col("estado", "Estado", TEXTO, 1.2), Col("asientos", "Asientos", ENTERO, 0.9),
        Col("resultado", "Resultado", DINERO, 1.3), Col("cierre", "Asiento de cierre", TEXTO, 1.3), Col("apertura", "Apertura del siguiente", TEXTO, 1.5),
    ]

    def filas(self, ctx, params):
        filas = []
        for ej in ctx.sesion.scalars(select(Ejercicio).where(Ejercicio.empresa_id == ctx.empresa.id).order_by(Ejercicio.anio.desc())):
            cierre = _asiento(ctx, ej, svc.SUBTIPO_CIERRE)
            siguiente = _siguiente(ctx, ej)
            apertura = _asiento(ctx, siguiente, svc.SUBTIPO_APERTURA) if siguiente else None
            filas.append(Fila(str(ej.anio), dict(
                anio=ej.anio, desde=ej.fecha_inicio, hasta=ej.fecha_fin, estado="Cerrado" if ej.cerrado else "Abierto", resultado=_resultado(ctx, ej) or None,
                asientos=ctx.sesion.scalar(select(func.count()).select_from(Asiento).where(Asiento.ejercicio_id == ej.id)),
                cierre=cierre.identificador if cierre else None,
                apertura=(f"{apertura.identificador} ({siguiente.anio})" + ("" if ej.cerrado else " · por actualizar")) if apertura else None,
            )))
        return filas

    # ---- ficha de un ejercicio
    def formulario(self, ctx, id, errores=None, mensaje_cierre=None, propuesta=None, diferencias=None):
        ej = ctx.sesion.scalars(select(Ejercicio).where(Ejercicio.empresa_id == ctx.empresa.id, Ejercicio.anio == int(id))).first() if str(id).isdigit() else None
        if ej is None:
            raise ErrorContable("El ejercicio no existe")
        c = _contexto_de(ctx, ej)
        actuales = []  # los que ya existen, para verlos
        for titulo, ejercicio, subtipo in ((f"Apertura de {ej.anio}", ej, svc.SUBTIPO_APERTURA), (TITULOS["R"], ej, "R"), (TITULOS["Z"], ej, "Z"), (None, _siguiente(ctx, ej), svc.SUBTIPO_APERTURA)):
            asiento = _asiento(ctx, ejercicio, subtipo) if ejercicio else None
            if asiento is not None:
                actuales.append((titulo or f"Apertura de {ejercicio.anio}", asiento.identificador, svc.lineas_del_asiento(ctx.sesion, asiento)))
        hallazgos = auditar(ctx.sesion, ej)
        errores_aud = [h for h in hallazgos if h.gravedad == ERROR]
        avisos = Counter(h.codigo for h in hallazgos if h.gravedad != ERROR)

        # IVA
        iva = None
        try:
            estados = []
            n = web_iva._periodicidad(c)
            for desde, hasta in web_iva._periodos(c):
                liq = web_iva.svc.calcular_liquidacion(ctx.sesion, ej, desde, hasta)
                asiento, grabada = web_iva._grabada(c, hasta)
                estados.append(web_iva._estado(grabada, asiento, liq))
            iva = Counter(estados)
        except ErrorContable as ex:
            iva = str(ex)

        pendientes_amortizar = svc_bienes.periodos_pendientes(ctx.sesion, ej)
        cartera = [(v, pte) for v, pte in _vencimientos_con_pendiente(c) if pte != 0]
        regul = _asiento(ctx, ej, svc.SUBTIPO_REGULARIZACION)
        cierre = _asiento(ctx, ej, svc.SUBTIPO_CIERRE)
        siguiente = _siguiente(ctx, ej)
        apertura = _asiento(ctx, siguiente, svc.SUBTIPO_APERTURA) if siguiente else None
        prefijos = svc.prefijos_ingresos_y_gastos(ctx.sesion, ej)
        sin_regularizar = [(cuenta, saldo) for cuenta, saldo in sorted(svc.saldos_del_ejercicio(ctx.sesion, ej, excluir=(svc.SUBTIPO_CIERRE,)).items()) if cuenta.startswith(prefijos)]
        return "_ejercicio.html", dict(
            ej=ej, errores=errores or [], errores_aud=errores_aud, avisos=avisos, iva=iva, resultado=_resultado(ctx, ej), n_asientos=ctx.sesion.scalar(select(func.count()).select_from(Asiento).where(Asiento.ejercicio_id == ej.id)),
            pendientes_amortizar=len(pendientes_amortizar), importe_amortizar=sum((p.importe_previsto for p in pendientes_amortizar), CERO),
            n_cartera=len(cartera), importe_cartera=sum((abs(pte) for _, pte in cartera), CERO), regul=regul, cierre=cierre, siguiente=siguiente, apertura=apertura,
            sin_regularizar=len(sin_regularizar), mensaje_cierre=mensaje_cierre, actuales=actuales, propuesta=propuesta, diferencias=diferencias or [], titulos=TITULOS,
        )

    def guardar_formulario(self, ctx, items, ficheros):
        datos = {k: v for k, v in items if isinstance(v, str)}
        id, accion = datos.get("id", ""), datos.get("accion", "")
        mensaje = None
        tecleadas = _filas_tecleadas(items)
        try:
            ej = ctx.sesion.scalars(select(Ejercicio).where(Ejercicio.empresa_id == ctx.empresa.id, Ejercicio.anio == int(id))).first() if id.isdigit() else None
            if ej is None:
                raise ErrorContable("El ejercicio no existe")
            from contalocal.servicios.huellas import anotar_al_confirmar

            if accion == "asientos":
                if ej.cerrado:
                    raise ErrorContable(f"El ejercicio {ej.anio} ya está cerrado")
                propuesta = svc.proponer_cierre(ctx.sesion, ej)
                plantilla, contexto = self.formulario(ctx, id, propuesta=propuesta)
                return None, plantilla, contexto, []
            if accion == "cerrar":
                abrir = datos.get("abrir_siguiente") == "on"
                cambios = {}
                if tecleadas:  # sólo se sustituye lo que de verdad se ha tocado: lo demás se vuelve a calcular
                    propuesta = svc.proponer_cierre(ctx.sesion, ej)
                    ej = ctx.sesion.get(Ejercicio, ej.id)
                    for subtipo, filas in tecleadas.items():
                        lineas = _lineas_manuales(subtipo, filas)
                        antes = [LineaManual(p.cuenta, "D" if p.debe else "H", p.debe or p.haber, p.texto) for p in propuesta.get(subtipo, [])]
                        if _resumen(lineas) != _resumen(antes):
                            cambios[subtipo] = lineas
                r = svc.cerrar_ejercicio(ctx.sesion, ej, abrir_siguiente=abrir, cambios=cambios)
                diferencias = svc.diferencias_del_cierre(ctx.sesion, ej, r.apertura) if cambios else []
                if diferencias and datos.get("aceptar_diferencias") != "on":
                    ctx.sesion.rollback()
                    plantilla, contexto = self.formulario(ctx, id, propuesta=self._con_lo_tecleado(tecleadas), diferencias=diferencias)
                    return None, plantilla, contexto, []
                anotar_al_confirmar(ctx.sesion, ctx.config.almacen, ctx.empresa.codigo, f"cierre del ejercicio {ej.anio}")
                signo = "Beneficio" if r.resultado >= 0 else "Pérdida"
                mensaje = f"Ejercicio {ej.anio} cerrado. {signo} del ejercicio: {texto_dinero(abs(r.resultado))}"
                if r.apertura is not None:
                    mensaje += f". Abierto el {r.apertura.ejercicio.anio} con {r.apertura.vencimientos_arrastrados} vencimiento(s) arrastrado(s)"
                if r.advertencias:
                    mensaje += ". Ojo: " + " · ".join(r.advertencias)
            elif accion == "reabrir":
                conservado = svc.reabrir_ejercicio(ctx.sesion, ej)
                anotar_al_confirmar(ctx.sesion, ctx.config.almacen, ctx.empresa.codigo, f"reapertura del ejercicio {ej.anio}")
                mensaje = f"Ejercicio {ej.anio} reabierto: se deshicieron el asiento de cierre y la regularización de ingresos y gastos"
                mensaje += (f". El {ej.anio + 1} ya tiene movimientos, así que su apertura se conserva: se actualizará cuando vuelva a cerrar {ej.anio}" if conservado
                            else ", y la apertura del siguiente")
            else:
                raise ErrorContable("Acción desconocida")
            ctx.sesion.commit()
        except (ErrorContable, ValueError) as ex:
            ctx.sesion.rollback()
            plantilla, contexto = self.formulario(ctx, id if id.isdigit() else str(ctx.ejercicio.anio), errores=[str(ex)], propuesta=self._con_lo_tecleado(tecleadas) if tecleadas else None)
            return None, plantilla, contexto, []
        plantilla, contexto = self.formulario(ctx, id)
        contexto["_mensaje"] = mensaje
        return None, plantilla, contexto, []

    def _con_lo_tecleado(self, tecleadas: dict[str, list[dict]]) -> dict:
        """Para volver a pintar la revisión sin perder lo que se había cambiado."""
        return {s: [dict(f, nombre="", fija=f["fija"] == "1") for f in filas if f["cuenta"].strip()] for s, filas in tecleadas.items()}

    # ---- nuevo ejercicio
    def accion(self, ctx, accion, items):
        if accion != "nuevo":
            raise ErrorContable("Acción desconocida")
        ultimo = ctx.sesion.scalar(select(func.max(Ejercicio.anio)).where(Ejercicio.empresa_id == ctx.empresa.id)) or date.today().year
        base = dict(errores=[], anio=str(ultimo + 1))
        if items is None:
            return "_nuevo_ejercicio.html", base
        datos = {k: (v or "").strip() for k, v in items if isinstance(v, str)}
        base["anio"] = datos.get("anio", "")
        try:
            if not datos.get("anio", "").isdigit() or not 1990 <= int(datos["anio"]) <= 2100:
                raise ErrorContable("Indique un año entre 1990 y 2100")
            anio = int(datos["anio"])
            if ctx.sesion.scalar(select(Ejercicio.id).where(Ejercicio.empresa_id == ctx.empresa.id, Ejercicio.anio == anio)):
                raise ErrorContable(f"Ya existe el ejercicio {anio}")
            ctx.sesion.add(Ejercicio(empresa_id=ctx.empresa.id, anio=anio, fecha_inicio=date(anio, 1, 1), fecha_fin=date(anio, 12, calendar.monthrange(anio, 12)[1]), cerrado=False))
            ctx.sesion.commit()
        except (ErrorContable, ValueError) as ex:
            ctx.sesion.rollback()
            base["errores"] = [str(ex)]
            return "_nuevo_ejercicio.html", base
        return None, {"mensaje": f"Ejercicio {anio} creado (vacío): ya puede elegirlo arriba"}
