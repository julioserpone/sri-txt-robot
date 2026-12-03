"""Pruebas del flujo de comprobantes electrónicos emitidos."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pytest

from sri_txt_robot import pipeline
from sri_txt_robot.config import PortalConfig, RobotConfig, RobotEntry
from sri_txt_robot.models import EstadoEmitido, Flujo, Periodo, ResultadoEmitidas, TipoComprobante
from sri_txt_robot.pipeline import Opciones, Robot
from sri_txt_robot.portal.emitted import ResultadoConsultaEmitida, ResumenRide

RUC = "1758871873001"
CLAVE_1 = "2606202401175887187300120010010000000185269653413"
CLAVE_2 = "2606202401175887187300120010010000000195766619615"
ENCABEZADO = (
    "COMPROBANTE\tSERIE_COMPROBANTE\tCLAVE_ACCESO\tFECHA_AUTORIZACION\t"
    "FECHA_EMISION\tVALOR_SIN_IMPUESTOS\tIVA\tIMPORTE_TOTAL\n"
)
FILA_1 = f"Factura\t001-001-000000018\t{CLAVE_1}\t26/06/2024 13:43:58\t26/06/2024 00:00:00\t2202.27\t0\t2202.27\n"
FILA_2 = f"Factura\t001-001-000000019\t{CLAVE_2}\t26/06/2024 13:49:13\t26/06/2024 00:00:00\t3183.33\t0\t3183.33\n"


class _Almacenamiento:
    """Almacenamiento en memoria con la interfaz que usa el pipeline."""

    def __init__(self) -> None:
        self.objetos: dict[str, Any] = {}

    def existe(self, clave: str) -> bool:
        return clave in self.objetos

    def guardar_txt(self, clave: str, contenido: bytes) -> str:
        self.objetos[clave] = contenido
        return clave

    def guardar_json(self, clave: str, datos: dict[str, Any]) -> str:
        self.objetos[clave] = datos
        return clave

    def guardar_pdf(self, clave: str, contenido: bytes) -> str:
        self.objetos[clave] = contenido
        return clave

    def leer_json(self, clave: str) -> dict[str, Any] | None:
        valor = self.objetos.get(clave)
        return valor if isinstance(valor, dict) else None


class _PaginaFalsa:
    def __init__(self) -> None:
        self.dia: date | None = None


class _SelectoresFalsos:
    def valor(self, *_args: Any) -> str:
        return ""


class _NavegadorFalso:
    construidos = 0

    def __init__(self, *_args: Any, **_opciones: Any) -> None:
        _NavegadorFalso.construidos += 1
        self.pagina = _PaginaFalsa()
        self.olvidado = False

    def __enter__(self) -> _NavegadorFalso:
        return self

    def __exit__(self, *_args: Any) -> bool:
        return False

    def olvidar_estado(self) -> None:
        self.olvidado = True


def _configuracion(tmp_path: Path) -> RobotConfig:
    return RobotConfig(
        portal=PortalConfig(download_dir=str(tmp_path / "descargas")),
        robots=(RobotEntry(ruc=RUC, password="clave"),),
    )


def _instalar_dobles(monkeypatch: pytest.MonkeyPatch, dias_con_datos: set[date]) -> _Almacenamiento:
    almacenamiento = _Almacenamiento()
    _NavegadorFalso.construidos = 0

    monkeypatch.setattr(pipeline, "Navegador", _NavegadorFalso)
    monkeypatch.setattr(pipeline, "iniciar_sesion", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline, "cerrar_sesion", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(pipeline, "navegar_a_emitidos", lambda *_args, **_kwargs: None)

    def configurar(pagina: _PaginaFalsa, *_args: Any, **_kwargs: Any) -> None:
        # ``configurar_filtros_emitidos`` recibe la fecha como tercer argumento.
        pagina.dia = _args[1]

    monkeypatch.setattr(pipeline, "configurar_filtros_emitidos", configurar)

    def consultar(
        pagina: _PaginaFalsa,
        _selectores: Any,
        _directorio: Path,
        **kwargs: Any,
    ) -> ResultadoConsultaEmitida:
        if pagina.dia not in dias_con_datos:
            return ResultadoConsultaEmitida(filas=0, sin_datos=True)

        contenido = (ENCABEZADO + FILA_1).encode("utf-8")
        if pagina.dia == date(2024, 6, 27):
            # El mismo comprobante en otro día no debe duplicarse en el TXT.
            contenido = (ENCABEZADO + FILA_1).encode("utf-8")
        elif pagina.dia == date(2024, 6, 28):
            contenido = (ENCABEZADO + FILA_2).encode("utf-8")

        clave_pdf = f"ride-{pagina.dia.isoformat()}.pdf"
        kwargs["almacenamiento"].guardar_pdf(clave_pdf, b"%PDF-1.4")
        return ResultadoConsultaEmitida(
            contenido=contenido,
            nombre_archivo="reporte.txt",
            filas=1,
            resumen_ride=ResumenRide(
                paginas_recorridas=1,
                filas_vistas=1,
                rides_descargados=1,
                rutas_pdf=(clave_pdf,),
            ),
        )

    monkeypatch.setattr(pipeline, "consultar_y_descargar_emitidos", consultar)
    return almacenamiento


def _ejecutar(almacenamiento: _Almacenamiento, periodo: Periodo | None = None) -> Any:
    return Robot(
        _configuracion(Path("/tmp")),
        _SelectoresFalsos(),  # type: ignore[arg-type] - los dobles no leen selectores reales
        almacenamiento,  # type: ignore[arg-type]
    ).ejecutar(
        Opciones(
            periodos=(periodo or Periodo(2024, 6),),
            flujo=Flujo.EMITIDOS,
            tipos_emitidos=(TipoComprobante.FACTURA,),
            estados_emitidos=(EstadoEmitido.AUTORIZADO,),
        )
    )


def test_el_mes_se_recorre_dia_a_dia_y_se_combina_en_un_txt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    almacenamiento = _instalar_dobles(
        monkeypatch,
        {date(2024, 6, 26), date(2024, 6, 27), date(2024, 6, 28)},
    )

    resumen = _ejecutar(almacenamiento)

    assert len(resumen.emitidas) == 1
    resultado = resumen.emitidas[0]
    assert resultado.dias_consultados == 30
    assert len(resultado.dias_consultados_lista) == 30
    assert resultado.dias_consultados_lista[0] == "2024-06-01"
    assert resultado.dias_consultados_lista[-1] == "2024-06-30"
    assert resultado.dias_con_datos == 3
    assert len(resultado.dias_sin_datos) == 27
    assert resultado.rides_descargados == 3
    assert resultado.claves_acceso == (CLAVE_1, CLAVE_2)

    clave_txt = "dev/1758871873001/2024-06/facturas-emitidas-2024-06-autorizados.txt"
    assert almacenamiento.objetos[clave_txt].decode("utf-8") == (ENCABEZADO + FILA_1 + FILA_2)

    clave_json = "dev/1758871873001/2024-06/facturas-emitidas-2024-06-autorizados-claves.json"
    assert almacenamiento.objetos[clave_json]["total"] == 2
    assert almacenamiento.objetos[clave_json]["flujo"] == "emitidos"


def test_el_manifiesto_conserva_recibidos_y_agrega_emitidas(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    almacenamiento = _instalar_dobles(monkeypatch, {date(2024, 6, 26)})
    almacenamiento.objetos["dev/1758871873001/2024-06/manifest.json"] = {
        "descargas": [
            {
                "tipo": "07",
                "totalClaves": 2,
                "claveTxt": "dev/1758871873001/2024-06/retenciones-recibidas-2024-06.txt",
            }
        ],
        "totalClaves": 2,
    }

    _ejecutar(almacenamiento)

    manifiesto = almacenamiento.objetos["dev/1758871873001/2024-06/manifest.json"]
    assert manifiesto["descargas"][0]["tipo"] == "07"
    assert manifiesto["totalClaves"] == 2
    assert manifiesto["emitidas"]["descargas"][0]["tipo"] == "01"
    assert manifiesto["emitidas"]["descargas"][0]["estado"] == "AUT"
    assert manifiesto["emitidas"]["totalClaves"] == 1
    assert manifiesto["emitidas"]["totalRides"] == 1


def test_el_manifiesto_cuenta_los_rides_existentes_como_presentes() -> None:
    anteriores = {
        "descargas": [
            {
                "tipo": "01",
                "estado": "AUT",
                "totalClaves": 2,
                "ridesDescargados": 2,
            }
        ]
    }
    nuevas = [
        {
            "tipo": "01",
            "estado": "AUT",
            "totalClaves": 2,
            "ridesDescargados": 0,
            "ridesOmitidosExistentes": 2,
            "totalRides": 2,
        }
    ]

    fusionado = pipeline._fusionar_emitidas(anteriores, nuevas)

    assert fusionado["totalRides"] == 2
    assert fusionado["descargas"][0]["ridesOmitidosExistentes"] == 2


def test_el_manifiesto_antiguo_sin_total_rides_usa_los_descargados() -> None:
    anteriores = {
        "descargas": [
            {
                "tipo": "04",
                "estado": "NAT",
                "totalClaves": 1,
                "ridesDescargados": 3,
            }
        ]
    }

    fusionado = pipeline._fusionar_emitidas(anteriores, [])

    assert fusionado["totalRides"] == 3


def test_un_txt_ya_guardado_evita_abrir_el_navegador(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    almacenamiento = _instalar_dobles(monkeypatch, set())
    almacenamiento.objetos["dev/1758871873001/2024-06/facturas-emitidas-2024-06-autorizados.txt"] = ENCABEZADO.encode(
        "utf-8"
    )
    dias = [dia.isoformat() for dia in pipeline.dias_del_periodo(Periodo(2024, 6), date.today())]
    almacenamiento.objetos["dev/1758871873001/2024-06/manifest.json"] = {
        "emitidas": {
            "descargas": [
                {
                    "tipo": "01",
                    "estado": "AUT",
                    "diasConsultadosLista": dias,
                }
            ]
        }
    }

    resumen = _ejecutar(almacenamiento)

    assert _NavegadorFalso.construidos == 0
    assert resumen.emitidas == []
    assert resumen.omitidos == ["1758871873001/2024-06/emitidas/01/AUT"]


def test_un_txt_parcial_se_vuelve_a_descargar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    almacenamiento = _instalar_dobles(monkeypatch, set())
    almacenamiento.objetos["dev/1758871873001/2024-06/facturas-emitidas-2024-06-autorizados.txt"] = ENCABEZADO.encode(
        "utf-8"
    )
    # Una ejecución a mitad de mes dejó solo los primeros días: falta cobertura.
    almacenamiento.objetos["dev/1758871873001/2024-06/manifest.json"] = {
        "emitidas": {
            "descargas": [
                {
                    "tipo": "01",
                    "estado": "AUT",
                    "diasConsultadosLista": ["2024-06-01", "2024-06-02"],
                }
            ]
        }
    }

    _ejecutar(almacenamiento)

    assert _NavegadorFalso.construidos == 1


def test_un_mes_sin_datos_se_registra_sin_escribir_txt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    almacenamiento = _instalar_dobles(monkeypatch, set())

    resumen = _ejecutar(almacenamiento)

    assert resumen.emitidas == []
    assert resumen.sin_datos == ["1758871873001/2024-06/emitidas/01/AUT"]
    assert not any(clave.endswith(".txt") for clave in almacenamiento.objetos)
    assert "dev/1758871873001/2024-06/manifest.json" in almacenamiento.objetos


def test_el_total_de_rides_incluye_los_que_ya_existian() -> None:
    resultado = ResultadoEmitidas(
        ruc=RUC,
        periodo=Periodo(2024, 6),
        tipo=TipoComprobante.FACTURA,
        estado=EstadoEmitido.AUTORIZADO,
        clave_txt="x",
        claves_acceso=(),
        bytes_txt=0,
        rides_descargados=2,
        rides_omitidos_existentes=3,
    )

    resumen = pipeline.Resumen(emitidas=[resultado])

    assert resumen.total_rides == 5


def test_un_periodo_futuro_no_abre_el_navegador(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    almacenamiento = _instalar_dobles(monkeypatch, set())

    resumen = _ejecutar(almacenamiento, Periodo(2099, 1))

    assert _NavegadorFalso.construidos == 0
    assert resumen.sin_datos == ["1758871873001/2099-01/emitidas"]
