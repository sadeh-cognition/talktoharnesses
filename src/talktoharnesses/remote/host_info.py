"""Public host-side introspection for harness platforms and setup metadata.

Host tools (such as Agentbahn's setup and doctor) call this module instead of
inspecting TalkToHarnesses' internal source-tree layout or ``HARNESS_SANDBOX_SPECS``.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from tth_types.enums import HarnessKind

from talktoharnesses.remote.docker_ops import kind_slug
from talktoharnesses.remote.local_venv import default_sources_dir, missing_program
from talktoharnesses.remote.sandbox import credentialed_kinds
from talktoharnesses.remote.sandbox_specs import HARNESS_SANDBOX_SPECS

__all__ = [
    "HarnessHostInfo",
    "harness_host_infos",
    "kinds_on_platform",
]


@dataclass(frozen=True, slots=True)
class HarnessHostInfo:
    """Host-facing metadata for one harness kind."""

    kind: HarnessKind
    slug: str
    ready: bool
    missing_program: str | None
    signs_in: bool
    api_key_variable: str | None


def _runs_on_platform(kind: HarnessKind, sources_dir: Path, platform: str) -> bool:
    slug = kind_slug(kind)
    manifest = (
        sources_dir
        / f"tth-{slug}"
        / "src"
        / f"tth_{kind.value}"
        / "data"
        / "compatibility"
        / f"{kind.value}.json"
    )
    try:
        floor = json.loads(manifest.read_text(encoding="utf-8"))["floor"]
        return platform in floor["platforms"]
    except (OSError, ValueError, KeyError, TypeError):
        return True


def kinds_on_platform(
    kinds: Iterable[HarnessKind] | None = None,
    *,
    sources_dir: Path | None = None,
    platform: str = sys.platform,
    environ: Mapping[str, str] | None = None,
) -> tuple[HarnessKind, ...]:
    """The ``kinds`` that run on ``platform`` without a sandbox, from each
    split's compatibility manifest; a kind whose manifest cannot be read counts
    as supported."""
    resolved_sources = (
        sources_dir
        if sources_dir is not None
        else default_sources_dir(os.environ if environ is None else environ)
    )
    candidates = tuple(HarnessKind) if kinds is None else tuple(kinds)
    return tuple(kind for kind in candidates if _runs_on_platform(kind, resolved_sources, platform))


def harness_host_infos(
    environ: Mapping[str, str],
    *,
    sandboxes: bool,
    sources_dir: Path | None = None,
    platform: str = sys.platform,
) -> tuple[HarnessHostInfo, ...]:
    """Metadata for every harness kind runnable on this host, sorted by slug.

    Raises :class:`ValueError` when ``environ`` holds invalid TalkToHarnesses
    settings.
    """
    ready_kinds = frozenset(
        credentialed_kinds(environ, ignore_sandbox_auth_overrides=not sandboxes)
    )
    all_kinds = tuple(HarnessKind)
    kinds = (
        all_kinds
        if sandboxes
        else kinds_on_platform(
            all_kinds, sources_dir=sources_dir, platform=platform, environ=environ
        )
    )
    infos = []
    for kind in kinds:
        spec = HARNESS_SANDBOX_SPECS[kind]
        keys = spec.default_env_passthrough
        infos.append(
            HarnessHostInfo(
                kind=kind,
                slug=kind_slug(kind),
                ready=kind in ready_kinds,
                missing_program=None if sandboxes else missing_program(kind, environ),
                signs_in=spec.auth_file is not None,
                api_key_variable=keys[0] if keys else None,
            )
        )
    infos.sort(key=lambda info: info.slug)
    return tuple(infos)
