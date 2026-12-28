"""The URLs ``host.urls`` adds to the package's API."""

from __future__ import annotations

from http import HTTPStatus

from django.test import Client, override_settings


@override_settings(ROOT_URLCONF="host.urls", DEBUG=False)
def test_the_admin_has_its_styles_without_debugging() -> None:
    response = Client().get("/static/admin/css/base.css")

    assert response.status_code == HTTPStatus.OK
    assert response.headers["Content-Type"].startswith("text/css")


@override_settings(ROOT_URLCONF="host.urls", DEBUG=False)
def test_only_static_files_are_served() -> None:
    client = Client(raise_request_exception=False)

    assert client.get("/static/missing.css").status_code == HTTPStatus.NOT_FOUND
    assert client.get("/static/../settings.py").status_code == HTTPStatus.BAD_REQUEST
