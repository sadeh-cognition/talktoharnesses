"""Sign a harness kind in to its provider in this terminal, with its own CLI.

For a host without sandboxes (``TTH_SANDBOX_BACKEND=none``), where a harness
uses the login its CLI keeps in the user's home directory and the sign-in API,
which needs a login container, is not there. The CLI is the one the harness
runs, so it need not be on ``PATH``.
"""

from __future__ import annotations

import os
import subprocess
from typing import Any

from django.core.management.base import BaseCommand, CommandError

from talktoharnesses.domain.errors import DomainError
from talktoharnesses.remote.local_venv import login_command, sandbox_backend
from talktoharnesses.remote.sandbox import SandboxConfig, harness_kind


class Command(BaseCommand):
    help = "Sign a harness kind in to its provider with its own CLI, in this terminal."

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument("kind", help="The harness, for example claude or prime-agent.")

    def handle(self, *args: Any, **options: Any) -> None:
        try:
            kind = harness_kind(options["kind"], "kind")
            if sandbox_backend(os.environ) != "none":
                raise CommandError(
                    "harnesses run in sandboxes here; sign in through the API "
                    "(POST /credentials/{kind}/logins) instead"
                )
            timeout = SandboxConfig.from_env().build_timeout
            command, environment = login_command(kind, environ=os.environ, timeout=timeout)
        except (DomainError, ValueError) as exc:
            raise CommandError(str(exc)) from exc
        if code := subprocess.run(command, env=environment, check=False).returncode:
            raise CommandError(f"the {kind.value} sign-in ended with exit code {code}")
