"""0005 clears stored modes the Grok and Claude splits never applied and now refuse."""

from __future__ import annotations

import importlib
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
from django.apps import apps

from talktoharnesses.django.models import (
    CommandRecord,
    ConversationAggregate,
    ConversationBindingRecord,
    HarnessRecord,
)

migration = importlib.import_module(
    "talktoharnesses.django.migrations.0005_normalize_harness_modes"
)

_NOW = datetime(2026, 10, 13, 12, 0, 0, tzinfo=UTC)


def _config(kind: str, mode: str | None) -> dict[str, Any]:
    return {"kind": kind, "mode": mode, "working_directory": "/ws"}


@pytest.mark.parametrize(
    ("kind", "mode", "kept"),
    [
        ("grok", None, None),
        ("grok", "", None),
        ("grok", "default", "default"),
        ("grok", "agent", None),
        ("claude", "", None),
        ("claude", "default", "default"),
        ("claude", "acceptEdits", "acceptEdits"),
        ("claude", "plan", "plan"),
        ("claude", "bypassPermissions", None),
        ("codex", "", None),
        ("codex", "read_only", "read_only"),
        ("cursor", "agent", "agent"),
    ],
)
def test_normalize_configuration(kind: str, mode: str | None, kept: str | None) -> None:
    configuration = _config(kind, mode)
    changed = migration.normalize_configuration(configuration)
    assert configuration["mode"] == kept
    assert changed is (mode != kept)


@pytest.mark.django_db
def test_migration_normalizes_harnesses_bindings_aggregates_and_pending_switches() -> None:
    grok = HarnessRecord.objects.create(
        harness_id=uuid4(),
        owner_id="owner",
        name="grok",
        kind="grok",
        configuration=_config("grok", "agent"),
        created_at=_NOW,
    )
    claude = HarnessRecord.objects.create(
        harness_id=uuid4(),
        owner_id="owner",
        name="claude",
        kind="claude",
        configuration=_config("claude", "plan"),
        created_at=_NOW,
    )
    cid = uuid4()
    binding_id = uuid4()
    switch_id = uuid4()
    switch = {
        "id": str(switch_id),
        "kind": "switch_harness",
        "payload": {
            "kind": "switch_harness",
            "configuration": _config("claude", "bypassPermissions"),
        },
    }
    turn = {"id": str(uuid4()), "kind": "submit_turn", "payload": {"kind": "submit_turn"}}
    state = {
        "conversation": {"id": str(cid)},
        "binding": {"id": str(binding_id), "kind": "grok", "configuration": _config("grok", "")},
        "commands": {str(switch_id): switch, turn["id"]: turn},
    }
    conversation = ConversationAggregate.objects.create(
        conversation_id=cid, owner_id="owner", updated_at=_NOW, mode="", state=state
    )
    binding = ConversationBindingRecord.objects.create(
        binding_id=binding_id,
        conversation=conversation,
        kind="grok",
        configuration=_config("grok", ""),
        created_at=_NOW,
    )
    command = CommandRecord.objects.create(
        command_id=switch_id,
        conversation=conversation,
        idempotency_key="switch-1",
        status="accepted",
        data=switch,
    )
    untouched = ConversationAggregate.objects.create(
        conversation_id=uuid4(),
        owner_id="owner",
        updated_at=_NOW,
        mode="plan",
        state={"binding": {"configuration": _config("claude", "plan")}, "commands": {}},
    )

    migration.normalize_modes(apps, None)

    grok.refresh_from_db()
    claude.refresh_from_db()
    conversation.refresh_from_db()
    binding.refresh_from_db()
    command.refresh_from_db()
    untouched.refresh_from_db()
    assert grok.configuration["mode"] is None
    assert claude.configuration["mode"] == "plan"
    assert binding.configuration["mode"] is None
    assert conversation.mode is None
    assert conversation.state["binding"]["configuration"]["mode"] is None
    pending = conversation.state["commands"][str(switch_id)]
    assert pending["payload"]["configuration"]["mode"] is None
    assert command.data["payload"]["configuration"]["mode"] is None
    assert untouched.mode == "plan"
    assert untouched.state["binding"]["configuration"]["mode"] == "plan"
