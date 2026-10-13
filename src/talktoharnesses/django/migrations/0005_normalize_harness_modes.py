"""Clear stored harness modes the provider splits now refuse.

Grok and Claude used to ignore ``configuration.mode``; their splits now
validate it, and the runtime probes before every start and resume, so a mode
they never applied would fail conversations that used to run. Such a mode was
never in effect, and clearing it keeps exactly the behavior those harnesses
had. An empty mode always meant the kind's default and is stored as no mode.

The accepted modes are a snapshot of what the splits accepted at this
migration; they are not read from the live adapters.
"""

from __future__ import annotations

from typing import Any

from django.db import migrations

# Per kind, the modes kept; any other value is cleared. Kinds absent here keep
# every non-empty mode.
ACCEPTED_MODES: dict[str, frozenset[str]] = {
    "grok": frozenset({"default"}),
    "claude": frozenset({"default", "acceptEdits", "plan"}),
}


def normalize_configuration(configuration: Any) -> bool:
    """Clear an unapplied or empty mode in a stored configuration; True when changed."""
    if not isinstance(configuration, dict):
        return False
    mode = configuration.get("mode")
    if mode is None:
        return False
    accepted = ACCEPTED_MODES.get(configuration.get("kind"))
    if mode != "" and (accepted is None or mode in accepted):
        return False
    configuration["mode"] = None
    return True


def _normalize_command(command: Any) -> bool:
    """A pending harness switch carries the configuration it will start."""
    if not isinstance(command, dict):
        return False
    payload = command.get("payload")
    if not isinstance(payload, dict):
        return False
    return normalize_configuration(payload.get("configuration"))


def normalize_state(state: Any) -> bool:
    """Normalize the aggregate's active binding and pending switch commands."""
    if not isinstance(state, dict):
        return False
    changed = False
    binding = state.get("binding")
    if isinstance(binding, dict):
        changed |= normalize_configuration(binding.get("configuration"))
    commands = state.get("commands")
    if isinstance(commands, dict):
        for command in commands.values():
            changed |= _normalize_command(command)
    return changed


def normalize_modes(apps: Any, schema_editor: Any) -> None:
    del schema_editor
    harnesses = apps.get_model("talktoharnesses", "HarnessRecord")
    bindings = apps.get_model("talktoharnesses", "ConversationBindingRecord")
    conversations = apps.get_model("talktoharnesses", "ConversationAggregate")
    commands = apps.get_model("talktoharnesses", "CommandRecord")

    for harness in harnesses.objects.iterator():
        if normalize_configuration(harness.configuration):
            harness.save(update_fields=["configuration"])
    for binding in bindings.objects.iterator():
        if normalize_configuration(binding.configuration):
            binding.save(update_fields=["configuration"])
    for conversation in conversations.objects.iterator():
        if not normalize_state(conversation.state):
            continue
        binding = conversation.state.get("binding")
        configuration = binding.get("configuration") if isinstance(binding, dict) else None
        # The denormalized list column mirrors the active binding's mode.
        conversation.mode = configuration.get("mode") if isinstance(configuration, dict) else None
        conversation.save(update_fields=["state", "mode"])
    for command in commands.objects.iterator():
        if _normalize_command(command.data):
            command.save(update_fields=["data"])


class Migration(migrations.Migration):
    dependencies = [("talktoharnesses", "0004_project_sandbox_policies")]

    operations = [
        # The cleared values were never applied, so there is nothing to restore.
        migrations.RunPython(normalize_modes, migrations.RunPython.noop),
    ]
