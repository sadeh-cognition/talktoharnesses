"""Fake native transports/SDK surfaces for the adapter contract suite."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from tth_types.adapter import HarnessAdapter
from tth_types.enums import HarnessKind
from tth_types.harness import HarnessCapabilities, HarnessConfiguration

from tests.claude_transport import FakeClaudeClient, fake_client_adapter
from tests.releases import compatible_probe


def _patch_probe(monkeypatch: Any, kind: HarnessKind) -> None:
    assert kind is HarnessKind.CLAUDE
    monkeypatch.setattr("tth_claude.harness.adapter.probe_claude", compatible_probe)


def make_adapter_factory(
    kind: HarnessKind,
    monkeypatch: Any,
) -> Callable[[], tuple[HarnessAdapter, Callable[[HarnessAdapter], Any]]]:
    _patch_probe(monkeypatch, kind)

    def factory() -> tuple[HarnessAdapter, Callable[[HarnessAdapter], Any]]:
        adapter: HarnessAdapter = fake_client_adapter(FakeClaudeClient)
        return adapter, _noop_bind

    return factory


def config_for(kind: HarnessKind) -> HarnessConfiguration:
    return HarnessConfiguration(
        kind=kind, working_directory="/tmp", model="default", mode="default"
    )


def _noop_bind(_adapter: HarnessAdapter) -> None:
    return None


def capabilities_for(kind: HarnessKind) -> HarnessCapabilities:
    return HarnessCapabilities(kind=kind, version="test")
