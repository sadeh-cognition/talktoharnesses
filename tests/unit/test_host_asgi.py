"""``host.asgi``, the application the repository's own host serves: the package's
API and lifespan, and the admin's static files."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
# In a process of its own, because importing it sets Django and telemetry up.
PROBE = """
import asyncio, json
from host.asgi import application
import httpx
from django.conf import settings
from django.core.management import call_command
from django.templatetags.static import static

call_command("migrate", verbosity=0)

async def main():
    received, sent = asyncio.Queue(), asyncio.Queue()
    lifespan = asyncio.create_task(application({"type": "lifespan"}, received.get, sent.put))
    await received.put({"type": "lifespan.startup"})
    events = [(await sent.get())["type"]]
    transport = httpx.ASGITransport(application, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        style = static("admin/css/base.css")
        # httpx resolves dots in a path unless they are encoded.
        outside = static("") + "%2e%2e/apps.py"
        answers = {
            name: await client.get(path)
            for name, path in {
                "style": style,
                "missing": static("missing.css"),
                "outside": outside,
                "health": "/api/v1/health",
                "harnesses": "/api/v1/harnesses",
            }.items()
        }
    await received.put({"type": "lifespan.shutdown"})
    events.append((await sent.get())["type"])
    await lifespan
    return {
        "debug": settings.DEBUG,
        "lifespan": events,
        "status": {name: answer.status_code for name, answer in answers.items()},
        "type": answers["style"].headers["content-type"],
        "outside": answers["outside"].text,
    }

print(json.dumps(asyncio.run(main())))
"""


@pytest.fixture(scope="module")
def answered(tmp_path_factory: pytest.TempPathFactory) -> dict[str, object]:
    home = tmp_path_factory.mktemp("host")
    env_file = home / "env"
    env_file.write_text("", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-c", PROBE],
        cwd=REPO_ROOT,
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(home),
            "TTH_ENV_FILE": str(env_file),
            "TTH_DEBUG": "0",
            "TTH_SECRET_KEY": "a" * 64,
            "TALKTOHARNESSES_JWT_SIGNING_KEY": "b" * 64,
            "TTH_DB_PATH": str(home / "db.sqlite3"),
            "TTH_LOG_FILE": str(home / "host.log"),
            # Its lifespan starts without Docker.
            "TTH_SANDBOX_BACKEND": "none",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "0",
        },
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_the_admin_has_its_styles_without_debugging(answered: dict[str, object]) -> None:
    assert answered["debug"] is False
    status = answered["status"]
    assert isinstance(status, dict)
    assert status["style"] == 200
    assert str(answered["type"]).startswith("text/css")


def test_only_static_files_are_served(answered: dict[str, object]) -> None:
    status = answered["status"]
    assert isinstance(status, dict)
    assert status["missing"] == 404
    assert status["outside"] >= 400
    assert "AppConfig" not in str(answered["outside"])


def test_the_api_and_the_lifespan_go_on_behind_them(answered: dict[str, object]) -> None:
    assert answered["lifespan"] == ["lifespan.startup.complete", "lifespan.shutdown.complete"]
    status = answered["status"]
    assert isinstance(status, dict)
    assert status["health"] == 200
    # Without a token.
    assert status["harnesses"] == 401
