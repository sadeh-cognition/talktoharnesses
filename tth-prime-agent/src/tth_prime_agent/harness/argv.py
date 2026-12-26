"""Prime Agent RPC launch arguments."""

from __future__ import annotations

from tth_types.enums import HarnessKind, HarnessSetting
from tth_types.errors import require_offered

THINKING_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")


def build_prime_agent_argv(*, model: str | None, effort: str | None) -> tuple[str, ...]:
    argv = ["--mode", "rpc"]
    if model:
        argv.extend(("--model", model))
    if effort:
        require_offered(HarnessKind.PRIME_AGENT, HarnessSetting.EFFORT, effort, THINKING_LEVELS)
        argv.extend(("--thinking", effort))
    return tuple(argv)
