"""Flujo de "Comprobantes electrónicos emitidos".

Pantalla: *Facturación Electrónica → Consultas → Comprobantes electrónicos
emitidos*. No tiene URL limpia: se llega desde el menú de consultas con un
postback JSF (``accederAplicacion.jspa?redireccion=60&idGrupo=58``) y se pulsa
el enlace *Comprobantes electrónicos emitidos*.

A diferencia de la pantalla de recibidos, esta:

- **no** tiene reCAPTCHA;
- filtra por **un solo día** de emisión, no por mes;
- filtra por estado de autorización (``AUT``, ``NAT``, ``PPR``);
- entrega un TXT por consulta y un RIDE en PDF por cada fila de la tabla.

El pipeline recorre el mes día a día y combina los TXT parciales en un único
reporte mensual por tipo y estado. Los RIDE se guardan en S3 con la clave de
acceso como nombre.
"""

from __future__ import annotations

import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from playwright.sync_api import Download, Locator, Page
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from ..logging import obtener_logger
from ..manifest import nombre_ride
from ..models import EstadoEmitido, TipoComprobante
from ..storage import Almacenamiento
from .selectors import Selectores, primer_visible

logger = obtener_logger(__name__)

#: Tamaño máximo admitido para el TXT descargado.
_MAX_BYTES_TXT = 20 * 1024 * 1024

#: Tamaño máximo admitido para un RIDE.
_MAX_BYTES_PDF = 50 * 1024 * 1024

#: Formato de una clave de acceso ecuatoriana: 49 dígitos.
_PATRON_CLAVE_ACCESO = re.compile(r"^\d{49}$")

_BUSCAR_CLAVE_EN_TEXTO = re.compile(r"(?<!\d)(\d{49})(?!\d)")

#: Textos con los que el portal informa cada desenlace de la consulta.
_TEXTO_SIN_DATOS = ("no existen datos", "no hay datos", "no se encontraron")
_TEXTO_CAPTCHA = "captcha"
_TEXTO_FECHA_FUTURA = "debe ser menor a la fecha actual"

#: Tiempo máximo para que el portal pinte el resultado de la consulta.
_ESPERA_RESULTADO_MS = 20_000

#: Tiempo máximo para ver la respuesta AJAX de la consulta.
_ESPERA_RESPUESTA_MS = 20_000


class ConsultaEmitidosError(RuntimeError):
    """La consulta de comprobantes emitidos falló."""


@dataclass(slots=True)
class ResumenRide:
    """Resultado de descargar los RIDE de una tabla de emitidos."""

    paginas_recorridas: int = 0
    filas_vistas: int = 0
    rides_descargados: int = 0
    rides_omitidos_existentes: int = 0
    rutas_pdf: tuple[str, ...] = ()
    claves: tuple[str, ...] = ()
    fallos: list[dict[str, str]] = field(default_factory=list)


@dataclass(slots=True)
class ResultadoConsultaEmitida:
    """TXT y RIDE obtenidos para un día, tipo y estado."""

    contenido: bytes = b""
    nombre_archivo: str = ""
    filas: int = 0
    url_consulta: str = ""
    sin_datos: bool = False
    resumen_ride: ResumenRide | None = None


def navegar_a_emitidos(page: Page, selectores: Selectores) -> None:
    """Abre la pantalla de comprobantes emitidos desde el menú de consultas.

    La pantalla no tiene URL limpia: el menú de consultas entrega el token de
    un solo uso y el enlace de emitidos hace un postback JSF. Por eso siempre
    se navega a la URL del menú y se pulsa el enlace.
    """
    url = selectores.valor("emitidas", "url_directa")
    if url:
        logger.info("navegando al menú de consultas de comprobantes", extra={"url": url})
        page.goto(url, wait_until="domcontentloaded")

    enlace = primer_visible(page, selectores.grupo("menu", "comprobantes_emitidos"), timeout_ms=20_000)
    if enlace is None:
        raise ConsultaEmitidosError(
            "No se encontró el enlace 'Comprobantes electrónicos emitidos'. "
            "Revise los selectores 'menu.comprobantes_emitidos'."
        )

    logger.info("abriendo Comprobantes electrónicos emitidos desde el menú")
    enlace.click(timeout=20_000)
    _esperar_formulario(page, selectores)


def configurar_filtros(
    page: Page,
    selectores: Selectores,
    dia: date,
    tipo: TipoComprobante,
    estado: EstadoEmitido,
) -> None:
    """Fija la fecha de emisión, el estado y el tipo de comprobante.

    La pantalla solo admite una fecha. Se escribe en el campo visible del
    calendario; después se cierra el datepicker con ``Escape`` para que no
    tape el botón *Consultar*.
    """
    campo_fecha = primer_visible(page, selectores.grupo("emitidas", "fecha"), timeout_ms=15_000)
    if campo_fecha is None:
        raise ConsultaEmitidosError("No se encontró el campo 'Fecha emisión' de comprobantes emitidos.")

    valor = dia.strftime("%d/%m/%Y")
    campo_fecha.fill(valor)
    page.keyboard.press("Escape")
    try:
        if (campo_fecha.input_value() or "").strip() != valor:
            logger.warning("el portal no conservó la fecha escrita", extra={"fecha": valor})
    except PlaywrightTimeoutError:
        logger.debug("no se pudo verificar la fecha del formulario")

    _seleccionar(page, selectores, "estado", estado.value, estado.etiqueta)
    _seleccionar(page, selectores, "tipo_comprobante", tipo.valor_portal_emitidos, tipo.etiqueta)


def consultar_y_descargar_emitidos(
    page: Page,
    selectores: Selectores,
    directorio: Path,
    *,
    almacenamiento: Almacenamiento | None = None,
    ruc: str = "",
    periodo: str = "",
    tipo: TipoComprobante | None = None,
    estado: EstadoEmitido | None = None,
    ambiente: str = "",
    descargar_txt: bool = True,
    descargar_rides: bool = True,
    forzar: bool = False,
) -> ResultadoConsultaEmitida:
    """Pulsa *Consultar* y descarga el TXT y los RIDE del día consultado.

    Los RIDE se descargan **antes** del TXT, igual que los XML en recibidos:
    el enlace "Descargar reporte" puede recargar la tabla y dejar los enlaces
    de las filas obsoletos.
    """
    _pulsar_consultar(page, selectores)
    resultado = _esperar_resultado(page, selectores)

    if resultado == "sin_datos":
        return ResultadoConsultaEmitida(
            filas=0,
            url_consulta=page.url,
            sin_datos=True,
        )

    if resultado != "ok":
        raise ConsultaEmitidosError(_mensaje_error(resultado))

    filas = _contar_filas(page, selectores.grupo("emitidas", "fila_tabla"))
    resumen_ride: ResumenRide | None = None

    if descargar_rides and filas:
        if almacenamiento is None or tipo is None or estado is None or not ruc or not periodo:
            raise ConsultaEmitidosError(
                "Para descargar los RIDE hacen falta almacenamiento, RUC, período, tipo y estado."
            )
        resumen_ride = descargar_rides_de_tabla(
            page,
            selectores,
            almacenamiento,
            ruc,
            periodo,
            tipo,
            estado,
            ambiente,
            forzar=forzar,
            directorio_descargas=directorio,
        )

    contenido, nombre = b"", ""
    if descargar_txt:
        contenido, nombre = _descargar_txt(page, selectores, directorio)

    return ResultadoConsultaEmitida(
        contenido=contenido,
        nombre_archivo=nombre,
        filas=filas,
        url_consulta=page.url,
        resumen_ride=resumen_ride,
    )


def descargar_rides_de_tabla(
    page: Page,
    selectores: Selectores,
    almacenamiento: Almacenamiento,
    ruc: str,
    periodo: str,
    tipo: TipoComprobante,
    estado: EstadoEmitido,
    ambiente: str,
    *,
    forzar: bool = False,
    paginas_max: int = 500,
    directorio_descargas: Path | None = None,
) -> ResumenRide:
    """Descarga el RIDE de cada fila de la tabla, recorriendo el paginador.

    Cada PDF se guarda con la clave de acceso como nombre. Si ya existe se
    omite, salvo ``forzar``. Un fallo por fila no aborta el resto: queda en
    ``fallos`` y el TXT se entrega igual.
    """
    resumen = ResumenRide()
    filas_selectores = selectores.grupo("emitidas", "fila_tabla")
    enlace_selectores = selectores.grupo("emitidas", "enlace_pdf_fila")
    clave_selectores = selectores.grupo("emitidas", "celda_clave_acceso")

    if not filas_selectores:
        logger.debug("sin selectores de fila de emitidos; no se descargan RIDE")
        return resumen

    directorio = directorio_descargas or Path("/tmp/sri-downloads")

    for numero_pagina in range(1, paginas_max + 1):
        if not _localizar_filas(page, filas_selectores):
            break

        resumen.paginas_recorridas = numero_pagina

        for indice_fila in range(_contar_filas(page, filas_selectores)):
            resumen.filas_vistas += 1

            fila = _fila_por_indice(page, filas_selectores, indice_fila)
            clave_acceso = _leer_clave_de_fila(fila, clave_selectores)
            if not clave_acceso:
                resumen.fallos.append(
                    {
                        "fila": str(resumen.filas_vistas),
                        "pagina": str(numero_pagina),
                        "error": "no se leyó la clave de acceso",
                    }
                )
                continue

            if clave_acceso not in resumen.claves:
                resumen.claves = (*resumen.claves, clave_acceso)

            clave_logica = nombre_ride(ruc, periodo, tipo, estado, clave_acceso, ambiente=ambiente)
            if not forzar and almacenamiento.existe(clave_logica):
                resumen.rides_omitidos_existentes += 1
                resumen.rutas_pdf = (*resumen.rutas_pdf, clave_logica)
                continue

            enlace = _localizar_enlace_pdf(fila, enlace_selectores)
            if enlace is None:
                resumen.fallos.append(
                    {
                        "clave": clave_acceso,
                        "pagina": str(numero_pagina),
                        "error": "no se encontró el enlace del RIDE",
                    }
                )
                continue

            directorio.mkdir(parents=True, exist_ok=True)
            ruta = directorio / f"{clave_acceso}.pdf"
            try:
                # El portal sugiere siempre el mismo nombre ("Factura.pdf"), así
                # que el archivo se guarda en disco con la clave de acceso.
                with page.expect_download(timeout=90_000) as info:
                    enlace.click(timeout=20_000)
                descarga: Download = info.value
                descarga.save_as(str(ruta))
                contenido = ruta.read_bytes()
                if not contenido.startswith(b"%PDF"):
                    raise ConsultaEmitidosError("el RIDE descargado no es un PDF")
                if len(contenido) > _MAX_BYTES_PDF:
                    raise ConsultaEmitidosError("el RIDE supera el tamaño máximo admitido")
                almacenamiento.guardar_pdf(clave_logica, contenido)
                resumen.rides_descargados += 1
                resumen.rutas_pdf = (*resumen.rutas_pdf, clave_logica)
            except Exception as error:  # noqa: BLE001 - un fallo por fila no detiene el resto
                logger.warning(
                    "fallo al descargar RIDE de fila",
                    extra={"clave": clave_acceso, "pagina": numero_pagina, "error": str(error)},
                )
                resumen.fallos.append({"clave": clave_acceso, "pagina": str(numero_pagina), "error": str(error)})
            finally:
                # El PDF ya está en S3 (o el intento falló): no se acumulan
                # copias en el /tmp de Lambda al recorrer un mes completo.
                ruta.unlink(missing_ok=True)

        if not _ir_a_siguiente_pagina(page, selectores):
            break

    return resumen


# -- Interno ------------------------------------------------------------


def _pulsar_consultar(page: Page, selectores: Selectores) -> None:
    """Pulsa *Consultar* y espera la respuesta AJAX del portal.

    En emitidos no hay reCAPTCHA: el botón actualiza el panel y la tabla en una
    sola petición. Se espera la respuesta para no leer la tabla anterior.
    """
    boton = primer_visible(page, selectores.grupo("emitidas", "consultar"), timeout_ms=20_000)
    if boton is None:
        raise ConsultaEmitidosError("No se encontró el botón 'Consultar'. Revise 'emitidas.consultar'.")

    try:
        with page.expect_response(_es_respuesta_de_consulta, timeout=_ESPERA_RESPUESTA_MS):
            boton.click(timeout=20_000)
    except PlaywrightTimeoutError:
        logger.warning("no se observó la respuesta AJAX de la consulta de emitidos")
        return

    # El postback puede tardar unos milisegundos en repintar la tabla. Sin esta
    # pausa se lee el estado de la consulta anterior, sobre todo al recorrer
    # muchos días seguidos en la misma pantalla.
    page.wait_for_timeout(300)


def _es_respuesta_de_consulta(respuesta: object) -> bool:
    """Indica si la respuesta es el postback del botón *Consultar*.

    El formulario dispara más de un POST a ``recuperarComprobantes.jsf``: los
    desplegables de estado y tipo también hacen postback al cambiar. Si se
    acepta cualquiera, se puede leer la tabla antes de que llegue la respuesta
    de la consulta y dar el día por vacío. Por eso se exige que el origen del
    postback sea ``frmPrincipal:btnConsultar``.
    """
    request = getattr(respuesta, "request", None)
    if request is None:
        return False
    if request.method != "POST" or "recuperarComprobantes.jsf" not in request.url:
        return False
    try:
        datos = request.post_data or ""
    except Exception:  # noqa: BLE001
        return False
    return "frmPrincipal%3AbtnConsultar" in datos or "frmPrincipal:btnConsultar" in datos


def _es_respuesta_de_tabla(respuesta: object) -> bool:
    """Indica si la respuesta es un postback de la tabla (paginador)."""
    request = getattr(respuesta, "request", None)
    if request is None:
        return False
    return request.method == "POST" and "recuperarComprobantes.jsf" in request.url


def _esperar_resultado(page: Page, selectores: Selectores) -> str:
    """Clasifica el desenlace de la consulta leyendo la pantalla.

    Devuelve ``"ok"``, ``"sin_datos"``, ``"captcha"``, ``"error_fecha"``,
    ``"error_formulario"`` o ``"error"``. Exige que un aviso se repita antes de
    darlo por definitivo para no confundir el mensaje de la consulta anterior.
    """
    inicio = time.monotonic()
    candidato = ""
    repeticiones = 0

    while True:
        if _tabla_con_filas(page, selectores):
            return "ok"

        transcurrido_ms = (time.monotonic() - inicio) * 1000
        mensaje = _texto_mensajes(page, selectores)
        estado = _clasificar_mensaje(mensaje)

        if estado:
            repeticiones = repeticiones + 1 if estado == candidato else 1
            candidato = estado
            if repeticiones >= 2:
                return estado
        else:
            candidato = ""
            repeticiones = 0

        if transcurrido_ms >= _ESPERA_RESULTADO_MS:
            break

        page.wait_for_timeout(100)

    return candidato or "error"


def _clasificar_mensaje(texto: str) -> str:
    if any(fragmento in texto for fragmento in _TEXTO_SIN_DATOS):
        return "sin_datos"
    if _TEXTO_FECHA_FUTURA in texto:
        return "error_fecha"
    if _TEXTO_CAPTCHA in texto:
        return "captcha"
    if texto:
        logger.warning("aviso no reconocido del portal de emitidos", extra={"texto": texto[:300]})
        return "error_formulario" if "ruc" in texto or "parámetro" in texto else "error"
    return ""


def _mensaje_error(estado: str) -> str:
    if estado == "error_fecha":
        return (
            "El portal rechazó la fecha consultada. El pipeline no consulta días posteriores "
            "a hoy; revise el período solicitado."
        )
    if estado == "captcha":
        return "El portal pidió un captcha inesperado en la pantalla de emitidos."
    if estado == "error_formulario":
        return "El portal rechazó la consulta por los datos del formulario (fecha, estado o tipo)."
    return "El portal no devolvió resultados ni un aviso reconocible en la pantalla de emitidos."


def _tabla_con_filas(page: Page, selectores: Selectores) -> bool:
    for selector in selectores.grupo("emitidas", "tabla_resultados"):
        try:
            tabla = page.locator(selector).first
            if tabla.count() > 0 and tabla.is_visible() and tabla.locator("tbody tr").count() > 0:
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def _texto_mensajes(page: Page, selectores: Selectores) -> str:
    fragmentos: list[str] = []
    for selector in selectores.grupo("emitidas", "mensajes"):
        try:
            elemento = page.locator(selector).first
            if elemento.count() > 0:
                fragmentos.append(elemento.inner_text())
        except Exception:  # noqa: BLE001
            continue
    return " ".join(fragmentos).strip().lower()


def _esperar_formulario(page: Page, selectores: Selectores) -> None:
    campo = primer_visible(page, selectores.grupo("emitidas", "fecha"), timeout_ms=45_000)
    if campo is None:
        raise ConsultaEmitidosError(
            "No se cargó la pantalla de comprobantes emitidos (no aparece el campo 'Fecha emisión'). "
            "Puede que la sesión haya caducado."
        )
    try:
        page.wait_for_load_state("networkidle", timeout=8_000)
    except PlaywrightTimeoutError:
        logger.debug("networkidle no alcanzado", extra={"url": page.url})


def _seleccionar(
    page: Page,
    selectores: Selectores,
    clave: str,
    valor: str,
    etiqueta: str,
) -> None:
    campo = primer_visible(page, selectores.grupo("emitidas", clave), timeout_ms=15_000)
    if campo is None:
        raise ConsultaEmitidosError(f"No se encontró el campo '{clave}' del formulario de emitidos.")

    try:
        campo.select_option(value=valor, timeout=5_000)
        return
    except PlaywrightTimeoutError:
        logger.debug("no se pudo seleccionar por valor; se prueba por etiqueta", extra={"campo": clave})

    try:
        campo.select_option(label=etiqueta, timeout=5_000)
    except PlaywrightTimeoutError as error:
        raise ConsultaEmitidosError(
            f"No se pudo seleccionar '{etiqueta}' en el campo '{clave}' de emitidos."
        ) from error


def _descargar_txt(page: Page, selectores: Selectores, directorio: Path) -> tuple[bytes, str]:
    """Pulsa 'Descargar reporte' y devuelve el contenido del TXT."""
    enlace = primer_visible(page, selectores.grupo("emitidas", "descargar"), timeout_ms=20_000)
    if enlace is None:
        raise ConsultaEmitidosError(
            "No se encontró el enlace 'Descargar reporte'. Revise los selectores 'emitidas.descargar'."
        )

    directorio.mkdir(parents=True, exist_ok=True)
    nombre_temporal = f"{uuid.uuid4().hex}-reporte.txt"

    try:
        with page.expect_download(timeout=90_000) as info:
            enlace.click(timeout=20_000)
        descarga: Download = info.value
        ruta = directorio / nombre_temporal
        descarga.save_as(str(ruta))
        contenido = ruta.read_bytes()
    except PlaywrightTimeoutError as error:
        raise ConsultaEmitidosError("No se inició la descarga del reporte TXT de emitidos.") from error
    finally:
        (directorio / nombre_temporal).unlink(missing_ok=True)

    if len(contenido) > _MAX_BYTES_TXT:
        raise ConsultaEmitidosError("El TXT de emitidos supera el tamaño máximo admitido.")
    if not contenido.strip():
        raise ConsultaEmitidosError("El TXT de emitidos está vacío.")

    return contenido, nombre_temporal


def _contar_filas(page: Page, selectores: list[str]) -> int:
    for selector in selectores:
        try:
            total = page.locator(selector).count()
            if total:
                return total
        except Exception:  # noqa: BLE001
            continue
    return 0


def _fila_por_indice(page: Page, selectores: list[str], indice: int) -> Locator:
    for selector in selectores:
        try:
            fila = page.locator(selector).nth(indice)
            if fila.count():
                return fila
        except Exception:  # noqa: BLE001
            continue
    raise ConsultaEmitidosError("No se pudo localizar la fila de la tabla de emitidos.")


def _localizar_filas(page: Page, selectores: list[str]) -> list[Locator]:
    for selector in selectores:
        try:
            localizadas = page.locator(selector).all()
            if localizadas:
                return localizadas
        except Exception:  # noqa: BLE001
            continue
    return []


def _leer_clave_de_fila(fila: Locator, selectores: list[str]) -> str:
    for selector in selectores:
        try:
            celdas = fila.locator(selector).all()
        except Exception:  # noqa: BLE001
            continue
        for celda in celdas:
            try:
                texto = re.sub(r"\s+", "", celda.inner_text() or "")
            except Exception:  # noqa: BLE001
                continue
            if _PATRON_CLAVE_ACCESO.match(texto):
                return texto
            coincidencia = _BUSCAR_CLAVE_EN_TEXTO.search(texto)
            if coincidencia is not None:
                return coincidencia.group(1)
    return ""


def _localizar_enlace_pdf(fila: Locator, selectores: list[str]) -> Locator | None:
    for selector in selectores:
        try:
            candidato = fila.locator(selector).first
            if candidato.count() > 0 and candidato.is_visible():
                return candidato
        except Exception:  # noqa: BLE001
            continue
    return None


def _ir_a_siguiente_pagina(page: Page, selectores: Selectores) -> bool:
    for selector in selectores.grupo("emitidas", "paginador_desactivado"):
        try:
            if page.locator(selector).count() > 0 and page.locator(selector).first.is_visible():
                return False
        except Exception:  # noqa: BLE001
            continue

    for selector in selectores.grupo("emitidas", "paginador_siguiente"):
        try:
            boton = page.locator(selector).first
            if boton.count() > 0 and boton.is_visible() and boton.is_enabled():
                with page.expect_response(_es_respuesta_de_tabla, timeout=15_000):
                    boton.click(timeout=15_000)
                try:
                    page.wait_for_load_state("networkidle", timeout=5_000)
                except PlaywrightTimeoutError:
                    logger.debug("networkidle no alcanzado tras paginar emitidos", extra={"url": page.url})
                return True
        except Exception:  # noqa: BLE001
            continue
    return False
