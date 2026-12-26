"""Unit tests for public host introspection and unsandboxed credential evaluation."""

from __future__ import annotations

import inspect
import json
import logging
from pathlib import Path

import pytest
from tth_types.enums import HarnessKind

from talktoharnesses.remote.credential_status import credential_statuses
from talktoharnesses.remote.host_info import harness_host_infos, kinds_on_platform
from talktoharnesses.remote.local_splits import LocalSplits
from talktoharnesses.remote.managed_logins import ManagedLogins
from talktoharnesses.remote.sandbox import SandboxConfig, credentialed_kinds


def test_host_info_introspection(tmp_path: Path) -> None:
    manifest = tmp_path / "tth-grok" / "src" / "tth_grok" / "data" / "compatibility" / "grok.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"floor": {"platforms": ["linux"]}}))

    assert HarnessKind.GROK in kinds_on_platform(
        [HarnessKind.GROK], sources_dir=tmp_path, platform="linux"
    )
    assert HarnessKind.GROK not in kinds_on_platform(
        [HarnessKind.GROK], sources_dir=tmp_path, platform="win32"
    )

    infos = harness_host_infos(
        {"HOME": str(tmp_path), "ANTHROPIC_API_KEY": "sk-test", "PATH": ""},
        sandboxes=False,
        sources_dir=tmp_path,
        platform="linux",
    )
    by_kind = {info.kind: info for info in infos}
    assert by_kind[HarnessKind.CLAUDE].ready is True
    assert by_kind[HarnessKind.CLAUDE].signs_in is True
    assert by_kind[HarnessKind.CLAUDE].api_key_variable == "ANTHROPIC_API_KEY"
    assert by_kind[HarnessKind.HARNESS].signs_in is False
    assert by_kind[HarnessKind.OPENCODE].missing_program == "opencode"


@pytest.mark.asyncio
async def test_host_info_unsandboxed_ignores_managed_logins_and_sandbox_auth_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    managed = ManagedLogins(home / ".local" / "state" / "talktoharnesses" / "logins").file(
        HarnessKind.CLAUDE
    )
    managed.parent.mkdir(parents=True)
    managed.write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "managed-token", "expiresAt": 9999999999999}}),
        encoding="utf-8",
    )

    env_managed_only = {"HOME": str(home), "PATH": ""}
    unsandboxed = {
        info.kind: info
        for info in harness_host_infos(
            env_managed_only, sandboxes=False, sources_dir=tmp_path, platform="linux"
        )
    }
    sandboxed = {
        info.kind: info
        for info in harness_host_infos(
            env_managed_only, sandboxes=True, sources_dir=tmp_path, platform="linux"
        )
    }
    local = LocalSplits(SandboxConfig(), environ=env_managed_only, state_dir=tmp_path / "local")
    creds = {item.kind: item for item in await local.credentials()}

    assert unsandboxed[HarnessKind.CLAUDE].ready is False
    assert creds[HarnessKind.CLAUDE].state == "unauthenticated"
    assert sandboxed[HarnessKind.CLAUDE].ready is True

    # Now add a real local CLI login alongside a nonexistent Docker-only override.
    local_login = home / ".claude" / ".credentials.json"
    local_login.parent.mkdir(parents=True)
    local_login.write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "local-token", "expiresAt": 9999999999999}}),
        encoding="utf-8",
    )
    env_with_stale_override = {
        "HOME": str(home),
        "PATH": "",
        "TTH_SANDBOX_CLAUDE_AUTH_FILE": str(tmp_path / "nonexistent.json"),
    }
    unsandboxed_with_override = {
        info.kind: info
        for info in harness_host_infos(
            env_with_stale_override, sandboxes=False, sources_dir=tmp_path, platform="linux"
        )
    }
    assert unsandboxed_with_override[HarnessKind.CLAUDE].ready is True

    # kinds_on_platform(environ=None) honors TTH_LOCAL_SPLITS_DIR in os.environ.
    custom_sources = tmp_path / "custom-sources"
    manifest = (
        custom_sources / "tth-grok" / "src" / "tth_grok" / "data" / "compatibility" / "grok.json"
    )
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"floor": {"platforms": ["linux"]}}), encoding="utf-8")
    monkeypatch.setenv("TTH_LOCAL_SPLITS_DIR", str(custom_sources))
    assert HarnessKind.GROK not in kinds_on_platform([HarnessKind.GROK], platform="win32")


def test_unsandboxed_credentialed_kinds_emits_no_warning_on_missing_auth_override(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    home = tmp_path / "home"
    local_login = home / ".claude" / ".credentials.json"
    local_login.parent.mkdir(parents=True)
    local_login.write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "local-token", "expiresAt": 9999999999999}}),
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING):
        ready = credentialed_kinds(
            {
                "HOME": str(home),
                "TTH_SANDBOX_CLAUDE_AUTH_FILE": str(tmp_path / "nonexistent.json"),
            },
            ignore_sandbox_auth_overrides=True,
        )

    assert HarnessKind.CLAUDE in ready
    assert [record for record in caplog.records if record.levelno >= logging.WARNING] == []
    assert "provider_config" not in inspect.signature(credential_statuses).parameters
