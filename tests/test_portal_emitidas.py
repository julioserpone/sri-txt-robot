"""Pruebas de los ayudantes del portal de comprobantes emitidos."""

from __future__ import annotations

from typing import Any

import pytest

from sri_txt_robot.portal import emitted


class _Request:
    def __init__(self, *, method: str = "POST", url: str = "", post_data: str | None = "") -> None:
        self.method = method
        self.url = url
        self.post_data = post_data


class _Response:
    def __init__(self, request: _Request) -> None:
        self.request = request


URL_CONSULTA = (
    "https://srienlinea.sri.gob.ec/comprobantes-electronicos-internet/pages/consultas/recuperarComprobantes.jsf"
)


def _respuesta(method: str = "POST", post_data: str | None = "", url: str = URL_CONSULTA) -> Any:
    return _Response(_Request(method=method, url=url, post_data=post_data))


def test_reconoce_el_postback_del_boton_consultar() -> None:
    respuesta = _respuesta(post_data="javax.faces.source=frmPrincipal%3AbtnConsultar&frmPrincipal%3AbtnConsultar=x")

    assert emitted._es_respuesta_de_consulta(respuesta) is True


def test_reconoce_el_postback_del_boton_sin_codificar() -> None:
    respuesta = _respuesta(post_data="javax.faces.source=frmPrincipal:btnConsultar")

    assert emitted._es_respuesta_de_consulta(respuesta) is True


def test_ignora_el_postback_de_los_desplegables() -> None:
    # Cambiar estado o tipo también hace POST a recuperarComprobantes.jsf.
    # Si se acepta, se lee la tabla antes de que llegue la consulta real.
    respuesta = _respuesta(post_data="javax.faces.source=frmPrincipal%3AcmbEstadoAutorizacion")

    assert emitted._es_respuesta_de_consulta(respuesta) is False


def test_ignora_una_peticion_get() -> None:
    respuesta = _respuesta(method="GET", post_data="javax.faces.source=frmPrincipal%3AbtnConsultar")

    assert emitted._es_respuesta_de_consulta(respuesta) is False


def test_ignora_otra_url() -> None:
    respuesta = _respuesta(
        post_data="javax.faces.source=frmPrincipal%3AbtnConsultar",
        url="https://srienlinea.sri.gob.ec/otra.jsf",
    )

    assert emitted._es_respuesta_de_consulta(respuesta) is False


def test_ignora_una_respuesta_sin_cuerpo_de_peticion() -> None:
    assert emitted._es_respuesta_de_consulta(_respuesta(post_data=None)) is False


@pytest.mark.parametrize(
    ("texto", "esperado"),
    [
        ("no existen datos para los parámetros ingresados", "sin_datos"),
        ("no se encontraron comprobantes", "sin_datos"),
        ("la fecha ingresada debe ser menor a la fecha actual", "error_fecha"),
        ("captcha incorrecta", "captcha"),
        ("", ""),
        ("aviso desconocido", "error"),
        ("el ruc no tiene permisos", "error_formulario"),
    ],
)
def test_clasifica_los_avisos_del_portal(texto: str, esperado: str) -> None:
    assert emitted._clasificar_mensaje(texto) == esperado
