"""Modelos de dominio del robot de descarga de TXT del SRI."""

from __future__ import annotations

import calendar
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo

#: El portal del SRI usa la hora de Ecuador (UTC-5). Lambda corre en UTC, así
#: que el día "de hoy" debe calcularse en esta zona para no consultar fechas
#: que el portal todavía considera futuras.
ZONA_HORARIA_SRI = ZoneInfo("America/Guayaquil")

#: Etiquetas del desplegable "Tipo de comprobante" del portal, tomadas de las
#: pantallas reales. Coinciden letra por letra con las opciones del ``select``.
_ETIQUETAS: dict[str, str] = {
    "01": "Factura",
    "03": "Liquidación de compra de bienes y prestación de servicios",
    "04": "Notas de Crédito",
    "05": "Notas de Débito",
    "06": "Guías de Remisión",
    "07": "Comprobante de Retención",
}

#: Valor de la opción en el desplegable de "Comprobantes electrónicos
#: recibidos". El portal no reutiliza los códigos de la ficha técnica: numera
#: sus cinco tipos como 1, 2, 3, 4 y 6. Confirmado en octubre de 2026.
_VALORES_PORTAL: dict[str, str] = {
    "01": "1",
    "03": "2",
    "04": "3",
    "05": "4",
    "07": "6",
}

#: Valor de la opción en el desplegable de "Comprobantes electrónicos
#: emitidos". Esta pantalla sí incluye guías de remisión y numera los seis
#: tipos de forma consecutiva. Confirmado en diciembre de 2026.
_VALORES_PORTAL_EMITIDOS: dict[str, str] = {
    "01": "1",
    "03": "2",
    "04": "3",
    "05": "4",
    "06": "5",
    "07": "6",
}


#: Ambiente usado cuando no se indica otro.
AMBIENTE_POR_DEFECTO = "dev"

#: Nombre corto y estable de cada tipo, para los archivos de datos.
_SLUGS: dict[str, str] = {
    "01": "facturas",
    "03": "liquidaciones-compra",
    "04": "notas-credito",
    "05": "notas-debito",
    "06": "guias-remision",
    "07": "retenciones",
}


class TipoComprobante(StrEnum):
    """Códigos de tipo de comprobante electrónico del SRI.

    Los valores corresponden a la tabla 3 de la ficha técnica de comprobantes
    electrónicos offline (``docs/guia-tecnica-sri.md``): ``01`` Factura, ``03``
    Liquidación de compra, ``04`` Nota de crédito, ``05`` Nota de débito y
    ``07`` Comprobante de retención.

    El portal numera sus opciones de otra forma; para eso están
    :attr:`valor_portal` (recibidos) y :attr:`valor_portal_emitidos`
    (emitidos). La guía de remisión (``06``) solo aparece en el desplegable de
    emitidos.
    """

    FACTURA = "01"
    LIQUIDACION_COMPRA = "03"
    NOTA_CREDITO = "04"
    NOTA_DEBITO = "05"
    GUIA_REMISION = "06"
    RETENCION = "07"

    @property
    def etiqueta(self) -> str:
        """Etiqueta visible en el portal."""
        return _ETIQUETAS[self.value]

    @property
    def valor_portal(self) -> str:
        """Valor de la opción en el ``select`` de comprobantes **recibidos**."""
        return _VALORES_PORTAL[self.value]

    @property
    def valor_portal_emitidos(self) -> str:
        """Valor de la opción en el ``select`` de comprobantes **emitidos**."""
        return _VALORES_PORTAL_EMITIDOS[self.value]

    @property
    def es_recibido(self) -> bool:
        """Indica si el tipo existe en la pantalla de comprobantes recibidos."""
        return self.value in _VALORES_PORTAL

    @property
    def slug(self) -> str:
        """Nombre corto para los archivos: ``facturas``, ``notas-credito``…"""
        return _SLUGS[self.value]

    @classmethod
    def desde_codigo(cls, codigo: str) -> TipoComprobante:
        """Devuelve el tipo a partir de su código de la ficha técnica.

        Acepta ``"01"`` y también ``"1"``. No acepta los valores del portal
        (``"2"``, ``"3"``, ``"4"``, ``"6"``) porque se solapan con códigos
        oficiales distintos y sería ambiguo: en la configuración se usa
        siempre el código oficial.
        """
        normalizado = codigo.strip().zfill(2)
        try:
            return cls(normalizado)
        except ValueError as error:
            validos = ", ".join(miembro.value for miembro in cls)
            raise ValueError(f"Tipo de comprobante desconocido: {codigo!r}. Use uno de: {validos}.") from error


class Flujo(StrEnum):
    """Flujo de comprobantes que procesa una ejecución.

    Se mantiene como parámetro explícito para que la Lambda pueda atender
    recibidos, emitidos o ambos sin cambiar el contrato existente: el valor por
    defecto sigue siendo ``recibidos``.
    """

    RECIBIDOS = "recibidos"
    EMITIDOS = "emitidos"
    AMBOS = "ambos"

    @classmethod
    def desde_texto(cls, valor: str | None) -> Flujo:
        """Normaliza ``recibidos``, ``emitidas`` y sus plurales.

        Acepta el término que usa el portal ("emitidas") porque es el que
        aparece en la documentación y en los nombres de archivo.
        """
        if valor is None or not str(valor).strip():
            return cls.RECIBIDOS
        normalizado = str(valor).strip().lower()
        equivalencias = {
            "recibido": cls.RECIBIDOS,
            "recibidos": cls.RECIBIDOS,
            "recibida": cls.RECIBIDOS,
            "recibidas": cls.RECIBIDOS,
            "emitido": cls.EMITIDOS,
            "emitidos": cls.EMITIDOS,
            "emitida": cls.EMITIDOS,
            "emitidas": cls.EMITIDOS,
            "ambos": cls.AMBOS,
            "todos": cls.AMBOS,
        }
        try:
            return equivalencias[normalizado]
        except KeyError as error:
            validos = ", ".join(miembro.value for miembro in cls)
            raise ValueError(f"Flujo desconocido: {valor!r}. Use uno de: {validos}.") from error


class EstadoEmitido(StrEnum):
    """Estado de autorización de los comprobantes emitidos.

    El portal filtra por uno de los tres estados y entrega un reporte distinto
    para cada uno. El robot consulta los tres por defecto.
    """

    AUTORIZADO = "AUT"
    NO_AUTORIZADO = "NAT"
    POR_PROCESAR = "PPR"

    @property
    def etiqueta(self) -> str:
        """Etiqueta visible en el portal y en el manifiesto."""
        return _ETIQUETAS_ESTADO[self.value]

    @property
    def slug(self) -> str:
        """Nombre corto y estable para los archivos."""
        return _SLUGS_ESTADO[self.value]

    @classmethod
    def desde_texto(cls, valor: str) -> EstadoEmitido:
        """Convierte ``AUT``, ``autorizados`` o ``Autorizados`` en el estado."""
        normalizado = valor.strip()
        for estado in cls:
            if normalizado.upper() == estado.value:
                return estado
        for estado in cls:
            if _normalizar_texto(normalizado) in {_normalizar_texto(estado.slug), _normalizar_texto(estado.etiqueta)}:
                return estado
        validos = ", ".join(estado.value for estado in cls)
        raise ValueError(f"Estado de emisión desconocido: {valor!r}. Use uno de: {validos}.")


_ETIQUETAS_ESTADO: dict[str, str] = {
    EstadoEmitido.AUTORIZADO.value: "Autorizados",
    EstadoEmitido.NO_AUTORIZADO.value: "No Autorizados",
    EstadoEmitido.POR_PROCESAR.value: "Por Procesar",
}

_SLUGS_ESTADO: dict[str, str] = {
    EstadoEmitido.AUTORIZADO.value: "autorizados",
    EstadoEmitido.NO_AUTORIZADO.value: "no-autorizados",
    EstadoEmitido.POR_PROCESAR.value: "por-procesar",
}


def _normalizar_texto(texto: str) -> str:
    """Minúsculas, sin acentos y con espacios simples, para comparar etiquetas."""
    sin_acentos = "".join(
        caracter for caracter in unicodedata.normalize("NFKD", texto) if not unicodedata.combining(caracter)
    )
    return " ".join(sin_acentos.lower().split())


@dataclass(frozen=True, slots=True)
class Periodo:
    """Período de emisión consultado en el portal.

    En comprobantes recibidos ``dia`` en ``None`` significa "Todos", que es lo
    que permite abarcar el mes completo en una sola consulta. En emitidos el
    portal solo acepta un día, así que el pipeline expande el mes completo con
    :func:`dias_del_periodo`.
    """

    anio: int
    mes: int
    dia: int | None = None

    def __post_init__(self) -> None:
        if not 2000 <= self.anio <= 2100:
            raise ValueError(f"Año fuera de rango: {self.anio}")
        if not 1 <= self.mes <= 12:
            raise ValueError(f"Mes fuera de rango: {self.mes}")
        if self.dia is not None and not 1 <= self.dia <= 31:
            raise ValueError(f"Día fuera de rango: {self.dia}")

    @property
    def clave(self) -> str:
        """Clave compacta del período, usada en nombres de archivo."""
        base = f"{self.anio:04d}-{self.mes:02d}"
        return base if self.dia is None else f"{base}-{self.dia:02d}"

    @property
    def mes_clave(self) -> str:
        """Clave mensual (``YYYY-MM``) aunque el período apunte a un día."""
        return f"{self.anio:04d}-{self.mes:02d}"

    @property
    def es_mes_completo(self) -> bool:
        return self.dia is None

    @classmethod
    def desde_texto(cls, texto: str) -> Periodo:
        """Parsea ``YYYY-MM`` o ``YYYY-MM-DD``."""
        partes = texto.strip().split("-")
        if len(partes) not in (2, 3):
            raise ValueError(f"Período inválido: {texto!r}. Use YYYY-MM o YYYY-MM-DD.")
        anio = int(partes[0])
        mes = int(partes[1])
        dia = int(partes[2]) if len(partes) == 3 else None
        return cls(anio=anio, mes=mes, dia=dia)


def hoy_en_ecuador() -> date:
    """Devuelve la fecha actual en la zona horaria del portal del SRI."""
    return datetime.now(tz=ZONA_HORARIA_SRI).date()


def dias_del_periodo(periodo: Periodo, hoy: date) -> tuple[date, ...]:
    """Días del período que el portal permite consultar, en orden.

    La pantalla de emitidos solo admite una fecha de emisión y exige que sea
    **estrictamente menor** a la fecha actual: el propio día de hoy se rechaza
    con "la fecha ingresada debe ser menor a la fecha actual". Por eso se
    recorren los días anteriores a ``hoy`` (calculado en hora de Ecuador). Un
    período futuro devuelve una tupla vacía.
    """
    if periodo.dia is not None:
        candidato = date(periodo.anio, periodo.mes, periodo.dia)
        return (candidato,) if candidato < hoy else ()

    ultimo = calendar.monthrange(periodo.anio, periodo.mes)[1]
    dias: list[date] = []
    for dia in range(1, ultimo + 1):
        candidato = date(periodo.anio, periodo.mes, dia)
        if candidato >= hoy:
            break
        dias.append(candidato)
    return tuple(dias)


@dataclass(frozen=True, slots=True)
class Credenciales:
    """Credenciales de acceso al portal del SRI.

    ``ruc`` es el identificador que se escribe en "RUC / C.I. / Pasaporte":
    el RUC de 13 dígitos tal como lo muestra el portal. Si se configura la
    cédula de 10 dígitos, se completa con ``001`` al iniciar sesión, que es la
    forma en que el SRI compone el RUC de una persona natural.

    ``clave_adicional`` corresponde al campo opcional "C.I. adicional" y solo
    se envía si se configura.
    """

    ruc: str
    password: str
    clave_adicional: str = ""

    def __post_init__(self) -> None:
        if not self.ruc.isdigit():
            raise ValueError(f"El RUC debe ser numérico: {self.ruc!r}")
        if len(self.ruc) not in (10, 13):
            raise ValueError(f"El RUC debe tener 10 o 13 dígitos: {self.ruc!r}")

    @property
    def usuario_portal(self) -> str:
        """Identificador que se escribe en el campo del formulario de acceso."""
        return self.ruc if len(self.ruc) == 13 else f"{self.ruc}001"

    @property
    def requiere_clave_adicional(self) -> bool:
        return bool(self.clave_adicional)


@dataclass(frozen=True, slots=True)
class ConfigRuc:
    """Configuración de un contribuyente procesado por el robot."""

    ruc: str
    credenciales: Credenciales
    tipos: tuple[TipoComprobante, ...] = field(default_factory=tuple)
    #: Tipos por defecto para el flujo de comprobantes emitidos. Si está vacío
    #: se usan los seis tipos que ofrece esa pantalla.
    tipos_emitidos: tuple[TipoComprobante, ...] = field(default_factory=tuple)
    activo: bool = True
    etiqueta: str = ""


@dataclass(frozen=True, slots=True)
class ResultadoDescarga:
    """Resultado de descargar el TXT y los XML de un tipo de comprobante en un período."""

    ruc: str
    periodo: Periodo
    tipo: TipoComprobante
    clave_txt: str
    claves_acceso: tuple[str, ...]
    bytes_txt: int
    tarea_captcha: str = ""
    xmls_descargados: int = 0
    rutas_xml: tuple[str, ...] = ()

    @property
    def total_claves(self) -> int:
        return len(self.claves_acceso)

    def a_dict(self) -> dict[str, Any]:
        return {
            "ruc": self.ruc,
            "periodo": self.periodo.clave,
            "tipo": self.tipo.value,
            "tipoEtiqueta": self.tipo.etiqueta,
            "claveTxt": self.clave_txt,
            "bytes": self.bytes_txt,
            "totalClaves": self.total_claves,
            "tareaCaptcha": self.tarea_captcha,
            "xmlsDescargados": self.xmls_descargados,
            "rutasXml": list(self.rutas_xml),
        }


@dataclass(frozen=True, slots=True)
class ResultadoEmitidas:
    """Resultado mensual de un tipo y estado de comprobantes emitidos.

    El portal entrega un reporte por día, estado y tipo. El pipeline combina
    todos los días del mes en un único TXT y guarda un RIDE por comprobante.
    """

    ruc: str
    periodo: Periodo
    tipo: TipoComprobante
    estado: EstadoEmitido
    clave_txt: str
    claves_acceso: tuple[str, ...]
    bytes_txt: int
    dias_consultados: int = 0
    #: Días del período realmente consultados (ISO). Permite saber si el TXT
    #: mensual guardado cubre todo el rango pedido o quedó a medias.
    dias_consultados_lista: tuple[str, ...] = ()
    dias_con_datos: int = 0
    dias_sin_datos: tuple[str, ...] = ()
    rides_descargados: int = 0
    rides_omitidos_existentes: int = 0
    rutas_ride: tuple[str, ...] = ()

    @property
    def total_claves(self) -> int:
        return len(self.claves_acceso)

    def a_dict(self) -> dict[str, Any]:
        return {
            "ruc": self.ruc,
            "periodo": self.periodo.mes_clave,
            "tipo": self.tipo.value,
            "tipoEtiqueta": self.tipo.etiqueta,
            "estado": self.estado.value,
            "estadoEtiqueta": self.estado.etiqueta,
            "claveTxt": self.clave_txt,
            "bytes": self.bytes_txt,
            "totalClaves": self.total_claves,
            "diasConsultados": self.dias_consultados,
            "diasConsultadosLista": list(self.dias_consultados_lista),
            "diasConDatos": self.dias_con_datos,
            "diasSinDatos": list(self.dias_sin_datos),
            "ridesDescargados": self.rides_descargados,
            "ridesOmitidosExistentes": self.rides_omitidos_existentes,
            "totalRides": self.rides_descargados + self.rides_omitidos_existentes,
            "rutasRide": list(self.rutas_ride),
        }
