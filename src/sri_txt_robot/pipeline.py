"""Orquestación del robot: RUC × período × tipo de comprobante.

Atiende dos flujos del portal:

- **recibidos**: una consulta mensual por tipo (comportamiento histórico).
- **emitidos**: el portal solo filtra por día, así que el mes se recorre día a
  día, se combinan los reportes y se guarda el RIDE de cada comprobante.

El robot es **idempotente**: si el TXT de una combinación ya existe en el
almacenamiento, no se vuelve a descargar salvo que se fuerce. Esto permite
reintentar la invocación tras un fallo parcial sin repetir consultas ni volver
a golpear el portal.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from .config import RobotConfig
from .logging import obtener_logger
from .manifest import (
    extraer_claves,
    fusionar_reportes,
    nombre_claves,
    nombre_claves_emitidas,
    nombre_manifiesto,
    nombre_txt,
    nombre_txt_emitidas,
)
from .models import (
    ConfigRuc,
    EstadoEmitido,
    Flujo,
    Periodo,
    ResultadoDescarga,
    ResultadoEmitidas,
    TipoComprobante,
    dias_del_periodo,
    hoy_en_ecuador,
)
from .portal.emitted import (
    ConsultaEmitidosError,
    consultar_y_descargar_emitidos,
    navegar_a_emitidos,
)
from .portal.emitted import (
    configurar_filtros as configurar_filtros_emitidos,
)
from .portal.login import iniciar_sesion
from .portal.logout import cerrar_sesion
from .portal.received import (
    ConsultaSRIError,
    ResumenXml,
    SinDatosError,
    configurar_filtros,
    consultar_y_descargar,
    descargar_xmls_de_tabla,
    navegar_a_recibidos,
)
from .portal.received import (
    ResultadoDescarga as DescargaPortal,
)
from .portal.selectors import Selectores
from .portal.session import Navegador
from .storage import Almacenamiento

logger = obtener_logger(__name__)


def _ahora() -> str:
    """Marca de tiempo ISO-8601 en UTC."""
    return datetime.now(tz=UTC).isoformat()


def _fusionar_descargas(
    anteriores: dict[str, Any] | None,
    nuevas: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Combina las descargas del manifiesto previo con las de esta ejecución.

    Queda una entrada por tipo de comprobante y gana la más reciente, que es la
    de ``nuevas``. Así una ejecución que no descarga nada (porque todo estaba en
    S3) no borra el detalle de lo que sí se guardó antes.
    """
    por_tipo: dict[str, dict[str, Any]] = {}
    for descarga in (anteriores or {}).get("descargas", []):
        if isinstance(descarga, dict) and descarga.get("tipo"):
            por_tipo[str(descarga["tipo"])] = descarga
    for descarga in nuevas:
        if descarga.get("tipo"):
            por_tipo[str(descarga["tipo"])] = descarga
    return [por_tipo[tipo] for tipo in sorted(por_tipo)]


def _fusionar_emitidas(
    anteriores: dict[str, Any] | None,
    nuevas: list[dict[str, Any]],
) -> dict[str, Any]:
    """Combina las descargas de emitidos del manifiesto previo y las nuevas.

    Queda una entrada por ``(tipo, estado)`` y gana la más reciente. El bloque
    ``emitidas`` es hermano de ``descargas``: la estructura de recibidos no
    cambia para no romper a los consumidores actuales.
    """
    por_clave: dict[tuple[str, str], dict[str, Any]] = {}
    for descarga in (anteriores or {}).get("descargas", []):
        if isinstance(descarga, dict) and descarga.get("tipo") and descarga.get("estado"):
            por_clave[(str(descarga["tipo"]), str(descarga["estado"]))] = descarga
    for descarga in nuevas:
        if descarga.get("tipo") and descarga.get("estado"):
            por_clave[(str(descarga["tipo"]), str(descarga["estado"]))] = descarga

    ordenadas = [por_clave[clave] for clave in sorted(por_clave)]
    return {
        "descargas": ordenadas,
        "totalClaves": sum(int(descarga.get("totalClaves", 0)) for descarga in ordenadas),
        "totalRides": sum(
            int(descarga.get("totalRides", descarga.get("ridesDescargados", 0))) for descarga in ordenadas
        ),
    }


@dataclass(frozen=True, slots=True)
class Opciones:
    """Parámetros de una ejecución del robot."""

    periodos: tuple[Periodo, ...]
    tipos: tuple[TipoComprobante, ...] = ()
    ruc: str = ""
    forzar: bool = False
    max_intentos_captcha: int = 3
    descargar_xmls: bool = True
    event_id: str = ""
    run_id: str = ""
    #: Flujo a ejecutar: recibidos (por defecto), emitidos o ambos.
    flujo: Flujo = Flujo.RECIBIDOS
    #: Tipos del flujo de emitidos; si está vacío se usan los del RUC o los seis.
    tipos_emitidos: tuple[TipoComprobante, ...] = ()
    #: Estados de autorización de emitidos; si está vacío se consultan los tres.
    estados_emitidos: tuple[EstadoEmitido, ...] = ()


@dataclass(slots=True)
class Resumen:
    """Resultado agregado de una ejecución."""

    resultados: list[ResultadoDescarga] = field(default_factory=list)
    omitidos: list[str] = field(default_factory=list)
    sin_datos: list[str] = field(default_factory=list)
    fallos: list[dict[str, str]] = field(default_factory=list)
    emitidas: list[ResultadoEmitidas] = field(default_factory=list)

    @property
    def total_claves(self) -> int:
        return sum(resultado.total_claves for resultado in self.resultados)

    @property
    def total_claves_emitidas(self) -> int:
        return sum(resultado.total_claves for resultado in self.emitidas)

    @property
    def total_rides(self) -> int:
        return sum(resultado.rides_descargados + resultado.rides_omitidos_existentes for resultado in self.emitidas)

    def a_dict(self) -> dict[str, Any]:
        return {
            "descargados": [resultado.a_dict() for resultado in self.resultados],
            "omitidos": self.omitidos,
            "sinDatos": self.sin_datos,
            "fallos": self.fallos,
            "totalClaves": self.total_claves,
            "emitidas": [resultado.a_dict() for resultado in self.emitidas],
            "totalClavesEmitidas": self.total_claves_emitidas,
            "totalRides": self.total_rides,
        }


class Robot:
    """Descarga comprobantes recibidos y emitidos del portal del SRI."""

    def __init__(
        self,
        configuracion: RobotConfig,
        selectores: Selectores,
        almacenamiento: Almacenamiento,
        *,
        preparar_runtime: Callable[[], None] | None = None,
    ) -> None:
        self._configuracion = configuracion
        self._selectores = selectores
        self._almacenamiento = almacenamiento

        # Se ejecuta una sola vez, justo antes de abrir el navegador y solo si
        # hay descargas pendientes. Así una invocación sin trabajo no copia el
        # perfil ni descarga el bundle del navegador.
        self._preparar_runtime = preparar_runtime
        self._runtime_listo = False

    def ejecutar(self, opciones: Opciones) -> Resumen:
        """Ejecuta el robot para todos los RUC configurados."""
        self._inicio = datetime.now(tz=UTC)
        resumen = Resumen()

        rucs = [ruc for ruc in self._configuracion.rucs_activos() if not opciones.ruc or ruc.ruc == opciones.ruc]

        if not rucs:
            logger.warning("no hay RUC configurados para procesar", extra={"ruc": opciones.ruc})
            return resumen

        logger.info(
            "iniciando ejecución del robot",
            extra={
                "rucs": [ruc.ruc for ruc in rucs],
                "periodos": [periodo.clave for periodo in opciones.periodos],
                "tipos": [tipo.value for tipo in opciones.tipos],
                "tipos_emitidos": [tipo.value for tipo in opciones.tipos_emitidos],
                "estados_emitidos": [estado.value for estado in opciones.estados_emitidos],
                "flujo": opciones.flujo.value,
            },
        )

        if opciones.flujo in (Flujo.RECIBIDOS, Flujo.AMBOS):
            for ruc in rucs:
                self._procesar_ruc(ruc, opciones, resumen)

        if opciones.flujo in (Flujo.EMITIDOS, Flujo.AMBOS):
            for ruc in rucs:
                self._procesar_ruc_emitidas(ruc, opciones, resumen)

        return resumen

    # -- Interno --------------------------------------------------------

    def _procesar_ruc(self, ruc: ConfigRuc, opciones: Opciones, resumen: Resumen) -> None:
        tipos = opciones.tipos or ruc.tipos or tuple(TipoComprobante)
        if not tipos:
            logger.warning("no hay tipos de comprobante configurados", extra={"ruc": ruc.ruc})
            return

        # Se descarta por idempotencia cada combinación período × tipo que ya
        # esté descargada, pero se abre una sola sesión para todos los períodos
        # pedidos: es más rápido y menos expuesto para el portal.
        #
        # Cuando se pide descargar XML, un tipo con TXT ya guardado sigue
        # necesitando procesarse para bajar los XML que falten, pero sin
        # volver a descargar el TXT.
        pendientes: dict[str, list[TipoComprobante]] = {}
        txt_ya_existia: dict[tuple[str, str], bool] = {}
        for periodo in opciones.periodos:
            pendientes_periodo: list[TipoComprobante] = []
            for tipo in tipos:
                clave_txt = nombre_txt(ruc.ruc, periodo.clave, tipo, ambiente=self._ambiente())
                ya_existia = not opciones.forzar and self._almacenamiento.existe(clave_txt)
                txt_ya_existia[(periodo.clave, tipo.value)] = ya_existia
                # Con el TXT guardado solo se sigue si hay que bajar XML.
                if not ya_existia or opciones.descargar_xmls:
                    pendientes_periodo.append(tipo)
            omitidos = [tipo.value for tipo in tipos if tipo not in pendientes_periodo]
            if omitidos:
                logger.info(
                    "descargas omitidas por idempotencia",
                    extra={"ruc": ruc.ruc, "periodo": periodo.clave, "tipos": omitidos},
                )
                resumen.omitidos.extend(f"{ruc.ruc}/{periodo.clave}/{codigo}" for codigo in omitidos)
            if pendientes_periodo:
                pendientes[periodo.clave] = pendientes_periodo

        if not pendientes:
            return

        self._asegurar_runtime()
        estado_sesion = self._ruta_estado(ruc.ruc)

        try:
            with Navegador(self._configuracion.portal, estado_sesion) as navegador:
                pagina = navegador.pagina
                if pagina is None:
                    raise RuntimeError("No se pudo crear la página del navegador.")

                iniciar_sesion(
                    pagina,
                    ruc.credenciales,
                    self._selectores,
                    self._url_entrada(),
                )

                try:
                    for periodo in opciones.periodos:
                        tipos_pendientes = pendientes.get(periodo.clave, [])
                        if not tipos_pendientes:
                            continue
                        for tipo in tipos_pendientes:
                            self._procesar_tipo(
                                pagina,
                                ruc,
                                periodo,
                                tipo,
                                opciones,
                                resumen,
                                txt_ya_existia=txt_ya_existia.get((periodo.clave, tipo.value), False),
                            )
                        self._guardar_manifiesto(ruc.ruc, periodo, resumen, opciones)
                finally:
                    # Se cierra la sesión siempre, incluso si una descarga falló.
                    if cerrar_sesion(pagina, self._selectores):
                        # Las cookies quedaron invalidadas: no se guardan.
                        navegador.olvidar_estado()
        except Exception as error:  # noqa: BLE001 - se registra y se continúa con el siguiente RUC
            logger.exception("fallo al procesar el RUC", extra={"ruc": ruc.ruc})
            resumen.fallos.append({"ruc": ruc.ruc, "error": str(error)})

    def _procesar_ruc_emitidas(self, ruc: ConfigRuc, opciones: Opciones, resumen: Resumen) -> None:
        """Procesa comprobantes emitidos para un RUC.

        El portal de emitidos filtra por **un día**, un tipo y un estado. El
        pipeline expande cada período mensual en sus días (nunca posteriores a
        hoy) y combina los TXT diarios en un único archivo mensual por tipo y
        estado. Los RIDE se guardan en cuanto se consulta cada día.
        """
        tipos = opciones.tipos_emitidos or ruc.tipos_emitidos or tuple(TipoComprobante)
        estados = opciones.estados_emitidos or tuple(EstadoEmitido)
        if not tipos or not estados:
            logger.warning("no hay tipos o estados de emitidos para procesar", extra={"ruc": ruc.ruc})
            return

        hoy = hoy_en_ecuador()
        pendientes: list[tuple[Periodo, tuple[date, ...], TipoComprobante, EstadoEmitido]] = []
        periodos_tocados: dict[str, Periodo] = {}

        for periodo in opciones.periodos:
            dias = dias_del_periodo(periodo, hoy)
            mes = Periodo(anio=periodo.anio, mes=periodo.mes)
            if not dias:
                logger.info(
                    "período de emitidos sin días consultables",
                    extra={"ruc": ruc.ruc, "periodo": periodo.clave},
                )
                resumen.sin_datos.append(f"{ruc.ruc}/{periodo.mes_clave}/emitidas")
                continue

            for tipo in tipos:
                for estado in estados:
                    if not opciones.forzar and self._emitidas_completas(
                        ruc.ruc, periodo.mes_clave, tipo, estado, dias
                    ):
                        resumen.omitidos.append(f"{ruc.ruc}/{periodo.mes_clave}/emitidas/{tipo.value}/{estado.value}")
                        continue
                    pendientes.append((mes, dias, tipo, estado))
                    periodos_tocados[mes.clave] = mes

        if not pendientes:
            return

        logger.info(
            "iniciando descarga de comprobantes emitidos",
            extra={
                "ruc": ruc.ruc,
                "periodos": list(periodos_tocados),
                "tipos": [tipo.value for tipo in tipos],
                "estados": [estado.value for estado in estados],
                "combinaciones": len(pendientes),
            },
        )

        self._asegurar_runtime()
        estado_sesion = self._ruta_estado(ruc.ruc)

        try:
            with Navegador(self._configuracion.portal, estado_sesion) as navegador:
                pagina = navegador.pagina
                if pagina is None:
                    raise RuntimeError("No se pudo crear la página del navegador.")

                iniciar_sesion(
                    pagina,
                    ruc.credenciales,
                    self._selectores,
                    self._url_entrada(),
                )

                try:
                    navegar_a_emitidos(pagina, self._selectores)
                    for periodo, dias, tipo, estado in pendientes:
                        self._procesar_tipo_emitidas(
                            pagina,
                            ruc,
                            periodo,
                            dias,
                            tipo,
                            estado,
                            opciones,
                            resumen,
                        )
                    for periodo in periodos_tocados.values():
                        self._guardar_manifiesto(ruc.ruc, periodo, resumen, opciones)
                finally:
                    if cerrar_sesion(pagina, self._selectores):
                        navegador.olvidar_estado()
        except Exception as error:  # noqa: BLE001 - se registra y se continúa con el siguiente RUC
            logger.exception("fallo al procesar comprobantes emitidos del RUC", extra={"ruc": ruc.ruc})
            resumen.fallos.append({"ruc": ruc.ruc, "flujo": "emitidos", "error": str(error)})

    def _procesar_tipo_emitidas(
        self,
        pagina: Any,
        ruc: ConfigRuc,
        periodo: Periodo,
        dias: tuple[date, ...],
        tipo: TipoComprobante,
        estado: EstadoEmitido,
        opciones: Opciones,
        resumen: Resumen,
    ) -> None:
        """Recorre los días de un mes para un tipo y estado de emitidos."""
        directorio = self._directorio_descargas()
        contenidos: list[bytes] = []
        dias_consultados: list[str] = []
        dias_con_datos = 0
        dias_sin_datos: list[str] = []
        rides_descargados = 0
        rides_omitidos = 0
        rutas_ride: list[str] = []
        fallos: list[dict[str, str]] = []

        for dia in dias:
            try:
                configurar_filtros_emitidos(pagina, self._selectores, dia, tipo, estado)
                resultado = consultar_y_descargar_emitidos(
                    pagina,
                    self._selectores,
                    directorio,
                    almacenamiento=self._almacenamiento,
                    ruc=ruc.ruc,
                    periodo=periodo.mes_clave,
                    tipo=tipo,
                    estado=estado,
                    ambiente=self._ambiente(),
                    forzar=opciones.forzar,
                )
            except ConsultaEmitidosError as error:
                logger.warning(
                    "fallo al consultar emitidos de un día",
                    extra={
                        "ruc": ruc.ruc,
                        "periodo": periodo.mes_clave,
                        "tipo": tipo.value,
                        "estado": estado.value,
                        "dia": dia.isoformat(),
                        "error": str(error),
                    },
                )
                fallos.append({"dia": dia.isoformat(), "error": str(error)})
                continue
            except Exception as error:  # noqa: BLE001 - un día no debe detener el mes
                logger.exception(
                    "error inesperado al consultar emitidos de un día",
                    extra={
                        "ruc": ruc.ruc,
                        "periodo": periodo.mes_clave,
                        "tipo": tipo.value,
                        "estado": estado.value,
                        "dia": dia.isoformat(),
                    },
                )
                fallos.append({"dia": dia.isoformat(), "error": str(error)})
                continue

            if resultado.sin_datos:
                dias_consultados.append(dia.isoformat())
                dias_sin_datos.append(dia.isoformat())
                continue

            dias_consultados.append(dia.isoformat())
            dias_con_datos += 1
            if resultado.contenido:
                contenidos.append(resultado.contenido)
            if resultado.resumen_ride is not None:
                rides_descargados += resultado.resumen_ride.rides_descargados
                rides_omitidos += resultado.resumen_ride.rides_omitidos_existentes
                rutas_ride.extend(resultado.resumen_ride.rutas_pdf)
                fallos.extend(resultado.resumen_ride.fallos)

        if fallos:
            resumen.fallos.extend(
                {
                    **fallo,
                    "ruc": ruc.ruc,
                    "periodo": periodo.mes_clave,
                    "tipo": tipo.value,
                    "estado": estado.value,
                    "flujo": "emitidos",
                }
                for fallo in fallos
            )

        if not contenidos:
            if dias_sin_datos or not fallos:
                resumen.sin_datos.append(f"{ruc.ruc}/{periodo.mes_clave}/emitidas/{tipo.value}/{estado.value}")
            return

        contenido = fusionar_reportes(contenidos)
        if not contenido.strip():
            resumen.sin_datos.append(f"{ruc.ruc}/{periodo.mes_clave}/emitidas/{tipo.value}/{estado.value}")
            return

        claves = extraer_claves(contenido)
        clave_txt = nombre_txt_emitidas(ruc.ruc, periodo.mes_clave, tipo, estado, ambiente=self._ambiente())
        self._almacenamiento.guardar_txt(clave_txt, contenido)
        self._almacenamiento.guardar_json(
            nombre_claves_emitidas(ruc.ruc, periodo.mes_clave, tipo, estado, ambiente=self._ambiente()),
            {
                "ambiente": self._ambiente(),
                "ruc": ruc.ruc,
                "periodo": periodo.mes_clave,
                "flujo": "emitidos",
                "tipo": tipo.value,
                "tipoEtiqueta": tipo.etiqueta,
                "estado": estado.value,
                "estadoEtiqueta": estado.etiqueta,
                "archivo": clave_txt.rsplit("/", 1)[-1],
                "total": len(claves),
                "clavesAcceso": list(claves),
            },
        )

        resumen.emitidas.append(
            ResultadoEmitidas(
                ruc=ruc.ruc,
                periodo=periodo,
                tipo=tipo,
                estado=estado,
                clave_txt=clave_txt,
                claves_acceso=claves,
                bytes_txt=len(contenido),
                dias_consultados=len(dias_consultados),
                dias_consultados_lista=tuple(dias_consultados),
                dias_con_datos=dias_con_datos,
                dias_sin_datos=tuple(dias_sin_datos),
                rides_descargados=rides_descargados,
                rides_omitidos_existentes=rides_omitidos,
                rutas_ride=tuple(rutas_ride),
            )
        )

        logger.info(
            "TXT de emitidos guardado",
            extra={
                "ruc": ruc.ruc,
                "periodo": periodo.mes_clave,
                "tipo": tipo.value,
                "estado": estado.value,
                "dias": len(dias),
                "dias_con_datos": dias_con_datos,
                "claves": len(claves),
                "rides": rides_descargados,
                "bytes": len(contenido),
            },
        )

    def _emitidas_completas(
        self,
        ruc: str,
        periodo: str,
        tipo: TipoComprobante,
        estado: EstadoEmitido,
        dias: tuple[date, ...],
    ) -> bool:
        """Indica si el TXT mensual ya cubre todos los días solicitados.

        El TXT de emitidos se arma por día, así que no basta con que el archivo
        exista: una ejecución a mitad de mes dejaría un reporte parcial que las
        ejecuciones siguientes omitirían. Se compara la lista de días
        consultados que quedó en el manifiesto con los días pedidos ahora.
        """
        clave_txt = nombre_txt_emitidas(ruc, periodo, tipo, estado, ambiente=self._ambiente())
        if not self._almacenamiento.existe(clave_txt):
            return False

        clave_manifiesto = nombre_manifiesto(ruc, periodo, ambiente=self._ambiente())
        manifiesto = self._almacenamiento.leer_json(clave_manifiesto)
        emitidas = (manifiesto or {}).get("emitidas")
        if not isinstance(emitidas, dict):
            return False

        solicitados = {dia.isoformat() for dia in dias}
        for descarga in emitidas.get("descargas", []):
            if not isinstance(descarga, dict):
                continue
            if str(descarga.get("tipo")) != tipo.value or str(descarga.get("estado")) != estado.value:
                continue
            consultados = {str(dia) for dia in descarga.get("diasConsultadosLista", [])}
            return solicitados <= consultados
        return False

    def _asegurar_runtime(self) -> None:
        """Prepara el entorno una sola vez por invocación, si hay trabajo."""
        if self._runtime_listo:
            return
        if self._preparar_runtime is not None:
            self._preparar_runtime()
        self._runtime_listo = True

    def _procesar_tipo(
        self,
        pagina: Any,
        ruc: ConfigRuc,
        periodo: Periodo,
        tipo: TipoComprobante,
        opciones: Opciones,
        resumen: Resumen,
        txt_ya_existia: bool = False,
    ) -> None:
        clave_txt = nombre_txt(ruc.ruc, periodo.clave, tipo, ambiente=self._ambiente())
        directorio = self._directorio_descargas()

        try:
            navegar_a_recibidos(pagina, self._selectores)
            configurar_filtros(
                pagina,
                self._selectores,
                periodo,
                tipo,
                ruc=ruc.credenciales.usuario_portal,
            )

            # Con el TXT ya guardado no se vuelve a pedir el reporte: basta con
            # enviar la consulta para que la tabla quede en pantalla.
            descarga: DescargaPortal = consultar_y_descargar(
                pagina,
                self._selectores,
                directorio,
                max_intentos=opciones.max_intentos_captcha,
                descargar_txt=not txt_ya_existia,
            )
        except SinDatosError:
            logger.info(
                "el período no tiene comprobantes del tipo consultado",
                extra={"ruc": ruc.ruc, "periodo": periodo.clave, "tipo": tipo.value},
            )
            resumen.sin_datos.append(f"{ruc.ruc}/{periodo.clave}/{tipo.value}")
            return
        except ConsultaSRIError as error:
            logger.exception(
                "fallo al descargar el TXT",
                extra={"ruc": ruc.ruc, "periodo": periodo.clave, "tipo": tipo.value},
            )
            resumen.fallos.append(
                {
                    "ruc": ruc.ruc,
                    "periodo": periodo.clave,
                    "tipo": tipo.value,
                    "error": str(error),
                }
            )
            return
        except Exception as error:  # noqa: BLE001
            logger.exception(
                "error inesperado al descargar el TXT",
                extra={"ruc": ruc.ruc, "tipo": tipo.value},
            )
            resumen.fallos.append({"ruc": ruc.ruc, "periodo": periodo.clave, "tipo": tipo.value, "error": str(error)})
            return

        resumen_xml: ResumenXml | None = None
        if opciones.descargar_xmls:
            # Los XML se bajan con la tabla en pantalla, antes de pulsar
            # "Descargar reporte": tras la descarga el portal puede recargar.
            resumen_xml = descargar_xmls_de_tabla(
                pagina,
                self._selectores,
                self._almacenamiento,
                ruc.ruc,
                periodo,
                tipo,
                self._ambiente(),
                directorio_descargas=directorio,
            )
            resumen.fallos.extend(
                {**fallo, "ruc": ruc.ruc, "periodo": periodo.clave, "tipo": tipo.value} for fallo in resumen_xml.fallos
            )
            logger.info(
                "XML de la tabla procesados",
                extra={
                    "ruc": ruc.ruc,
                    "periodo": periodo.clave,
                    "tipo": tipo.value,
                    "paginas": resumen_xml.paginas_recorridas,
                    "filas": resumen_xml.filas_vistas,
                    "descargados": resumen_xml.xmls_descargados,
                    "omitidos": resumen_xml.xmls_omitidos_existentes,
                    "fallos": len(resumen_xml.fallos),
                },
            )

        if txt_ya_existia:
            # El TXT ya estaba guardado: se registran solo los XML nuevos, sin
            # reescribir el TXT ni el JSON de claves.
            if resumen_xml is not None and resumen_xml.xmls_descargados:
                resumen.resultados.append(
                    ResultadoDescarga(
                        ruc=ruc.ruc,
                        periodo=periodo,
                        tipo=tipo,
                        clave_txt=clave_txt,
                        claves_acceso=(),
                        bytes_txt=0,
                        tarea_captcha=descarga.origen_captcha,
                        xmls_descargados=resumen_xml.xmls_descargados,
                        rutas_xml=resumen_xml.rutas_xml,
                    )
                )
            return

        claves = extraer_claves(descarga.contenido)

        self._almacenamiento.guardar_txt(clave_txt, descarga.contenido)
        self._almacenamiento.guardar_json(
            nombre_claves(ruc.ruc, periodo.clave, tipo, ambiente=self._ambiente()),
            {
                "ambiente": self._ambiente(),
                "ruc": ruc.ruc,
                "periodo": periodo.clave,
                "tipo": tipo.value,
                "tipoEtiqueta": tipo.etiqueta,
                "archivo": clave_txt.rsplit("/", 1)[-1],
                "total": len(claves),
                "clavesAcceso": list(claves),
            },
        )

        resultado = ResultadoDescarga(
            ruc=ruc.ruc,
            periodo=periodo,
            tipo=tipo,
            clave_txt=clave_txt,
            claves_acceso=claves,
            bytes_txt=len(descarga.contenido),
            tarea_captcha=descarga.origen_captcha,
            xmls_descargados=resumen_xml.xmls_descargados if resumen_xml else 0,
            rutas_xml=resumen_xml.rutas_xml if resumen_xml else (),
        )
        resumen.resultados.append(resultado)

        logger.info(
            "TXT descargado",
            extra={
                "ruc": ruc.ruc,
                "periodo": periodo.clave,
                "tipo": tipo.value,
                "claves": len(claves),
                "bytes": len(descarga.contenido),
            },
        )

    def _guardar_manifiesto(self, ruc: str, periodo: Periodo, resumen: Resumen, opciones: Opciones) -> None:
        """Guarda el manifiesto del período con el detalle de las descargas.

        Se combina con el manifiesto anterior: una ejecución idempotente no
        vuelve a descargar lo que ya está en S3 y, sin la fusión, el manifiesto
        se reescribía vacío y se perdía el detalle de lo descargado antes.

        A partir de esta versión el manifiesto registra la identidad de la
        ejecución (origen, event_id, run_id) y un histórico de ejecuciones, para
        que la app pueda distinguir una ejecución propia de una reutilización de
        archivos viejos o de una ejecución manual.
        """
        clave = nombre_manifiesto(ruc, periodo.clave, ambiente=self._ambiente())
        anterior = self._almacenamiento.leer_json(clave)
        nuevas = [
            resultado.a_dict()
            for resultado in resumen.resultados
            if resultado.ruc == ruc and resultado.periodo.clave == periodo.clave
        ]
        descargas = _fusionar_descargas(anterior, nuevas)

        nuevas_emitidas = [
            resultado.a_dict()
            for resultado in resumen.emitidas
            if resultado.ruc == ruc and resultado.periodo.mes_clave == periodo.mes_clave
        ]
        emitidas_anteriores = anterior.get("emitidas") if isinstance(anterior, dict) else None
        emitidas = _fusionar_emitidas(
            emitidas_anteriores if isinstance(emitidas_anteriores, dict) else None,
            nuevas_emitidas,
        )

        origen = "autotributo" if (opciones.event_id or opciones.run_id) else "manual"
        inicio = getattr(self, "_inicio", None)
        ejecucion = {
            "origen": origen,
            "iniciado_en": inicio.isoformat() if inicio is not None else None,
            "finalizado_en": _ahora(),
            "estado": (
                "ok"
                if not resumen.fallos
                else (
                    "partial"
                    if (resumen.resultados or resumen.emitidas or resumen.omitidos or resumen.sin_datos)
                    else "failed"
                )
            ),
            "generadoEn": _ahora(),
        }
        if opciones.event_id:
            ejecucion["event_id"] = opciones.event_id
        if opciones.run_id:
            ejecucion["run_id"] = opciones.run_id

        historico = list((anterior or {}).get("ejecuciones", []))
        historico.append(ejecucion)

        manifiesto = {
            "ambiente": self._ambiente(),
            "ruc": ruc,
            "periodo": periodo.clave,
            "generadoEn": _ahora(),
            # Estructura de recibidos: se conserva intacta para autotributo.
            "descargas": descargas,
            "totalClaves": sum(descarga["totalClaves"] for descarga in descargas),
            # Estructura propia del flujo de emitidos.
            "emitidas": emitidas,
            "ejecucion": ejecucion,
            "ejecuciones": historico,
        }
        self._almacenamiento.guardar_json(clave, manifiesto)

    def _ambiente(self) -> str:
        """Ambiente de los datos (dev, test o produccion)."""
        return self._configuracion.storage.ambiente

    def _url_entrada(self) -> str:
        """URL por la que se inicia la navegación al portal.

        Se prefiere la que declara ``config/selectors.yaml`` porque el SSO del
        SRI depende de ella; si no está, se usa la de la configuración.
        """
        return self._selectores.valor("login", "url") or self._configuracion.portal.login_url

    def _ruta_estado(self, ruc: str) -> Path:
        """Ruta del archivo que preserva la cookies de la sesión."""
        base = self._configuracion.portal.download_dir or "/tmp/sri-sesion"
        return Path(base) / f"sesion-{ruc}.json"

    def _directorio_descargas(self) -> Path:
        """Directorio temporal donde Playwright materializa las descargas."""
        base = self._configuracion.portal.download_dir or "/tmp/sri-downloads"
        return Path(base)
