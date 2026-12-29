"""Smoke test for the repository's Django host with debugging disabled."""

from __future__ import annotations

from pathlib import Path

from tests.host_process import run_host_script

PROBE = """
import asyncio

import httpx
from django.conf import settings
from django.templatetags.static import static
from host.asgi import application


async def main():
    assert settings.DEBUG is False
    transport = httpx.ASGITransport(application)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        style = await client.get(static("admin/css/base.css"))
        assert style.status_code == 200, style
        assert style.headers["content-type"].split(";", 1)[0] == "text/css"
        assert (await client.get(static("missing.css"))).status_code == 404
        assert (await client.get("/api/v1/health")).status_code == 200


asyncio.run(main())
"""


def test_the_admin_has_its_styles_without_debugging(tmp_path: Path) -> None:
    result = run_host_script(
        tmp_path,
        PROBE,
        TTH_DEBUG="0",
        TTH_SECRET_KEY="a" * 64,
        TALKTOHARNESSES_JWT_SIGNING_KEY="b" * 64,
    )
    assert result.returncode == 0, result.stderr
