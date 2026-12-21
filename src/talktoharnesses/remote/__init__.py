"""Remote harness adapters: drive per-kind split services over HTTP + SSE.

Exports are resolved lazily so importing pure configuration submodules such as
:mod:`talktoharnesses.remote.sandbox` or :mod:`talktoharnesses.remote.docker_ops`
does not eagerly pull in POSIX-only host runtime modules.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from talktoharnesses.remote.adapter import RemoteHarnessAdapter as RemoteHarnessAdapter
    from talktoharnesses.remote.handle import RemoteProcessHandle as RemoteProcessHandle
    from talktoharnesses.remote.registry import (
        build_remote_adapter_registry as build_remote_adapter_registry,
    )
    from talktoharnesses.remote.sandbox import SandboxConfig as SandboxConfig
    from talktoharnesses.remote.sandbox import SandboxManager as SandboxManager
    from talktoharnesses.remote.sandbox import SplitEndpoint as SplitEndpoint

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "RemoteHarnessAdapter": ("talktoharnesses.remote.adapter", "RemoteHarnessAdapter"),
    "RemoteProcessHandle": ("talktoharnesses.remote.handle", "RemoteProcessHandle"),
    "build_remote_adapter_registry": (
        "talktoharnesses.remote.registry",
        "build_remote_adapter_registry",
    ),
    "SandboxConfig": ("talktoharnesses.remote.sandbox", "SandboxConfig"),
    "SandboxManager": ("talktoharnesses.remote.sandbox", "SandboxManager"),
    "SplitEndpoint": ("talktoharnesses.remote.sandbox", "SplitEndpoint"),
}

__all__ = list(_LAZY_EXPORTS)


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(import_module(module_name), attr_name)
    globals()[name] = value
    return value
