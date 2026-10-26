"""Which guard covers a harness's shell commands under a project policy."""

from __future__ import annotations

from uuid import uuid4

import pytest

from tth_types.enums import HarnessKind
from tth_types.sandbox import SandboxPolicyRef, command_guard_coverage

POLICY = SandboxPolicyRef(id=uuid4(), revision=1)


@pytest.mark.parametrize("kind", list(HarnessKind))
@pytest.mark.parametrize("yolo", [False, True])
def test_no_policy_means_no_guard(kind: HarnessKind, yolo: bool) -> None:
    assert command_guard_coverage(kind, yolo=yolo, policy=None) == "unavailable"


@pytest.mark.parametrize("kind", [HarnessKind.CLAUDE, HarnessKind.GROK])
@pytest.mark.parametrize("yolo", [False, True])
def test_hook_kinds_guard_before_execution_in_yolo_too(kind: HarnessKind, yolo: bool) -> None:
    assert command_guard_coverage(kind, yolo=yolo, policy=POLICY) == "pre_execution"


@pytest.mark.parametrize(
    "kind", sorted(set(HarnessKind) - {HarnessKind.CLAUDE, HarnessKind.GROK}, key=str)
)
def test_other_kinds_guard_approvals_and_nothing_in_yolo(kind: HarnessKind) -> None:
    assert command_guard_coverage(kind, yolo=False, policy=POLICY) == "approval_only"
    assert command_guard_coverage(kind, yolo=True, policy=POLICY) == "unavailable"
