"""Probe the installed CLI and its live MSP model catalog."""

from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path
from uuid import uuid4

from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.harness import HarnessCapabilities, HarnessConfiguration, HarnessModelInfo

from tth_muse.harness.compatibility import compare_versions, load_muse_compatibility
from tth_muse.harness.connection import MuseConnection
from tth_muse.runtime.spec import ProcessSpec
from tth_muse.runtime.supervisor import ProcessSupervisor
from tth_muse.shared.compatibility import assert_supported_platform, reject_below_floor
from tth_muse.shared.paths import naming_executable, resolve_kind_executable


def build_argv(config: HarnessConfiguration) -> tuple[str, ...]:
    return ("serve", "--disable-sandbox", "--trust-workspace") if config.yolo else ("serve",)


def require_default_mode(mode: str | None) -> None:
    """Muse's approval policy comes from ``yolo``, so only the default mode is honest."""
    if mode not in {None, "", "default"}:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "Muse does not apply a mode; recreate the harness without one",
            details={"mode": mode},
        )


async def probe_muse(config: HarnessConfiguration) -> HarnessCapabilities:
    require_default_mode(config.mode)
    if config.effort is not None:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE, "Muse MSP does not advertise effort discovery"
        )
    doc = load_muse_compatibility()
    # Before looking for the CLI: installing it would not help on this platform.
    assert_supported_platform(sys.platform, doc.floor.platforms, harness_label="muse")
    executable = resolve_kind_executable(HarnessKind.MUSE)
    version, models = await _inspect_host(executable, config)
    if config.model is not None and config.model not in {model.id for model in models}:
        raise DomainError(ErrorCode.PROVIDER_INCOMPATIBLE, "Muse model is not in its catalog")
    return HarnessCapabilities(
        kind=HarnessKind.MUSE,
        version=version,
        models=models,
        **doc.floor.capabilities.model_dump(),
    )


async def _inspect_host(
    executable: Path, config: HarnessConfiguration
) -> tuple[str, tuple[HarnessModelInfo, ...]]:
    """Run ``muse --version`` and read the live ``model/list`` from a host."""
    with naming_executable(HarnessKind.MUSE):
        process = await asyncio.create_subprocess_exec(
            str(executable),
            "--version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    try:
        stdout, stderr = await process.communicate()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode != 0:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "muse --version failed",
            details={
                "reason": "version_command_failed",
                "harness": "muse",
                "returncode": process.returncode,
                "stderr": stderr.decode("utf-8", errors="replace")[:500],
            },
        )
    version_stdout = stdout.decode("utf-8", errors="replace")
    match = re.fullmatch(r"Muse Code (\d+\.\d+\.\d+) \(([^)]+)\)\s*", version_stdout)
    if match is None:
        raise DomainError(
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "malformed Muse version output",
            details={
                "reason": "version_unreadable",
                "harness": "muse",
                "version_stdout": version_stdout[:200],
            },
        )
    version = match[2]
    doc = load_muse_compatibility()
    # Reject unsupported builds before spawning a host for the catalog.
    reject_below_floor(
        probed=version,
        floor=doc.floor.version,
        compare=compare_versions,
        harness_label="muse",
        details={"cli_version": version},
    )
    caps = HarnessCapabilities(
        kind=HarnessKind.MUSE, version=version, **doc.floor.capabilities.model_dump()
    )
    supervisor = ProcessSupervisor()
    launch = supervisor.build_launch_snapshot(
        executable_path=str(executable),
        working_directory=config.working_directory,
        workspace_roots=config.workspace_roots,
        capabilities=caps,
        model=config.model,
        mode=config.mode,
        adapter_version=doc.adapter_version,
    )
    handle = await supervisor.spawn(
        ProcessSpec(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            process_id=uuid4(),
            launch=launch,
            argv=build_argv(config),
        )
    )

    async def ignore(*_args: object) -> None:
        pass

    connection = MuseConnection(handle, ignore, ignore)
    try:
        await connection.initialize()
        catalog = await connection.request("model/list")
        return version, tuple(
            HarnessModelInfo(id=row["modelId"], label=row.get("displayLabel") or row["modelId"])
            for row in catalog["models"]
        )
    finally:
        await connection.close()
        await handle.close()
