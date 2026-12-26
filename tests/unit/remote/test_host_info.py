"""Unit tests for public host introspection and unsandboxed credential evaluation."""

from __future__ import annotations

import inspect
import json
import logging
from pathlib import Path

import pytest
from tth_types.enums import HarnessKind

from talktoharnesses.remote import sandbox_auth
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


def test_unsandboxed_credential_environ_windows_home_precedence_and_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host_home = tmp_path / "real-host-home"
    host_home.mkdir()
    monkeypatch.setattr(sandbox_auth.sys, "platform", "win32")
    monkeypatch.setattr(sandbox_auth.Path, "home", staticmethod(lambda: host_home))

    # (a) USERPROFILE takes precedence over MSYS HOME and strips case-variant home keys.
    msys_env = {
        "USERPROFILE": r"C:\Users\ada",
        "home": "/c/msys/ada",
        "tth_sandbox_claude_auth_file": str(tmp_path / "ignored.json"),
    }
    resolved_userprofile = sandbox_auth.unsandboxed_credential_environ(msys_env)
    assert resolved_userprofile["HOME"] == r"C:\Users\ada"
    assert "home" not in resolved_userprofile
    assert [k for k in resolved_userprofile if k.upper() == "HOME"] == ["HOME"]
    assert "tth_sandbox_claude_auth_file" not in resolved_userprofile

    # (b) HOMEDRIVE + HOMEPATH is used when USERPROFILE is absent or blank.
    resolved_drive_path = sandbox_auth.unsandboxed_credential_environ(
        {
            "USERPROFILE": "   ",
            "HOMEDRIVE": "D:",
            "HOMEPATH": r"\Users\grace",
            "HOME": "/c/msys/grace",
        }
    )
    assert resolved_drive_path["HOME"] == r"D:\Users\grace"

    resolved_homepath_only = sandbox_auth.unsandboxed_credential_environ(
        {"homepath": r"\Users\onlypath", "HOME": "/c/msys/other"}
    )
    assert resolved_homepath_only["HOME"] == r"\Users\onlypath"

    # (c) Isolated {"HOME": ...} and lowercase {"home": ...} honor environ without Path.home().
    isolated_home = tmp_path / "isolated-home"
    resolved_home = sandbox_auth.unsandboxed_credential_environ({"HOME": str(isolated_home)})
    assert resolved_home == {"HOME": str(isolated_home)}

    resolved_lower_home = sandbox_auth.unsandboxed_credential_environ({"home": str(isolated_home)})
    assert resolved_lower_home == {"HOME": str(isolated_home)}
    assert "home" not in resolved_lower_home

    # (d) Empty or blank environ falls back to Path.home().
    assert sandbox_auth.unsandboxed_credential_environ({}) == {"HOME": str(host_home)}
    assert sandbox_auth.unsandboxed_credential_environ(
        {"USERPROFILE": " ", "HOMEPATH": "", "HOME": "  "}
    )["HOME"] == str(host_home)


@pytest.mark.asyncio
async def test_host_info_and_credentialed_kinds_isolated_on_simulated_win32(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    unrelated_host_home = tmp_path / "empty-host-home"
    unrelated_host_home.mkdir()
    monkeypatch.setattr(sandbox_auth.sys, "platform", "win32")
    monkeypatch.setattr(sandbox_auth.Path, "home", staticmethod(lambda: unrelated_host_home))

    await test_host_info_unsandboxed_ignores_managed_logins_and_sandbox_auth_overrides(
        tmp_path, monkeypatch
    )
    test_unsandboxed_credentialed_kinds_emits_no_warning_on_missing_auth_override(
        tmp_path / "second", caplog
    )
