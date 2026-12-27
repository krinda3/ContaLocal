"""Borrador del modelo 111, sus controles y su fichero (el mismo molde que el 303: `servicios/presentacion303.py`).

Se reutilizan de allí las piezas que valen para cualquier modelo: el registro de la presentación con el PDF de la sede (`registrar_presentacion`), el rechazo, el borrado de lo no presentado y la comprobación
del fichero. Lo propio del 111: el cálculo (`servicios/modelo111.py`), los controles y que su rectificación se llama **complementaria** (casilla «Declaración complementaria» + justificante de la anterior).
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from contalocal.servicios.exportar import nombre_para_presentar
from contalocal import auditoria
from contalocal.auditoria import AVISO, ERROR, Hallazgo
from contalocal.db.modelos import BORRADOR, DESCARTADA, GENERADA, PRESENTADA, SUSTITUIDA, Apunte, Asiento, Cuenta, DeclaracionPresentada, Ejercicio, PresentacionAeat, PresentacionEvento
from contalocal.domain.errores import ErrorContable
from contalocal.ficheros_aeat.fichero111 import CODIFICACION, DISENO_SHA256, DISENO_VERSION, Declaracion111, generar
from contalocal.servicios.modelo111 import SUBTIPOS_QUE_NO_SON_OPERACIONES, Calculo111, calcular_111
from contalocal.servicios.pago_de_retenciones import FUERA_DEL_PROGRAMA, POR_PAGO
from contalocal.servicios.modelo303 import periodo_de_fechas
from contalocal.servicios.entorno import exigir_base_real
from contalocal.servicios.plazos import plazo
from contalocal.servicios.justificante_aeat import leer_justificante
from contalocal.servicios.presentacion303 import (
    CSV_VALIDO,
    JUSTIFICANTE_VALIDO,
    MAXIMO_PDF,
    NRC_VALIDO,
    _carpeta_aeat,
    _copiar_justificante,
    _usuario,
    hoy,
    importe_del_nrc,
    presentada_del_periodo,
    ruta_del_fichero,
)

MODELO = "111"
TIPOS_DE_PRESENTACION = ("normal", "complementaria")
CERO = Decimal("0.00")


def tipo_de_declaracion(resultado: Decimal, *, domiciliar: bool) -> str:
    """N negativa / sin actividad (resultado cero) · U domiciliación · I ingreso (con NRC)."""
    if resultado <= 0:
        return "N"
    return "U" if domiciliar else "I"


def lo_anterior(sesion: Session, empresa_id: int, anio: int, periodo: int, tipo_presentacion: str):
    """Para una complementaria: (última declaración presentada del periodo, lo ya ingresado con **todas** las presentadas —suma de sus casillas 30—). `(None, None)` si es normal o no hay nada presentado."""
    if tipo_presentacion == "normal":
        return None, None
    previa = presentada_del_periodo(sesion, empresa_id, anio, periodo, MODELO)
    if previa is None:
        return None, None
    presentadas = list(sesion.scalars(select(PresentacionAeat).where(
        PresentacionAeat.empresa_id == empresa_id, PresentacionAeat.modelo == MODELO, PresentacionAeat.anio == anio, PresentacionAeat.periodo == f"{periodo}T",
        PresentacionAeat.estado.in_((PRESENTADA, SUSTITUIDA)),
    )))
    presentadas += list(sesion.scalars(select(DeclaracionPresentada).where(
        DeclaracionPresentada.empresa_id == empresa_id, DeclaracionPresentada.modelo == MODELO, DeclaracionPresentada.anio == anio, DeclaracionPresentada.periodo == periodo,
    )))
    return previa, sum((_ingresado(d) for d in presentadas), CERO)


def _ingresado(declaracion) -> Decimal:
    casillas = json.loads(declaracion.casillas or "{}")
    return Decimal(str(casillas["30"])) if "30" in casillas else declaracion.resultado


def registrar_externa_111(
    sesion: Session, ejercicio: Ejercicio, periodo: int, raiz_almacen: Path, *, trabajo: tuple = (0, Decimal(0), Decimal(0)), actividades: tuple = (0, Decimal(0), Decimal(0)), ingresado: Decimal | None = None,
    justificante: str, fecha: date | None, csv: str = "", pdf: bytes = b"", usuario: str | None = None,
) -> PresentacionAeat:
    """Anota un 111 presentado **fuera de este programa** (un asesor, la propia sede), con los importes que se declararon, sin generar fichero.

    Es complementaria si el trimestre ya constaba presentado. `trabajo` son las casillas 01-03 y `actividades` las 07-09 (perceptores, percepciones, retenciones); su suma de retenciones es la 28 e `ingresado` la casilla 30: en blanco, ese total menos lo ya ingresado.
    Como toda presentación, después no se borra.
    """
    exigir_base_real(sesion, ejercicio.empresa_id, "registrar la presentación")
    empresa_id = ejercicio.empresa_id
    previa, anterior = lo_anterior(sesion, empresa_id, ejercicio.anio, periodo, "complementaria")
    anterior = anterior or CERO
    justificante, csv = (justificante or "").strip(), (csv or "").strip().upper()
    if not JUSTIFICANTE_VALIDO.fullmatch(justificante):
        raise ErrorContable("El número de justificante son 13 dígitos")
    if sesion.scalar(select(PresentacionAeat.id).where(PresentacionAeat.justificante == justificante).limit(1)) is not None:
        raise ErrorContable(f"El justificante {justificante} ya está registrado en otra presentación")
    if csv and not CSV_VALIDO.fullmatch(csv):
        raise ErrorContable("El código seguro de verificación (CSV) son 16 caracteres, letras y números")
    if fecha is None:
        raise ErrorContable("Indique la fecha en que se presentó")
    if fecha > date.today() or fecha < periodo_de_fechas(ejercicio.anio, periodo)[0]:
        raise ErrorContable("La fecha de presentación no puede ser futura ni anterior al trimestre")
    retenciones = trabajo[2] + actividades[2]
    if ingresado is None:
        ingresado = retenciones - anterior
    if min(*trabajo, *actividades) < 0:
        raise ErrorContable("Los importes no pueden ser negativos")
    if ingresado < 0 or ingresado > retenciones:
        raise ErrorContable(f"El resultado a ingresar ({ingresado}) tiene que estar entre cero y las retenciones declaradas ({retenciones}). En una complementaria, las retenciones son el total, contando lo ya declarado")
    if any((percepciones or retenido) and not perceptores for perceptores, percepciones, retenido in (trabajo, actividades)):
        raise ErrorContable("Con retenciones tiene que haber al menos un perceptor")
    if pdf:
        if not pdf.startswith(b"%PDF"):
            raise ErrorContable("El justificante debe ser un PDF")
        if len(pdf) > MAXIMO_PDF:
            raise ErrorContable("El PDF del justificante pesa más de 10 MB")
        leido = leer_justificante(pdf)
        if leido is not None:
            if leido.modelo != MODELO or not leido.registro.startswith(f"{ejercicio.anio}{MODELO}"):
                raise ErrorContable("El PDF es de otro modelo o de otro ejercicio")
            if leido.justificante != justificante:
                raise ErrorContable(f"El justificante tecleado no coincide con el del PDF ({leido.justificante})")
    quien = usuario or _usuario()
    for antiguo in sesion.scalars(select(PresentacionAeat).where(
        PresentacionAeat.empresa_id == empresa_id, PresentacionAeat.modelo == MODELO, PresentacionAeat.anio == ejercicio.anio, PresentacionAeat.periodo == f"{periodo}T",
        PresentacionAeat.estado.in_((BORRADOR, GENERADA)),
    )):  # lo que estaba a medias se calculó sin contar con esta presentación
        if antiguo.estado == BORRADOR:
            sesion.delete(antiguo)
        else:
            antiguo.estado = DESCARTADA
            antiguo.eventos.append(PresentacionEvento(usuario=quien, evento="descartada", detalle="Se anotó una presentación hecha fuera del programa", momento=datetime.now()))
    casillas = {1: Decimal(trabajo[0]), 2: trabajo[1], 3: trabajo[2], 7: Decimal(actividades[0]), 8: actividades[1], 9: actividades[2], 28: retenciones, 29: -anterior, 30: ingresado}
    p = PresentacionAeat(
        empresa_id=empresa_id, modelo=MODELO, anio=ejercicio.anio, periodo=f"{periodo}T", estado=PRESENTADA, tipo_presentacion="normal" if previa is None else "complementaria",
        tipo_declaracion="I" if ingresado > 0 else "N", resultado=ingresado, casillas=json.dumps({str(k): str(v) for k, v in casillas.items() if v}),
        domiciliar=False, anterior_id=previa.id if isinstance(previa, PresentacionAeat) else None, creada_por=quien,
        justificante=justificante, csv=csv or None, presentada_en=datetime.combine(fecha, datetime.min.time()), presentada_por=quien,
        observaciones="Presentada fuera del programa y anotada a mano", criterio=FUERA_DEL_PROGRAMA,
    )
    p.eventos.append(PresentacionEvento(usuario=quien, evento="presentada", detalle=f"Anotada a mano (presentada fuera del programa) · justificante {justificante} · resultado {ingresado}", momento=datetime.now()))
    sesion.add(p)
    sesion.flush()
    if pdf:
        carpeta = _carpeta_aeat(raiz_almacen, ejercicio)
        carpeta.mkdir(parents=True, exist_ok=True)
        ruta = carpeta / f"{p.id}_justificante_{justificante}.pdf"
        ruta.write_bytes(pdf)
        p.respuesta_ruta = ruta.relative_to(Path(raiz_almacen)).as_posix()
        p.respuesta_sha256 = hashlib.sha256(pdf).hexdigest()
        _copiar_justificante(sesion, p, pdf)
    if isinstance(previa, PresentacionAeat):
        previa.estado = SUSTITUIDA
        previa.eventos.append(PresentacionEvento(usuario=quien, evento="sustituida", momento=datetime.now(), detalle=f"Complementada por la presentación {p.id} (justificante {justificante})"))
    sesion.flush()
    return p


def controlar_111(
    sesion: Session, ejercicio: Ejercicio, periodo: int, calculo: Calculo111, *, tipo_presentacion: str = "normal", domiciliar: bool = True, iban: str | None = None,
    nrc: str | None = None, nrc_importe: Decimal | None = None,
) -> list[Hallazgo]:
    desde, hasta = periodo_de_fechas(ejercicio.anio, periodo)
    hallazgos: list[Hallazgo] = []

    def hallazgo(codigo, gravedad, mensaje, referencia=""):
        hallazgos.append(Hallazgo(codigo, gravedad, mensaje, referencia))

    # 1. Periodo ya presentado: sólo se rectifica con una complementaria
    previa = presentada_del_periodo(sesion, ejercicio.empresa_id, ejercicio.anio, periodo, MODELO)
    if tipo_presentacion not in TIPOS_DE_PRESENTACION:
        hallazgo("tipo_de_presentacion_desconocido", ERROR, f"Tipo de presentación desconocido: {tipo_presentacion}")
    elif tipo_presentacion == "normal" and previa is not None:
        hallazgo("periodo_ya_presentado", ERROR, f"El {periodo}T {ejercicio.anio} del 111 ya está presentado: sólo se puede rectificar con una declaración complementaria", f"{periodo}T")
    elif tipo_presentacion != "normal":
        if previa is None:
            hallazgo("rectificativa_sin_presentada", ERROR, f"No hay un 111 del {periodo}T {ejercicio.anio} presentado que complementar", f"{periodo}T")
        elif not JUSTIFICANTE_VALIDO.fullmatch((previa.justificante or "").strip()):
            hallazgo("falta_justificante_anterior", ERROR, "La declaración que se complementa no tiene un nº de justificante de 13 dígitos: el fichero de una complementaria lo lleva", f"{periodo}T")
        if calculo[30] < 0:
            hallazgo("complementaria_con_menos_retenciones", ERROR, f"La complementaria sale con {calculo[30]}: ingresó más de lo que ahora corresponde. Eso no se corrige con una complementaria del 111 (es una solicitud de devolución de ingresos indebidos)", "30")

    # 2. Contabilidad del trimestre
    en_periodo = {a.identificador for a in sesion.scalars(select(Asiento).where(Asiento.ejercicio_id == ejercicio.id, Asiento.fecha >= desde, Asiento.fecha <= hasta))}
    for h in auditoria.asientos_descuadrados(sesion, ejercicio):
        if h.referencia in en_periodo:
            hallazgos.append(h)

    # 3. Lo que avisa el cálculo (retención no habitual, perceptor sin NIF…)
    for aviso in calculo.avisos:
        hallazgo("aviso_del_calculo", AVISO, aviso)

    # 4. Plazos y forma de pago
    p, dia = plazo(MODELO, ejercicio.anio, periodo), hoy()
    if tipo_presentacion == "normal" and dia > p.fin:
        hallazgo("presentacion_fuera_de_plazo", AVISO, f"El plazo de presentación terminó el {p.fin:%d/%m/%Y}: presentarlo ahora es extemporáneo y puede llevar recargo", f"{periodo}T")
    if calculo[30] > 0 and domiciliar:
        if not (iban or "").strip():
            hallazgo("domiciliacion_sin_iban", ERROR, "Para domiciliar el pago hace falta el IBAN de la empresa (ficha de la empresa)")
        if dia > p.fin_domiciliacion:
            hallazgo(
                "domiciliacion_fuera_de_plazo", ERROR if p.confirmado else AVISO,
                f"El plazo para domiciliar terminó el {p.fin_domiciliacion:%d/%m/%Y}{'' if p.confirmado else ' (fecha estimada)'}: elija pagar con NRC", f"{periodo}T",
            )
    if nrc and not NRC_VALIDO.fullmatch(nrc):
        hallazgo("nrc_no_valido", ERROR, "El NRC son 22 caracteres (letras mayúsculas y números)")
    elif calculo[30] > 0 and not domiciliar and not nrc:
        hallazgo("nrc_pendiente", AVISO, "Falta el NRC: se obtiene pagando en la sede de la AEAT («Pago mediante cargo en cuenta») con el importe exacto, y hay que tenerlo para presentar", f"{periodo}T")
    elif nrc and (calculo[30] <= 0 or domiciliar):
        hallazgo("nrc_sin_importe_a_ingresar", AVISO, "Se ha indicado un NRC pero este periodo no se paga con NRC", f"{periodo}T")
    elif nrc and nrc_importe is not None and nrc_importe != calculo[30]:
        hallazgo(
            "nrc_de_otro_importe", ERROR,
            f"El NRC se anotó cuando el resultado era {nrc_importe} y ahora es {calculo[30]}: un NRC sólo vale para el importe exacto con el que se pagó. Obtenga otro NRC o revise qué ha cambiado", f"{periodo}T",
        )
    return sorted(hallazgos, key=lambda h: (h.gravedad != ERROR, h.codigo, h.referencia))


def crear_borrador(
    sesion: Session, ejercicio: Ejercicio, periodo: int, *, tipo_presentacion: str = "normal", domiciliar: bool = True, nrc: str | None = None, usuario: str | None = None,
) -> tuple[PresentacionAeat, list[Hallazgo]]:
    """Calcula el 111 del trimestre y guarda un borrador con las casillas congeladas (sustituye al borrador anterior del mismo periodo)."""
    empresa = ejercicio.empresa
    previa, anterior_30 = lo_anterior(sesion, empresa.id, ejercicio.anio, periodo, tipo_presentacion)
    calculo = calcular_111(sesion, ejercicio, periodo, anterior_30=anterior_30)
    importe_nrc = importe_del_nrc(sesion, empresa.id, ejercicio.anio, periodo, nrc, calculo[30], MODELO)
    hallazgos = controlar_111(sesion, ejercicio, periodo, calculo, tipo_presentacion=tipo_presentacion, domiciliar=domiciliar, iban=empresa.iban, nrc=nrc, nrc_importe=importe_nrc)
    bloqueantes = [h for h in hallazgos if h.codigo in ("periodo_ya_presentado", "rectificativa_sin_presentada", "tipo_de_presentacion_desconocido")]
    if bloqueantes:  # lo que impide crear el borrador, no el primer error que salga
        raise ErrorContable(bloqueantes[0].mensaje)
    quien = usuario or _usuario()
    for antiguo in sesion.scalars(select(PresentacionAeat).where(
        PresentacionAeat.empresa_id == empresa.id, PresentacionAeat.modelo == MODELO, PresentacionAeat.anio == ejercicio.anio, PresentacionAeat.periodo == f"{periodo}T",
        PresentacionAeat.estado.in_((BORRADOR, GENERADA)),
    )):
        if antiguo.estado == BORRADOR:
            sesion.delete(antiguo)
        else:  # un fichero ya generado se conserva con su historia: puede que se haya llevado a la sede
            antiguo.estado = DESCARTADA
            antiguo.eventos.append(PresentacionEvento(usuario=quien, evento="descartada", detalle="Sustituida por un borrador nuevo", momento=datetime.now()))
    p = PresentacionAeat(
        empresa_id=empresa.id, modelo=MODELO, anio=ejercicio.anio, periodo=f"{periodo}T", estado=BORRADOR, tipo_presentacion=tipo_presentacion,
        tipo_declaracion=tipo_de_declaracion(calculo[30], domiciliar=domiciliar), resultado=calculo[30], casillas=json.dumps({str(k): str(v) for k, v in sorted(calculo.casillas.items())}),
        domiciliar=domiciliar, criterio=POR_PAGO, nrc=(nrc or None), nrc_importe=importe_nrc, anterior_id=previa.id if isinstance(previa, PresentacionAeat) else None, creada_por=quien,
    )
    p.eventos.append(PresentacionEvento(usuario=quien, evento="creada", detalle=f"{len(calculo.lineas)} retención(es); resultado {calculo[30]}"))
    sesion.add(p)
    sesion.flush()
    return p, hallazgos


def generar_fichero(sesion: Session, ejercicio: Ejercicio, presentacion: PresentacionAeat, raiz_almacen: Path, *, usuario: str | None = None) -> Path:
    """Genera el fichero del 111 de un borrador y lo guarda en el almacén (`<empresa>/<año>/aeat/`) con su huella y la versión del diseño. Vuelve a calcular y a controlar."""
    exigir_base_real(sesion, ejercicio.empresa_id, "generar el fichero para la sede")
    if presentacion.estado not in (BORRADOR, GENERADA):
        raise ErrorContable(f"Una presentación {presentacion.estado} no se puede volver a generar")
    empresa, periodo = ejercicio.empresa, int(presentacion.periodo[0])
    previa, anterior_30 = lo_anterior(sesion, empresa.id, ejercicio.anio, periodo, presentacion.tipo_presentacion)
    calculo = calcular_111(sesion, ejercicio, periodo, anterior_30=anterior_30)
    if {str(k): str(v) for k, v in sorted(calculo.casillas.items())} != json.loads(presentacion.casillas or "{}"):
        raise ErrorContable("Los asientos o lo presentado han cambiado desde que se creó el borrador: guarde el borrador de nuevo")
    hallazgos = controlar_111(
        sesion, ejercicio, periodo, calculo, tipo_presentacion=presentacion.tipo_presentacion, domiciliar=presentacion.domiciliar, iban=empresa.iban, nrc=presentacion.nrc,
        nrc_importe=presentacion.nrc_importe,
    )
    errores = [h.mensaje for h in hallazgos if h.gravedad == ERROR]
    if errores:
        raise ErrorContable("No se puede generar el fichero: " + "; ".join(errores))
    tipo = tipo_de_declaracion(calculo[30], domiciliar=presentacion.domiciliar)
    declaracion = Declaracion111(
        nif=(empresa.nif or "").strip(), nombre=empresa.nombre[:60], ejercicio=ejercicio.anio, periodo=f"{periodo}T", tipo=tipo, casillas=dict(calculo.casillas),
        iban=(empresa.iban or "").replace(" ", "") if tipo == "U" else "", complementaria=previa is not None, justificante_anterior=(previa.justificante or "").strip() if previa is not None else "",
    )
    datos = generar(declaracion).encode(CODIFICACION)
    carpeta = Path(raiz_almacen) / f"{empresa.codigo:03d}" / str(ejercicio.anio) / "aeat"
    carpeta.mkdir(parents=True, exist_ok=True)
    nombre = nombre_para_presentar(empresa, "111", ejercicio.anio, presentacion.periodo, presentacion.tipo_presentacion, "111")
    ruta = carpeta / f"{presentacion.id}_{nombre}"
    ruta.write_bytes(datos)
    quien = usuario or _usuario()
    presentacion.estado = GENERADA
    presentacion.tipo_declaracion = tipo
    presentacion.diseno_version, presentacion.diseno_sha256 = DISENO_VERSION, DISENO_SHA256
    presentacion.fichero_nombre, presentacion.fichero_sha256 = nombre, hashlib.sha256(datos).hexdigest()
    presentacion.fichero_ruta = ruta.relative_to(Path(raiz_almacen)).as_posix()
    presentacion.eventos.append(PresentacionEvento(usuario=quien, evento="fichero_generado", detalle=f"{nombre} · {len(datos)} bytes · diseño {DISENO_VERSION}", momento=datetime.now()))
    sesion.flush()
    return ruta


@dataclass
class PagoRetenciones:
    """Si lo retenido del trimestre se ha ingresado ya, según la contabilidad: cargos a la 4751 desde el fin del trimestre hasta el mes siguiente al plazo."""

    retenido: Decimal
    pagado: Decimal = CERO
    pagos: list[tuple[date, str, Decimal]] = field(default_factory=list)  # (fecha, asiento, importe)

    @property
    def pendiente(self) -> Decimal:
        return self.retenido - self.pagado


def pago_del_periodo(sesion: Session, ejercicio: Ejercicio, periodo: int, retenido: Decimal) -> PagoRetenciones | None:
    """`None` si no hay retenciones que pagar en el trimestre."""
    if retenido <= 0:
        return None
    _, hasta = periodo_de_fechas(ejercicio.anio, periodo)
    limite = hasta + timedelta(days=60)  # el ingreso se hace en el mes siguiente; dos meses cubren cualquier retraso razonable
    pagos = []
    for a in sesion.scalars(select(Asiento).where(Asiento.ejercicio_id.in_(select(Ejercicio.id).where(Ejercicio.empresa_id == ejercicio.empresa_id)), Asiento.fecha > hasta, Asiento.fecha <= limite).order_by(Asiento.fecha)):
        if a.subtipo in SUBTIPOS_QUE_NO_SON_OPERACIONES:
            continue
        cargo = sum((ap.debe - ap.haber for ap in a.apuntes if ap.cuenta.codigo.startswith("4751")), CERO)
        if cargo > 0:
            pagos.append((a.fecha, a.identificador, cargo))
    return PagoRetenciones(retenido, sum((p[2] for p in pagos), CERO), pagos)
