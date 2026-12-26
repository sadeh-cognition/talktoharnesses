"""Internal process-bound adapter hooks (not part of HarnessAdapter)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol, runtime_checkable

from tth_types.harness import HarnessConfiguration

from tth_prime_agent.runtime.handle import ProcessHandle


@runtime_checkable
class ProcessBoundAdapter(Protocol):
    """Duck-typed hooks for adapters that speak over a supervised process."""

    def bind_process(self, process: ProcessHandle) -> None: ...

    def build_argv(self, config: HarnessConfiguration) -> tuple[str, ...]: ...


@runtime_checkable
class EnvironmentProvidingAdapter(Protocol):
    """Optional hook for process-bound adapters that supply extra child env vars."""

    def build_environment(self, config: HarnessConfiguration) -> Mapping[str, str] | None: ...
