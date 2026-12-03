"""Interfaz de línea de comandos del robot."""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import date
from pathlib import Path
from typing import Annotated

import typer
from playwright.sync_api import Page
from pydantic import SecretStr

from .captcha.anticaptcha import AntiCaptchaClient
from .captcha.inject import detectar_accion, detectar_sitekey, es_enterprise, es_invisible
from .config import ConfigError, RobotConfig, RobotEntry, cargar_config, validar_ambiente
from .credentials import CredencialesError, generar_par_claves, sellar_credenciales
from .logging import configurar_logging, obtener_logger
from .manifest import extraer_claves
from .models import EstadoEmitido, Flujo, Periodo, TipoComprobante
from .period import disponibilidad, sugerir_periodo
from .pipeline import Opciones, Robot
from .portal.login import iniciar_sesion
from .portal.received import ConsultaSRIError, configurar_filtros, navegar_a_recibidos, texto_mensajes
from .portal.selectors import Selectores, primer_visible
from .portal.session import Navegador
from .storage import crear_almacenamiento

logger = obtener_logger(__name__)

app = typer.Typer(
    name="sri-txt-robot",
    help="Descarga del portal del SRI los comprobantes electrónicos recibidos y emitidos.",
    no_args_is_help=True,
    add_completion=False,
)

CONFIG_POR_DEFECTO = "config/robots.yaml"
SELECTORES_POR_DEFECTO = "config/selectors.yaml"


@app.command("descargar")
def descargar(
    config: Annotated[
        Path,
        typer.Option(
            "--config",
            "-c",
            help="Archivo YAML de configuración. Opcional si pasa --ruc y --password.",
        ),
    ] = Path(CONFIG_POR_DEFECTO),
    selectores: Annotated[
        Path | None,
        typer.Option("--selectors", "-s", help="Archivo YAML de selectores."),
    ] = None,
    periodos: Annotated[
        list[str] | None,
        typer.Option(
            "--periodo",
            "-p",
            help=(
                "Período a descargar en formato YYYY-MM o YYYY-MM-DD. Repetible: "
                "-p 2026-07 -p 2026-08 -p 2026-09. Si se omite, se usa el mes cerrado anterior."
            ),
        ),
    ] = None,
    ruc: Annotated[
        str | None,
        typer.Option("--ruc", "-r", help="RUC (13 dígitos) o cédula (10) del contribuyente."),
    ] = None,
    password: Annotated[
        str | None,
        typer.Option(
            "--password",
            "-w",
            help="Clave del portal. Si se omite junto a --ruc, se pregunta de forma oculta.",
        ),
    ] = None,
    api_key: Annotated[
        str | None,
        typer.Option(
            "--api-key",
            help="Clave de anti-captcha (heredada). La descarga solo usa el token del navegador.",
        ),
    ] = None,
    perfil: Annotated[
        str | None,
        typer.Option("--perfil", help="Carpeta del perfil de Chrome dedicado (ver 'calentar')."),
    ] = None,
    salida: Annotated[
        str | None,
        typer.Option("--salida", help="Carpeta donde guardar los TXT (por defecto ./datos)."),
    ] = None,
    ambiente: Annotated[
        str | None,
        typer.Option("--ambiente", help="Entorno de los datos: dev, test o produccion."),
    ] = None,
    visible: Annotated[
        bool,
        typer.Option("--visible", help="Muestra la ventana de Chrome (necesario para el captcha)."),
    ] = False,
    tipos: Annotated[
        list[str] | None,
        typer.Option("--tipo", "-t", help="Tipo de comprobante a descargar. Repetible."),
    ] = None,
    forzar: Annotated[
        bool,
        typer.Option("--forzar", help="Vuelve a descargar aunque el TXT ya exista."),
    ] = False,
    descargar_xmls: Annotated[
        bool,
        typer.Option(
            "--descargar-xml/--no-descargar-xml",
            help="Descarga también el XML de cada fila de la tabla de resultados (maneja paginador).",
        ),
    ] = True,
    log_nivel: Annotated[str, typer.Option("--log-nivel", help="Nivel de log.")] = "INFO",
) -> None:
    """Descarga los TXT de comprobantes recibidos."""
    configurar_logging(log_nivel)

    configuracion = _construir_configuracion(
        config,
        ruc=ruc,
        password=_pedir_password(ruc, password),
        api_key=api_key,
        perfil=perfil,
        salida=salida,
        ambiente=ambiente,
        visible=visible,
    )
    catalogo = _cargar_selectores(_ruta_selectores(selectores))

    periodos_objetivo = _resolver_periodos(periodos)
    tipos_objetivo = tuple(TipoComprobante.desde_codigo(codigo) for codigo in (tipos or []))
    invalidos = [tipo.value for tipo in tipos_objetivo if not tipo.es_recibido]
    if invalidos:
        typer.secho(
            f"Los tipos {', '.join(invalidos)} no existen en comprobantes recibidos. "
            "Use 'descargar-emitidas' para guías de remisión.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=2)

    for periodo_objetivo in periodos_objetivo:
        estado = disponibilidad(periodo_objetivo.anio, periodo_objetivo.mes, date.today())
        if not estado.disponible:
            typer.secho(
                f"AVISO: el año {periodo_objetivo.anio} no está en el desplegable del portal "
                f"(ofrece {estado.anios_disponibles[-1]}–{estado.anios_disponibles[0]}).",
                fg=typer.colors.YELLOW,
                err=True,
            )

    almacenamiento = crear_almacenamiento(configuracion)
    robot = Robot(configuracion, catalogo, almacenamiento)

    resumen = robot.ejecutar(
        Opciones(
            periodos=periodos_objetivo,
            tipos=tipos_objetivo,
            ruc=ruc or "",
            forzar=forzar,
            descargar_xmls=descargar_xmls,
        )
    )

    typer.echo(json.dumps(resumen.a_dict(), ensure_ascii=False, indent=2))

    if resumen.fallos:
        raise typer.Exit(code=1)


@app.command("descargar-emitidas")
def descargar_emitidas(
    config: Annotated[
        Path,
        typer.Option(
            "--config",
            "-c",
            help="Archivo YAML de configuración. Opcional si pasa --ruc y --password.",
        ),
    ] = Path(CONFIG_POR_DEFECTO),
    selectores: Annotated[
        Path | None,
        typer.Option("--selectors", "-s", help="Archivo YAML de selectores."),
    ] = None,
    periodos: Annotated[
        list[str] | None,
        typer.Option(
            "--periodo",
            "-p",
            help=(
                "Período a descargar en formato YYYY-MM o YYYY-MM-DD. Repetible. "
                "El mes se recorre día a día, nunca más allá de hoy."
            ),
        ),
    ] = None,
    ruc: Annotated[
        str | None,
        typer.Option("--ruc", "-r", help="RUC (13 dígitos) o cédula (10) del contribuyente."),
    ] = None,
    password: Annotated[
        str | None,
        typer.Option(
            "--password",
            "-w",
            help="Clave del portal. Si se omite junto a --ruc, se pregunta de forma oculta.",
        ),
    ] = None,
    api_key: Annotated[
        str | None,
        typer.Option(
            "--api-key",
            help="Clave de anti-captcha (heredada). La pantalla de emitidos no la usa.",
        ),
    ] = None,
    perfil: Annotated[
        str | None,
        typer.Option("--perfil", help="Carpeta del perfil de Chrome dedicado."),
    ] = None,
    salida: Annotated[
        str | None,
        typer.Option("--salida", help="Carpeta donde guardar los TXT (por defecto ./datos)."),
    ] = None,
    ambiente: Annotated[
        str | None,
        typer.Option("--ambiente", help="Entorno de los datos: dev, test o produccion."),
    ] = None,
    visible: Annotated[
        bool,
        typer.Option("--visible", help="Muestra la ventana de Chrome."),
    ] = False,
    tipos: Annotated[
        list[str] | None,
        typer.Option(
            "--tipo",
            "-t",
            help="Tipo de comprobante emitido a descargar (01, 03, 04, 05, 06 o 07). Repetible.",
        ),
    ] = None,
    estados: Annotated[
        list[str] | None,
        typer.Option(
            "--estado",
            "-e",
            help="Estado de autorización: AUT, NAT o PPR. Repetible. Por defecto, los tres.",
        ),
    ] = None,
    forzar: Annotated[
        bool,
        typer.Option("--forzar", help="Vuelve a descargar aunque el TXT ya exista."),
    ] = False,
    log_nivel: Annotated[str, typer.Option("--log-nivel", help="Nivel de log.")] = "INFO",
) -> None:
    """Descarga los comprobantes electrónicos **emitidos** del mes.

    El portal de emitidos solo consulta un día a la vez, así que el robot
    recorre el mes completo (hasta hoy) y combina los reportes diarios en un
    TXT mensual por tipo y estado. También guarda el RIDE (PDF) de cada fila.
    """
    configurar_logging(log_nivel)

    configuracion = _construir_configuracion(
        config,
        ruc=ruc,
        password=_pedir_password(ruc, password),
        api_key=api_key,
        perfil=perfil,
        salida=salida,
        ambiente=ambiente,
        visible=visible,
    )
    catalogo = _cargar_selectores(_ruta_selectores(selectores))

    periodos_objetivo = _resolver_periodos(periodos)
    tipos_objetivo = tuple(TipoComprobante.desde_codigo(codigo) for codigo in (tipos or []))
    estados_objetivo = tuple(EstadoEmitido.desde_texto(valor) for valor in (estados or []))

    almacenamiento = crear_almacenamiento(configuracion)
    robot = Robot(configuracion, catalogo, almacenamiento)

    resumen = robot.ejecutar(
        Opciones(
            periodos=periodos_objetivo,
            ruc=ruc or "",
            forzar=forzar,
            flujo=Flujo.EMITIDOS,
            tipos_emitidos=tipos_objetivo,
            estados_emitidos=estados_objetivo,
        )
    )

    typer.echo(json.dumps(resumen.a_dict(), ensure_ascii=False, indent=2))

    if resumen.fallos:
        raise typer.Exit(code=1)


@app.command("saldo")
def saldo(
    config: Annotated[
        Path,
        typer.Option("--config", "-c", help="Archivo YAML de configuración."),
    ] = Path(CONFIG_POR_DEFECTO),
) -> None:
    """Muestra el saldo disponible en anti-captcha."""
    configurar_logging()
    configuracion = _cargar(config)
    cliente = AntiCaptchaClient(configuracion.captcha.resolver_api_key(), api_url=configuracion.captcha.api_url)
    typer.echo(f"Saldo anti-captcha: USD {cliente.saldo():.4f}")


@app.command("calentar")
def calentar(
    config: Annotated[
        Path,
        typer.Option("--config", "-c", help="Archivo YAML de configuración."),
    ] = Path(CONFIG_POR_DEFECTO),
    selectores: Annotated[
        Path | None,
        typer.Option("--selectors", "-s", help="Archivo YAML de selectores."),
    ] = None,
    ruc: Annotated[
        str | None,
        typer.Option("--ruc", "-r", help="RUC (13 dígitos) o cédula (10) del contribuyente."),
    ] = None,
    password: Annotated[
        str | None,
        typer.Option("--password", "-w", help="Clave del portal. Si se omite, se pregunta de forma oculta."),
    ] = None,
    api_key: Annotated[
        str | None,
        typer.Option("--api-key", help="Clave de anti-captcha. Opcional."),
    ] = None,
    perfil: Annotated[
        str | None,
        typer.Option("--perfil", help="Carpeta del perfil de Chrome dedicado."),
    ] = None,
    espera: Annotated[
        int,
        typer.Option("--espera", help="Segundos que se espera la consulta manual."),
    ] = 300,
) -> None:
    """Abre el perfil dedicado para resolver el captcha manualmente una vez.

    El robot resuelve el reCAPTCHA solo con el navegador y limpia el estado
    local del portal al abrir el perfil, así que normalmente no hace falta este
    comando. Sirve para validar el perfil cuando el portal rechaza el captcha
    de forma persistente o para comprobar que el login y los selectores
    funcionan. Ejecútelo, haga una consulta a mano y el comando termina solo.
    """
    configurar_logging()
    configuracion = _construir_configuracion(
        config,
        ruc=ruc,
        password=_pedir_password(ruc, password),
        api_key=api_key,
        perfil=perfil,
        salida=None,
        ambiente=None,
        visible=True,
    )
    catalogo = _cargar_selectores(_ruta_selectores(selectores))

    if not configuracion.portal.perfil_dir.strip():
        typer.secho(
            "Indique el perfil con --perfil (por ejemplo ~/.sri-txt-robot/perfil) "
            "o defina 'portal.perfil_dir' en la configuración.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=2)

    rucs = configuracion.rucs_activos()
    if ruc:
        rucs = [item for item in rucs if item.ruc == ruc]
    if not rucs:
        typer.secho("No hay RUC configurados para calibrar.", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)

    objetivo = rucs[0]
    portal = configuracion.portal.model_copy(update={"headless": False})

    with Navegador(portal) as navegador:
        pagina = navegador.pagina
        if pagina is None:
            raise typer.Exit(code=1)

        iniciar_sesion(
            pagina,
            objetivo.credenciales,
            catalogo,
            catalogo.valor("login", "url") or portal.login_url,
        )
        navegar_a_recibidos(pagina, catalogo)
        _preparar_consulta_manual(pagina, catalogo)

        typer.secho(
            "\nSe abrió Chrome con el perfil dedicado.\n"
            "1) Deje el mes que ya aparece elegido y 'Todos' en el campo día.\n"
            "2) Pulse 'Consultar' a mano y espere los resultados.\n"
            "3) Vuelva a esta terminal: el comando termina solo.\n",
            fg=typer.colors.CYAN,
        )

        limite = time.monotonic() + max(espera, 30)
        while time.monotonic() < limite:
            mensaje = texto_mensajes(pagina, catalogo)
            filas = 0
            tabla = primer_visible(pagina, catalogo.grupo("consulta", "tabla_resultados"), timeout_ms=500)
            if tabla is not None:
                try:
                    filas = tabla.locator("tbody tr").count()
                except Exception:  # noqa: BLE001
                    filas = 0

            # Solo cuenta una consulta **aceptada** por el portal: una tabla con
            # filas o el aviso de que el período no tiene datos. Un rechazo
            # (captcha o fecha) no calienta nada y hay que verlo en la terminal.
            if filas or "no existen" in mensaje:
                typer.secho(
                    f"Perfil calentado: la consulta manual devolvió {filas} fila(s). "
                    "Las próximas ejecuciones serán automáticas.",
                    fg=typer.colors.GREEN,
                )
                return

            if mensaje and _es_rechazo(mensaje):
                typer.secho(
                    f"\nEl portal rechazó la consulta manual: {mensaje[:300]}\n",
                    fg=typer.colors.RED,
                    err=True,
                )
                if "captcha" in mensaje:
                    typer.secho(
                        "El perfil no quedó calentado. Vuelva a pulsar 'Consultar' en la "
                        "ventana de Chrome, o cierre el comando y ejecute 'calentar' de nuevo.",
                        fg=typer.colors.YELLOW,
                        err=True,
                    )
                raise typer.Exit(code=1)

            time.sleep(2)

    typer.secho(
        "No se detectó ninguna consulta manual aceptada dentro del plazo. "
        "Vuelva a ejecutar 'calentar' y pulse 'Consultar' en la ventana de Chrome.",
        fg=typer.colors.YELLOW,
        err=True,
    )
    raise typer.Exit(code=1)


def _preparar_consulta_manual(pagina: object, catalogo: Selectores) -> None:
    """Deja el formulario listo para una consulta manual.

    Se preselecciona el mes cerrado anterior con el día en *Todos* para que la
    persona solo tenga que pulsar **Consultar** y el resultado sirva como
    prueba completa del flujo.
    """
    if not isinstance(pagina, Page):
        return

    anio, mes = sugerir_periodo(date.today())
    try:
        configurar_filtros(pagina, catalogo, Periodo(anio=anio, mes=mes), TipoComprobante.FACTURA)
    except ConsultaSRIError as error:
        logger.debug("no se pudo preseleccionar el período de la consulta manual: %s", error)


def _es_rechazo(mensaje: str) -> bool:
    """Indica si el aviso del portal es un rechazo de la consulta."""
    return "captcha" in mensaje or "fecha actual" in mensaje or "parámetro" in mensaje


@app.command("periodo")
def periodo(
    hoy: Annotated[
        str | None,
        typer.Option("--hoy", help="Fecha de referencia en formato YYYY-MM-DD."),
    ] = None,
) -> None:
    """Muestra el período sugerido y los años que ofrece el portal."""
    fecha = date.fromisoformat(hoy) if hoy else date.today()
    anio, mes = sugerir_periodo(fecha)
    estado = disponibilidad(anio, mes, fecha)

    typer.echo(f"Fecha de referencia:  {fecha.isoformat()}")
    typer.echo(f"Período sugerido:     {anio:04d}-{mes:02d}")
    typer.echo(f"Años en el portal:    {estado.anios_disponibles[-1]}–{estado.anios_disponibles[0]}")
    typer.echo("Ventana de descarga:  no aplica; el portal permite cualquier período de esos años.")


@app.command("calibrar")
def calibrar(
    config: Annotated[
        Path,
        typer.Option("--config", "-c", help="Archivo YAML de configuración."),
    ] = Path(CONFIG_POR_DEFECTO),
    selectores: Annotated[
        Path | None,
        typer.Option("--selectors", "-s", help="Archivo YAML de selectores."),
    ] = None,
    ruc: Annotated[
        str | None,
        typer.Option("--ruc", "-r", help="RUC a usar para la calibración."),
    ] = None,
    salida: Annotated[
        Path,
        typer.Option("--salida", help="Directorio donde escribir el diagnóstico."),
    ] = Path("diagnostico"),
) -> None:
    """Inicia sesión y vuelca el DOM de la pantalla de consulta.

    Sirve para adaptar ``config/selectors.yaml`` cuando el portal cambia: el
    comando no necesita CAPTCHA ni descarga nada, solo abre la pantalla y
    describe los desplegables, botones y enlaces que encuentra.
    """
    configurar_logging()
    configuracion = _cargar(config)
    catalogo = _cargar_selectores(_ruta_selectores(selectores))

    rucs = configuracion.rucs_activos()
    if ruc:
        rucs = [item for item in rucs if item.ruc == ruc]
    if not rucs:
        typer.secho("No hay RUC configurados para calibrar.", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)

    objetivo = rucs[0]
    salida.mkdir(parents=True, exist_ok=True)

    with Navegador(configuracion.portal, Path("/tmp") / f"sesion-{objetivo.ruc}.json") as navegador:
        pagina = navegador.pagina
        if pagina is None:
            raise typer.Exit(code=1)

        iniciar_sesion(
            pagina,
            objetivo.credenciales,
            catalogo,
            catalogo.valor("login", "url") or configuracion.portal.login_url,
        )

        try:
            navegar_a_recibidos(pagina, catalogo)
        except ConsultaSRIError as error:
            typer.secho(str(error), fg=typer.colors.RED, err=True)
            (salida / "pantalla-consulta.html").write_text(pagina.content(), encoding="utf-8")
            raise typer.Exit(code=1) from error

        (salida / "pantalla-consulta.html").write_text(pagina.content(), encoding="utf-8")

        diagnostico = pagina.evaluate(
            """() => {
                const selects = Array.from(document.querySelectorAll('select')).map(s => ({
                    id: s.id || null,
                    name: s.name || null,
                    valor: s.value || null,
                    opciones: Array.from(s.options).map(o => ({ valor: o.value, texto: o.text.trim() }))
                }));
                const botones = Array.from(document.querySelectorAll('button, input[type=submit], a'))
                    .map(b => ({
                        etiqueta: (b.innerText || b.value || '').trim(),
                        id: b.id || null,
                        name: b.name || null
                    }))
                    .filter(b => b.etiqueta);
                const recaptcha = {
                    sitekey: (document.querySelector('[data-sitekey]') || {}).dataset?.sitekey || null,
                    enterprise: !!(window.grecaptcha && window.grecaptcha.enterprise),
                    campos: document.querySelectorAll('[name="g-recaptcha-response"]').length
                };
                return { selects, botones, recaptcha, url: location.href };
            }"""
        )

        diagnostico["recaptcha"] = {
            "sitekey": detectar_sitekey(pagina),
            "accion": detectar_accion(pagina),
            "enterprise": es_enterprise(pagina),
            "invisible": es_invisible(pagina),
            "campos": (diagnostico.get("recaptcha") or {}).get("campos", 0),
        }

    (salida / "diagnostico.json").write_text(json.dumps(diagnostico, ensure_ascii=False, indent=2), encoding="utf-8")

    typer.echo(f"Diagnóstico escrito en {salida.resolve()}")
    typer.echo(json.dumps(diagnostico.get("recaptcha", {}), ensure_ascii=False, indent=2))
    typer.echo(f"Desplegables detectados: {len(diagnostico.get('selects', []))}")
    typer.echo(f"Botones y enlaces detectados: {len(diagnostico.get('botones', []))}")


@app.command("claves")
def claves(
    txt: Annotated[Path, typer.Argument(help="Archivo TXT descargado.")],
) -> None:
    """Extrae las claves de acceso de un TXT descargado."""
    contenido = txt.read_bytes()
    encontradas = extraer_claves(contenido)
    typer.echo(f"{len(encontradas)} claves de acceso:")
    for clave in encontradas:
        typer.echo(clave)


@app.command("generar-claves")
def generar_claves(
    publica: Annotated[
        Path | None,
        typer.Option("--publica", help="Archivo donde escribir la clave pública."),
    ] = None,
    privada: Annotated[
        Path | None,
        typer.Option("--privada", help="Archivo donde escribir la clave privada."),
    ] = None,
) -> None:
    """Genera el par de claves para credenciales selladas.

    La clave pública se configura en la aplicación que invoca al robot
    (``SRI_ROBOT_PUBLIC_KEY``). La privada se configura en la Lambda
    (``SRI_CREDENTIALS_PRIVATE_KEY``) y no debe versionarse.
    """
    publica_b64, privada_b64 = generar_par_claves()

    if publica is not None:
        publica.parent.mkdir(parents=True, exist_ok=True)
        publica.write_text(f"{publica_b64}\n", encoding="utf-8")

    if privada is not None:
        privada.parent.mkdir(parents=True, exist_ok=True)
        privada.write_text(f"{privada_b64}\n", encoding="utf-8")
        privada.chmod(0o600)

    if publica is None:
        typer.echo(f"SRI_ROBOT_PUBLIC_KEY={publica_b64}")
    if privada is None:
        typer.echo(f"SRI_CREDENTIALS_PRIVATE_KEY={privada_b64}")

    typer.secho(
        "Guarde la clave privada fuera del repositorio. La clave pública puede "
        "compartirse con la aplicación que invoca al robot.",
        fg=typer.colors.YELLOW,
        err=True,
    )


@app.command("sellar-credenciales")
def sellar_credenciales_cmd(
    ruc: Annotated[
        str,
        typer.Option("--ruc", "-r", help="RUC (13 dígitos) o cédula (10) del contribuyente."),
    ],
    public_key: Annotated[
        str,
        typer.Option(
            "--public-key",
            help="Clave pública en base64 o ruta al archivo que la contiene.",
        ),
    ],
    password: Annotated[
        str | None,
        typer.Option(
            "--password",
            "-w",
            help="Clave del portal. Si se omite, se pregunta de forma oculta.",
        ),
    ] = None,
    clave_adicional: Annotated[
        str,
        typer.Option("--clave-adicional", help="C.I. adicional opcional del portal."),
    ] = "",
) -> None:
    """Genera el valor de ``sealed_credentials`` para probar una invocación."""
    clave = _pedir_password(ruc, password)
    if not clave:
        raise typer.BadParameter("Falta --password.")

    valor = public_key.strip()
    ruta = Path(valor)
    if ruta.is_file():
        valor = ruta.read_text(encoding="utf-8").strip()

    try:
        sellada = sellar_credenciales(
            ruc=ruc,
            password=clave,
            public_key_b64=valor,
            clave_adicional=clave_adicional,
        )
    except CredencialesError as error:
        typer.secho(f"Error al sellar: {error}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from error

    typer.echo(sellada)


# -- Interno ------------------------------------------------------------


def _cargar(ruta: Path) -> RobotConfig:
    try:
        return cargar_config(ruta)
    except (ConfigError, FileNotFoundError) as error:
        typer.secho(f"Error de configuración: {error}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from error


def _ruta_selectores(ruta: Path | None) -> Path:
    """Devuelve el archivo de selectores, respetando SRI_ROBOT_SELECTORS."""
    if ruta is not None:
        return ruta
    return Path(os.environ.get("SRI_ROBOT_SELECTORS", SELECTORES_POR_DEFECTO))


def _pedir_password(ruc: str | None, password: str | None) -> str | None:
    """Devuelve la clave del portal; si hace falta, la pregunta sin mostrarla."""
    if password or not ruc:
        return password
    if not sys.stdin.isatty():
        raise typer.BadParameter("Falta --password y no hay terminal para preguntarla.")
    respuesta: str = typer.prompt(f"Clave del SRI para {ruc}", hide_input=True)
    return respuesta


def _construir_configuracion(
    ruta: Path,
    *,
    ruc: str | None,
    password: str | None,
    api_key: str | None,
    perfil: str | None,
    salida: str | None,
    ambiente: str | None = None,
    visible: bool = False,
) -> RobotConfig:
    """Combina el YAML (si existe) con lo que venga en la línea de comandos.

    Con ``--ruc`` y ``--password`` no hace falta ningún archivo: el robot se
    configura por completo desde el comando.
    """
    try:
        return _configuracion_para(
            ruta,
            ruc=ruc,
            password=password,
            api_key=api_key,
            perfil=perfil,
            salida=salida,
            ambiente=ambiente,
            visible=visible,
        )
    except (ConfigError, ValueError) as error:
        typer.secho(f"Error de configuración: {error}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from error


def _configuracion_para(
    ruta: Path,
    *,
    ruc: str | None,
    password: str | None,
    api_key: str | None,
    perfil: str | None,
    salida: str | None,
    ambiente: str | None = None,
    visible: bool = False,
) -> RobotConfig:
    base = _cargar(ruta) if ruta.is_file() else RobotConfig()

    portal = base.portal
    if perfil:
        portal = portal.model_copy(update={"perfil_dir": perfil})
    if visible:
        portal = portal.model_copy(update={"headless": False})

    captcha = base.captcha
    if api_key:
        captcha = captcha.model_copy(update={"api_key": SecretStr(api_key)})

    storage = base.storage
    if ambiente:
        storage = storage.model_copy(update={"ambiente": validar_ambiente(ambiente)})
    if salida:
        storage = storage.model_copy(update={"local_dir": salida})
    elif not storage.bucket and not storage.local_dir:
        storage = storage.model_copy(update={"local_dir": "./datos"})

    robots = base.robots
    if password:
        if not ruc:
            raise ConfigError("Indique --ruc junto con --password.")
        robots = (RobotEntry(ruc=ruc, password=SecretStr(password), activo=True),)
    elif ruc and not any(entrada.ruc == ruc for entrada in robots):
        raise ConfigError(f"El RUC {ruc} no está en {ruta}: agregue --password para usarlo sin editar el YAML.")

    if not robots:
        raise ConfigError("No hay contribuyentes: indique --ruc y --password (o use --config).")

    return base.model_copy(update={"portal": portal, "captcha": captcha, "storage": storage, "robots": robots})


def _cargar_selectores(ruta: Path) -> Selectores:
    try:
        return Selectores.cargar(ruta)
    except (FileNotFoundError, ValueError) as error:
        typer.secho(f"Error de selectores: {error}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from error


def _resolver_periodos(valores: list[str] | None) -> tuple[Periodo, ...]:
    """Convierte los períodos de la línea de comandos en objetos de dominio.

    Admite valores repetidos (``-p 2026-07 -p 2026-08``) y listas separadas
    por comas (``-p 2026-07,2026-08``), sin duplicados y en el orden indicado.
    Sin valores se usa el mes cerrado anterior.
    """
    if not valores:
        anio, mes = sugerir_periodo(date.today())
        return (Periodo(anio=anio, mes=mes),)

    periodos: list[Periodo] = []
    vistos: set[str] = set()
    for valor in valores:
        for parte in valor.split(","):
            texto = parte.strip()
            if not texto:
                continue
            periodo = Periodo.desde_texto(texto)
            if periodo.clave in vistos:
                continue
            vistos.add(periodo.clave)
            periodos.append(periodo)

    if not periodos:
        anio, mes = sugerir_periodo(date.today())
        return (Periodo(anio=anio, mes=mes),)

    return tuple(periodos)


def main() -> None:
    """Punto de entrada del ejecutable."""
    try:
        app()
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
