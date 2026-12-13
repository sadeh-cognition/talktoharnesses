"""Strict Pydantic model validation."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from talktoharnesses.domain import (
    CanonicalToolResult,
    Command,
    CommandKind,
    Conversation,
    ConversationStatus,
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessKind,
)
from talktoharnesses.domain.models import SubmitTurnPayload


def test_extra_fields_forbidden() -> None:
    with pytest.raises(ValidationError):
        HarnessCapabilities(
            kind=HarnessKind.GROK,
            version="1",
            unknown_field=True,  # type: ignore[call-arg]
        )


def test_harness_configuration_rejects_executable_path_kwarg() -> None:
    with pytest.raises(ValidationError):
        HarnessConfiguration(
            kind=HarnessKind.GROK,
            working_directory="/tmp",
            executable_path="/old/grok",  # type: ignore[call-arg]
        )


def test_naive_datetime_rejected() -> None:
    with pytest.raises(ValidationError):
        Conversation(
            owner_id="u1",
            status=ConversationStatus.IDLE,
            created_at=datetime(2026, 1, 1),  # naive
            updated_at=datetime(2026, 1, 1, tzinfo=UTC),
        )


def test_utc_datetime_accepted() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    conv = Conversation(
        owner_id="u1",
        created_at=now,
        updated_at=now,
    )
    assert conv.display_title == "Untitled conversation"
    assert conv.next_event_sequence == 1


@pytest.mark.parametrize(
    ("titles", "expected"),
    [
        pytest.param(
            {
                "title_native": "Native title",
                "title_manual": "Manual title",
                "title_derived": "Derived title",
            },
            "Native title",
            id="native-first",
        ),
        pytest.param(
            {"title_manual": "Manual title", "title_derived": "Derived title"},
            "Manual title",
            id="manual-over-derived",
        ),
        pytest.param({"title_derived": "Derived title"}, "Derived title", id="derived-last"),
    ],
)
def test_display_title_prefers_native_manual_then_derived(
    titles: dict[str, str], expected: str
) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    conversation = Conversation(owner_id="u1", created_at=now, updated_at=now, **titles)
    assert conversation.display_title == expected


def test_lazy_module_getattr_unknown_names() -> None:
    import talktoharnesses.application as application
    import talktoharnesses.django as django_pkg

    with pytest.raises(AttributeError):
        _ = application.not_a_real_export  # type: ignore[attr-defined]
    with pytest.raises(AttributeError):
        _ = django_pkg.not_a_real_export  # type: ignore[attr-defined]


def test_tool_output_tail_byte_limit() -> None:
    big = "discarded" + "ä" * 2000 + "latest result"
    result = CanonicalToolResult(
        turn_id=uuid4(),
        tool_name="bash",
        output_tail=big,
    )
    assert len(result.output_tail.encode("utf-8")) <= 2048
    assert result.output_tail.endswith("latest result")
    assert not result.output_tail.startswith("discarded")


def test_models_reject_coercion() -> None:
    with pytest.raises(ValidationError):
        HarnessCapabilities(
            kind=HarnessKind.CODEX,
            version="1",
            supports_resume=1,  # type: ignore[arg-type]
        )
    with pytest.raises(ValidationError):
        HarnessCapabilities(
            kind=HarnessKind.CODEX,
            version="1",
            models=[],  # type: ignore[arg-type]
        )


def test_command_kind_must_match_payload() -> None:
    with pytest.raises(ValidationError):
        Command(
            conversation_id=uuid4(),
            kind=CommandKind.INTERRUPT,
            idempotency_key="key",
            payload=SubmitTurnPayload(prompt="do work"),
            created_at=datetime.now(UTC),
        )


def test_pending_interaction_kind_must_match_request() -> None:
    from tth_types.harness import (
        ApprovalRequestPayload,
        CanonicalQuestion,
        StructuredQuestionPayload,
    )

    from talktoharnesses.domain import InteractionKind, PendingInteraction

    now = datetime.now(UTC)
    question = CanonicalQuestion(id="q1", header="H", question="Q")
    with pytest.raises(ValidationError, match="does not match request kind"):
        PendingInteraction(
            conversation_id=uuid4(),
            turn_id=uuid4(),
            kind=InteractionKind.APPROVAL,
            request=StructuredQuestionPayload(questions=(question,)),
            created_at=now,
        )
    with pytest.raises(ValidationError, match="does not match request kind"):
        PendingInteraction(
            conversation_id=uuid4(),
            turn_id=uuid4(),
            kind=InteractionKind.STRUCTURED_QUESTION,
            request=ApprovalRequestPayload(tool_name="Bash"),
            created_at=now,
        )


def test_create_session_request_mode_invariants() -> None:
    from tth_types.split_api import CreateSessionRequest

    cfg = HarnessConfiguration(kind=HarnessKind.CLAUDE, working_directory="/tmp")
    with pytest.raises(ValidationError, match="native_session_id"):
        CreateSessionRequest(
            mode="resume",
            conversation_id=uuid4(),
            binding_id=uuid4(),
            adapter_version="0.1.0",
            configuration=cfg,
        )
    with pytest.raises(ValidationError, match="only valid when mode is 'resume'"):
        CreateSessionRequest(
            mode="start",
            conversation_id=uuid4(),
            binding_id=uuid4(),
            adapter_version="0.1.0",
            configuration=cfg,
            native_session_id="native-1",
        )
    with pytest.raises(ValidationError, match="only valid when mode is 'resume'"):
        CreateSessionRequest(
            mode="start",
            conversation_id=uuid4(),
            binding_id=uuid4(),
            adapter_version="0.1.0",
            configuration=cfg,
            session_model="claude-sonnet-4-6",
        )


def test_command_approval_action_form_and_policy_honors_explicit_form() -> None:
    from tth_types.harness import ApprovalRequestPayload, CommandApprovalAction
    from tth_types.sandbox import CommandRule

    from talktoharnesses.command_policy import check_approval_request

    with pytest.raises(ValidationError):
        CommandApprovalAction(argv=("git", "status"), command_form="shell")

    rules = (CommandRule(argv=("git", "status")),)
    # Explicit shell form is parsed as a shell line, so the deny rule matches `git status`.
    shell_decision = check_approval_request(
        ApprovalRequestPayload(
            tool_name="Bash", action=CommandApprovalAction.from_shell_line("git status")
        ),
        cwd="/tmp",
        rules=rules,
    )
    assert shell_decision is not None and not shell_decision.allowed
    # Explicit argv form with one element is NEVER split into ("git", "status").
    argv_decision = check_approval_request(
        ApprovalRequestPayload(
            tool_name="Bash", action=CommandApprovalAction.from_argv(("git status",))
        ),
        cwd="/tmp",
        rules=rules,
    )
    assert argv_decision is not None and argv_decision.allowed


def test_conversation_state_invariants_and_legacy_idle_reap_field() -> None:
    from tth_types.usage import SessionUsageTotals

    from talktoharnesses.domain import ConversationState, Turn, TurnStatus

    now = datetime.now(UTC)
    base = ConversationState(
        conversation=Conversation(owner_id="u1", created_at=now, updated_at=now)
    )
    assert base.idle_reap_eligible is True

    # Legacy snapshots carrying stored idle_reap_eligible still deserialize cleanly.
    raw = base.model_dump()
    raw["idle_reap_eligible"] = False
    reloaded = ConversationState.model_validate(raw)
    assert reloaded.idle_reap_eligible is True

    # active_turn_usage requires active_turn.
    with pytest.raises(ValidationError):
        ConversationState.model_validate(
            {
                **base.model_dump(),
                "active_turn_usage": SessionUsageTotals(
                    input_tokens=1, output_tokens=1
                ).model_dump(),
            }
        )

    # queued_turn and queued_user_text must be set together.
    turn = Turn(conversation_id=base.conversation.id, status=TurnStatus.QUEUED, created_at=now)
    with pytest.raises(ValidationError):
        ConversationState.model_validate(
            {**base.model_dump(), "queued_turn": turn.model_dump(), "queued_user_text": None}
        )
    with pytest.raises(ValidationError):
        ConversationState.model_validate(
            {**base.model_dump(), "queued_turn": None, "queued_user_text": "orphan"}
        )


def test_approval_rule_input_accepts_uuid_dict_string_dict_and_models() -> None:
    from talktoharnesses.domain.approval_rules import (
        ApprovalRuleInput,
        ConversationRuleScope,
        ExactArgvMatcher,
    )
    from talktoharnesses.domain.enums import ApprovalRuleDecision

    conversation_id = uuid4()

    # 1. Python dict containing a UUID instance (previously broke json.dumps).
    from_uuid_dict = ApprovalRuleInput.model_validate(
        {
            "decision": ApprovalRuleDecision.ALLOW,
            "scope": {"kind": "conversation", "conversation_id": conversation_id},
            "matcher": {"kind": "exact_argv", "argv": ["git", "status"]},
        }
    )
    assert from_uuid_dict.scope == ConversationRuleScope(conversation_id=conversation_id)
    assert from_uuid_dict.matcher == ExactArgvMatcher(argv=("git", "status"))

    # 2. JSON-string UUID dict.
    from_str_dict = ApprovalRuleInput.model_validate(
        {
            "decision": ApprovalRuleDecision.ALLOW,
            "scope": {"kind": "conversation", "conversation_id": str(conversation_id)},
            "matcher": {"kind": "exact_argv", "argv": ("git", "status")},
        }
    )
    assert from_str_dict == from_uuid_dict

    # 3. Already-constructed BaseModel scope and matcher instances.
    scope_model = ConversationRuleScope(conversation_id=conversation_id)
    matcher_model = ExactArgvMatcher(argv=("git", "status"))
    from_models = ApprovalRuleInput(
        decision=ApprovalRuleDecision.ALLOW,
        scope=scope_model,
        matcher=matcher_model,
    )
    assert from_models.scope is scope_model
    assert from_models.matcher is matcher_model
