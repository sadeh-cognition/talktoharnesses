"""Private relational storage models for the optional Django backend."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from django.conf import settings
from django.db import models


class ConversationAggregate(models.Model):
    conversation_id: models.UUIDField[UUID, UUID] = models.UUIDField(
        primary_key=True, editable=False
    )
    owner_id: models.CharField[str, str] = models.CharField(max_length=255, db_index=True)
    version: models.PositiveBigIntegerField[int, int] = models.PositiveBigIntegerField(default=0)
    next_event_sequence: models.PositiveBigIntegerField[int, int] = models.PositiveBigIntegerField(
        default=1
    )
    updated_at: models.DateTimeField[datetime, datetime] = models.DateTimeField()
    deleted_at: models.DateTimeField[datetime | None, datetime | None] = models.DateTimeField(
        null=True, blank=True
    )
    # Denormalized list/search shell fields (avoid loading full aggregate JSON).
    title: models.CharField[str, str] = models.CharField(max_length=512, default="")
    status: models.CharField[str, str] = models.CharField(max_length=32, default="idle")
    harness_kind: models.CharField[str | None, str | None] = models.CharField(
        max_length=32, null=True, blank=True
    )
    model: models.CharField[str | None, str | None] = models.CharField(
        max_length=255, null=True, blank=True
    )
    mode: models.CharField[str | None, str | None] = models.CharField(
        max_length=255, null=True, blank=True
    )
    has_pending_interactions: models.BooleanField[bool, bool] = models.BooleanField(default=False)
    pinned_at: models.DateTimeField[datetime | None, datetime | None] = models.DateTimeField(
        null=True, blank=True
    )
    archived_at: models.DateTimeField[datetime | None, datetime | None] = models.DateTimeField(
        null=True, blank=True
    )
    snoozed_until: models.DateTimeField[datetime | None, datetime | None] = models.DateTimeField(
        null=True, blank=True
    )
    retention_exempt: models.BooleanField[bool, bool] = models.BooleanField(default=False)
    latest_activity_at: models.DateTimeField[datetime | None, datetime | None] = (
        models.DateTimeField(null=True, blank=True)
    )
    # Private worker ownership / fencing (never copied into aggregate JSON).
    runtime_worker_id: models.CharField[str | None, str | None] = models.CharField(
        max_length=255, null=True, blank=True
    )
    runtime_lease_expires_at: models.DateTimeField[datetime | None, datetime | None] = (
        models.DateTimeField(null=True, blank=True)
    )
    runtime_fence: models.PositiveBigIntegerField[int, int] = models.PositiveBigIntegerField(
        default=0
    )
    state: models.JSONField[dict[str, object], dict[str, object]] = models.JSONField()

    class Meta:
        db_table = "talktoharnesses_conversation"
        indexes = [
            models.Index(
                fields=["owner_id", "-updated_at", "-conversation_id"],
                name="tth_conv_list_idx",
            ),
            models.Index(
                fields=["owner_id", "deleted_at"],
                name="tth_conv_owner_del_idx",
            ),
            models.Index(
                fields=["status", "runtime_lease_expires_at"],
                name="tth_conv_recovery_scan_idx",
            ),
            # Every worker heartbeat renews, and every shutdown releases, the
            # leases of one worker's conversations, in conversation order.
            models.Index(
                fields=["runtime_worker_id", "conversation_id"],
                name="tth_conv_worker_idx",
            ),
            models.Index(
                fields=["runtime_lease_expires_at"],
                name="tth_conv_lease_exp_idx",
            ),
            models.Index(
                fields=["deleted_at", "owner_id"],
                name="tth_conv_del_owner_idx",
            ),
        ]


class HarnessRecord(models.Model):
    harness_id: models.UUIDField[UUID, UUID] = models.UUIDField(primary_key=True, editable=False)
    owner_id: models.CharField[str, str] = models.CharField(max_length=255, db_index=True)
    name: models.CharField[str, str] = models.CharField(max_length=255)
    kind: models.CharField[str, str] = models.CharField(max_length=32)
    configuration: models.JSONField[dict[str, object], dict[str, object]] = models.JSONField()
    created_at: models.DateTimeField[datetime, datetime] = models.DateTimeField()
    last_probe: models.JSONField[dict[str, object] | None, dict[str, object] | None] = (
        models.JSONField(null=True, blank=True)
    )
    last_probed_at: models.DateTimeField[datetime | None, datetime | None] = models.DateTimeField(
        null=True, blank=True
    )

    class Meta:
        db_table = "talktoharnesses_harness"
        indexes = [
            models.Index(
                fields=["owner_id", "-created_at", "-harness_id"],
                name="tth_harness_list_idx",
            ),
            models.Index(
                fields=["last_probed_at"],
                name="tth_harness_probed_idx",
            ),
        ]


class TurnRecord(models.Model):
    turn_id: models.UUIDField[UUID, UUID] = models.UUIDField(primary_key=True, editable=False)
    conversation: models.ForeignKey[ConversationAggregate, ConversationAggregate] = (
        models.ForeignKey(ConversationAggregate, on_delete=models.CASCADE)
    )
    status: models.CharField[str, str] = models.CharField(max_length=32)
    user_message_id: models.UUIDField[UUID | None, UUID | None] = models.UUIDField(
        null=True, blank=True
    )
    command_id: models.UUIDField[UUID | None, UUID | None] = models.UUIDField(null=True, blank=True)
    terminal_reason: models.TextField[str | None, str | None] = models.TextField(
        null=True, blank=True
    )
    created_at: models.DateTimeField[datetime, datetime] = models.DateTimeField()
    started_at: models.DateTimeField[datetime | None, datetime | None] = models.DateTimeField(
        null=True, blank=True
    )
    completed_at: models.DateTimeField[datetime | None, datetime | None] = models.DateTimeField(
        null=True, blank=True
    )
    # Stable canonical order within a conversation (monotonic insert counter).
    order_index: models.PositiveBigIntegerField[int, int] = models.PositiveBigIntegerField()
    # A turn the conversation began with rather than ran: copied in by an
    # import or a fork. It is history the conversation shows and hands off,
    # not a run of its own, so turn summaries and usage counts leave it out.
    # False for the turns imported before the column existed.
    copied: models.BooleanField[bool, bool] = models.BooleanField(default=False)

    class Meta:
        db_table = "talktoharnesses_turn"
        indexes = [
            models.Index(
                fields=["conversation", "-order_index", "-turn_id"],
                name="tth_turn_page_idx",
            ),
            models.Index(
                fields=["conversation", "copied", "-created_at", "-turn_id"],
                name="tth_turn_summary_idx",
            ),
            models.Index(
                fields=["conversation", "status", "completed_at"],
                name="tth_turn_retention_idx",
            ),
        ]


class MessageRecord(models.Model):
    message_id: models.UUIDField[UUID, UUID] = models.UUIDField(primary_key=True, editable=False)
    conversation: models.ForeignKey[ConversationAggregate, ConversationAggregate] = (
        models.ForeignKey(ConversationAggregate, on_delete=models.CASCADE)
    )
    turn: models.ForeignKey[TurnRecord, TurnRecord] = models.ForeignKey(
        TurnRecord, on_delete=models.CASCADE
    )
    role: models.CharField[str, str] = models.CharField(max_length=16)
    text: models.TextField[str, str] = models.TextField(default="")
    sequence: models.PositiveIntegerField[int, int] = models.PositiveIntegerField(default=0)
    interrupted: models.BooleanField[bool, bool] = models.BooleanField(default=False)
    completed: models.BooleanField[bool, bool] = models.BooleanField(default=False)
    created_at: models.DateTimeField[datetime, datetime] = models.DateTimeField()
    # Conversation-wide canonical order (message.sequence is chunk order within
    # the message, not conversation order). Populated from the first canonical
    # event that created the message; default eases the additive migration.
    order_index: models.PositiveBigIntegerField[int, int] = models.PositiveBigIntegerField(
        default=0
    )

    class Meta:
        db_table = "talktoharnesses_message"
        indexes = [
            models.Index(
                fields=["conversation", "created_at", "message_id"],
                name="tth_message_page_idx",
            ),
            models.Index(
                fields=["conversation", "-order_index", "-message_id"],
                name="tth_message_order_idx",
            ),
            models.Index(fields=["turn", "sequence"], name="tth_message_turn_idx"),
        ]


class ReasoningRecord(models.Model):
    reasoning_id: models.UUIDField[UUID, UUID] = models.UUIDField(primary_key=True, editable=False)
    conversation: models.ForeignKey[ConversationAggregate, ConversationAggregate] = (
        models.ForeignKey(ConversationAggregate, on_delete=models.CASCADE)
    )
    turn: models.ForeignKey[TurnRecord, TurnRecord] = models.ForeignKey(
        TurnRecord, on_delete=models.CASCADE
    )
    text: models.TextField[str, str] = models.TextField(default="")
    completed: models.BooleanField[bool, bool] = models.BooleanField(default=False)

    class Meta:
        db_table = "talktoharnesses_reasoning"


class PlanRecord(models.Model):
    plan_id: models.UUIDField[UUID, UUID] = models.UUIDField(primary_key=True, editable=False)
    conversation: models.ForeignKey[ConversationAggregate, ConversationAggregate] = (
        models.ForeignKey(ConversationAggregate, on_delete=models.CASCADE)
    )
    turn: models.ForeignKey[TurnRecord, TurnRecord] = models.ForeignKey(
        TurnRecord, on_delete=models.CASCADE
    )
    items: models.JSONField[list[object], list[object]] = models.JSONField(default=list)
    order_index: models.PositiveBigIntegerField[int, int] = models.PositiveBigIntegerField()

    class Meta:
        db_table = "talktoharnesses_plan"
        indexes = [
            models.Index(
                fields=["conversation", "-order_index", "-plan_id"],
                name="tth_plan_page_idx",
            ),
        ]


class ToolRecord(models.Model):
    tool_id: models.UUIDField[UUID, UUID] = models.UUIDField(primary_key=True, editable=False)
    conversation: models.ForeignKey[ConversationAggregate, ConversationAggregate] = (
        models.ForeignKey(ConversationAggregate, on_delete=models.CASCADE)
    )
    turn: models.ForeignKey[TurnRecord, TurnRecord] = models.ForeignKey(
        TurnRecord, on_delete=models.CASCADE
    )
    tool_name: models.CharField[str, str] = models.CharField(max_length=255)
    arguments: models.JSONField[dict[str, object], dict[str, object]] = models.JSONField(
        default=dict
    )
    outcome: models.CharField[str, str] = models.CharField(max_length=32, default="unknown")
    exit_status: models.IntegerField[int | None, int | None] = models.IntegerField(
        null=True, blank=True
    )
    paths: models.JSONField[list[str], list[str]] = models.JSONField(default=list)
    output_tail: models.TextField[str, str] = models.TextField(default="")
    full_output: models.TextField[str | None, str | None] = models.TextField(null=True, blank=True)
    order_index: models.PositiveBigIntegerField[int, int] = models.PositiveBigIntegerField()

    class Meta:
        db_table = "talktoharnesses_tool"
        indexes = [
            models.Index(
                fields=["conversation", "-order_index", "-tool_id"],
                name="tth_tool_page_idx",
            ),
        ]


class UsageRecordRow(models.Model):
    """Per-turn usage projection row (distinct from domain UsageRecord)."""

    turn: models.OneToOneField[TurnRecord, TurnRecord] = models.OneToOneField(
        TurnRecord, on_delete=models.CASCADE, primary_key=True
    )
    conversation: models.ForeignKey[ConversationAggregate, ConversationAggregate] = (
        models.ForeignKey(ConversationAggregate, on_delete=models.CASCADE)
    )
    input_tokens: models.BigIntegerField[int | None, int | None] = models.BigIntegerField(
        null=True, blank=True
    )
    output_tokens: models.BigIntegerField[int | None, int | None] = models.BigIntegerField(
        null=True, blank=True
    )
    total_tokens: models.BigIntegerField[int | None, int | None] = models.BigIntegerField(
        null=True, blank=True
    )
    cached_input_tokens: models.BigIntegerField[int | None, int | None] = models.BigIntegerField(
        null=True, blank=True
    )
    cost: models.CharField[str | None, str | None] = models.CharField(
        max_length=64, null=True, blank=True
    )
    currency: models.CharField[str | None, str | None] = models.CharField(
        max_length=8, null=True, blank=True
    )

    class Meta:
        db_table = "talktoharnesses_usage"


class ActivityRecord(models.Model):
    activity_id: models.UUIDField[UUID, UUID] = models.UUIDField(primary_key=True, editable=False)
    conversation: models.ForeignKey[ConversationAggregate, ConversationAggregate] = (
        models.ForeignKey(ConversationAggregate, on_delete=models.CASCADE)
    )
    parent_turn_id: models.UUIDField[UUID, UUID] = models.UUIDField()
    parent_activity_id: models.UUIDField[UUID | None, UUID | None] = models.UUIDField(
        null=True, blank=True
    )
    status: models.CharField[str, str] = models.CharField(max_length=32)
    title: models.CharField[str | None, str | None] = models.CharField(
        max_length=512, null=True, blank=True
    )
    summary: models.TextField[str | None, str | None] = models.TextField(null=True, blank=True)
    created_at: models.DateTimeField[datetime, datetime] = models.DateTimeField()
    completed_at: models.DateTimeField[datetime | None, datetime | None] = models.DateTimeField(
        null=True, blank=True
    )

    class Meta:
        db_table = "talktoharnesses_activity"
        indexes = [
            models.Index(
                fields=["conversation", "created_at", "activity_id"],
                name="tth_activity_page_idx",
            ),
            models.Index(
                fields=["conversation", "parent_turn_id"],
                name="tth_activity_turn_idx",
            ),
            models.Index(
                fields=["conversation", "status"],
                name="tth_activity_status_idx",
            ),
        ]


class InteractionRecord(models.Model):
    interaction_id: models.UUIDField[UUID, UUID] = models.UUIDField(
        primary_key=True, editable=False
    )
    conversation: models.ForeignKey[ConversationAggregate, ConversationAggregate] = (
        models.ForeignKey(ConversationAggregate, on_delete=models.CASCADE)
    )
    turn_id: models.UUIDField[UUID, UUID] = models.UUIDField()
    kind: models.CharField[str, str] = models.CharField(max_length=32)
    status: models.CharField[str, str] = models.CharField(max_length=32)
    request: models.JSONField[dict[str, object], dict[str, object]] = models.JSONField()
    draft: models.JSONField[dict[str, object] | None, dict[str, object] | None] = models.JSONField(
        null=True, blank=True
    )
    created_at: models.DateTimeField[datetime, datetime] = models.DateTimeField()
    # Private broker metadata (never exposed on public projections / SSE).
    provider_correlation: models.JSONField[dict[str, object] | None, dict[str, object] | None] = (
        models.JSONField(null=True, blank=True)
    )
    request_event_sequence: models.PositiveBigIntegerField[int | None, int | None] = (
        models.PositiveBigIntegerField(null=True, blank=True)
    )
    policy_evaluated_at: models.DateTimeField[datetime | None, datetime | None] = (
        models.DateTimeField(null=True, blank=True)
    )

    class Meta:
        db_table = "talktoharnesses_interaction"
        indexes = [
            models.Index(
                fields=["conversation", "created_at", "interaction_id"],
                name="tth_interaction_page_idx",
            ),
            models.Index(
                fields=["conversation", "status", "created_at", "interaction_id"],
                name="tth_interaction_status_idx",
            ),
            models.Index(
                fields=["conversation", "turn_id"],
                name="tth_interaction_turn_idx",
            ),
            models.Index(
                fields=["status", "policy_evaluated_at"],
                name="tth_interaction_policy_idx",
            ),
        ]


class ConversationBindingRecord(models.Model):
    """Private relational binding history (not a public model).

    Mirrors ``domain.models.ConversationHarnessBinding``. The aggregate's
    ``conversation.current_binding_id`` and active in-JSON binding remain the
    domain source used by transitions; these rows provide the transactional
    history and deletion/query integrity switching needs (one active binding
    per conversation, atomic replacement, closing the previous binding).
    """

    binding_id: models.UUIDField[UUID, UUID] = models.UUIDField(primary_key=True, editable=False)
    conversation: models.ForeignKey[ConversationAggregate, ConversationAggregate] = (
        models.ForeignKey(ConversationAggregate, on_delete=models.CASCADE)
    )
    kind: models.CharField[str, str] = models.CharField(max_length=32)
    configuration: models.JSONField[dict[str, object], dict[str, object]] = models.JSONField()
    harness_instance_id: models.UUIDField[UUID | None, UUID | None] = models.UUIDField(
        null=True, blank=True
    )
    native_session_id: models.CharField[str | None, str | None] = models.CharField(
        max_length=255, null=True, blank=True
    )
    session_model: models.CharField[str | None, str | None] = models.CharField(
        max_length=255, null=True, blank=True
    )
    launch_snapshot: models.JSONField[dict[str, object] | None, dict[str, object] | None] = (
        models.JSONField(null=True, blank=True)
    )
    requires_session_recreation: models.BooleanField[bool, bool] = models.BooleanField(
        default=False
    )
    is_active: models.BooleanField[bool, bool] = models.BooleanField(default=True)
    created_at: models.DateTimeField[datetime, datetime] = models.DateTimeField()
    closed_at: models.DateTimeField[datetime | None, datetime | None] = models.DateTimeField(
        null=True, blank=True
    )

    class Meta:
        db_table = "talktoharnesses_binding"
        constraints = [
            models.UniqueConstraint(
                fields=("conversation",),
                condition=models.Q(is_active=True),
                name="tth_one_active_binding",
            )
        ]
        indexes = [
            models.Index(
                fields=["conversation", "-created_at"],
                name="tth_binding_history_idx",
            ),
            models.Index(
                fields=["harness_instance_id", "is_active"],
                name="tth_binding_harness_idx",
            ),
        ]


class SearchDocument(models.Model):
    """Sanitized derived search fields used by portable FTS search.

    ``normalized_text`` is the complete normalized document indexed by
    PostgreSQL ``tsvector``/GIN and SQLite FTS5. ``search_title`` /
    ``search_body`` feed the fixed integer rank formula; ``snippet_text`` is
    redacted display text for plain-text snippets (see ``docs/phase11.md``).
    """

    conversation: models.OneToOneField[ConversationAggregate, ConversationAggregate] = (
        models.OneToOneField(
            ConversationAggregate, on_delete=models.CASCADE, primary_key=True, related_name="search"
        )
    )
    owner_id: models.CharField[str, str] = models.CharField(max_length=255, db_index=True)
    normalized_text: models.TextField[str, str] = models.TextField(default="")
    search_title: models.TextField[str, str] = models.TextField(default="")
    search_body: models.TextField[str, str] = models.TextField(default="")
    snippet_text: models.TextField[str, str] = models.TextField(default="")
    updated_at: models.DateTimeField[datetime, datetime] = models.DateTimeField()

    class Meta:
        db_table = "talktoharnesses_search_document"


class RetentionPolicyRecord(models.Model):
    """Owner-scoped retention month count. Absence means the six-month default."""

    owner_id: models.CharField[str, str] = models.CharField(
        max_length=255, primary_key=True, editable=False
    )
    months: models.PositiveSmallIntegerField[int, int] = models.PositiveSmallIntegerField()
    updated_at: models.DateTimeField[datetime, datetime] = models.DateTimeField()

    class Meta:
        db_table = "talktoharnesses_retention_policy"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(months__gte=1) & models.Q(months__lte=120),
                name="tth_retention_months_range",
            ),
        ]


class SandboxPolicyRecord(models.Model):
    id: models.UUIDField[UUID, UUID] = models.UUIDField(primary_key=True)
    owner_id: models.CharField[str, str] = models.CharField(max_length=255)
    latest_revision: models.PositiveIntegerField[int, int] = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = "talktoharnesses_sandbox_policy"


class SandboxPolicyRevisionRecord(models.Model):
    policy: models.ForeignKey[SandboxPolicyRecord, SandboxPolicyRecord] = models.ForeignKey(
        SandboxPolicyRecord, on_delete=models.PROTECT
    )
    revision: models.PositiveIntegerField[int, int] = models.PositiveIntegerField()
    rules = models.JSONField()
    repository_directory: models.CharField[str | None, str | None] = models.CharField(
        max_length=4096, null=True
    )
    created_at: models.DateTimeField[datetime, datetime] = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "talktoharnesses_sandbox_policy_revision"
        constraints = [
            models.UniqueConstraint(
                fields=("policy", "revision"), name="tth_policy_revision_unique"
            )
        ]


class SandboxRecord(models.Model):
    """One Docker split sandbox the proxy has spawned and tracks."""

    scope: models.CharField[str, str] = models.CharField(
        max_length=128, primary_key=True, editable=False
    )
    kind: models.CharField[str, str] = models.CharField(max_length=32)
    container_name: models.CharField[str, str] = models.CharField(max_length=128)
    image: models.CharField[str, str] = models.CharField(max_length=255)
    host_port: models.PositiveIntegerField[int, int] = models.PositiveIntegerField()
    base_url: models.CharField[str, str] = models.CharField(max_length=255)
    # Loopback-only trust domain: the token guards 127.0.0.1 traffic between
    # proxy and container and is stored in the clear.
    split_token: models.CharField[str, str] = models.CharField(max_length=128)
    status: models.CharField[str, str] = models.CharField(max_length=16, default="preparing")
    created_at: models.DateTimeField[datetime, datetime] = models.DateTimeField()
    updated_at: models.DateTimeField[datetime, datetime] = models.DateTimeField()
    last_ready_at: models.DateTimeField[datetime | None, datetime | None] = models.DateTimeField(
        null=True, blank=True
    )

    class Meta:
        db_table = "talktoharnesses_sandbox"


class ApiToken(models.Model):
    """One active HS256 bearer token per Django user (stores sha256(jti) only)."""

    user: models.OneToOneField[Any, Any] = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="talktoharnesses_api_token",
    )
    jti_digest: models.CharField[str, str] = models.CharField(max_length=64, unique=True)
    issued_at: models.DateTimeField[datetime, datetime] = models.DateTimeField()
    expires_at: models.DateTimeField[datetime, datetime] = models.DateTimeField()

    class Meta:
        db_table = "talktoharnesses_api_token"
        # An API user's own rights live with its token. Provider credentials
        # are installation-wide, so signing a kind in or out is one of them
        # (application.provider_logins.MANAGE_PROVIDER_LOGINS).
        permissions = [
            (
                "manage_provider_logins",
                "Can sign harness kinds in to and out of their providers",
            )
        ]


class RuntimeProcess(models.Model):
    process_id: models.UUIDField[UUID, UUID] = models.UUIDField(primary_key=True, editable=False)
    conversation: models.ForeignKey[ConversationAggregate, ConversationAggregate] = (
        models.ForeignKey(ConversationAggregate, on_delete=models.CASCADE)
    )
    binding_id: models.UUIDField[UUID | None, UUID | None] = models.UUIDField(null=True, blank=True)
    status: models.CharField[str, str] = models.CharField(max_length=16)
    pid: models.BigIntegerField[int | None, int | None] = models.BigIntegerField(
        null=True, blank=True
    )
    started_at: models.DateTimeField[datetime | None, datetime | None] = models.DateTimeField(
        null=True, blank=True
    )
    exited_at: models.DateTimeField[datetime | None, datetime | None] = models.DateTimeField(
        null=True, blank=True
    )
    orphaned_at: models.DateTimeField[datetime | None, datetime | None] = models.DateTimeField(
        null=True, blank=True
    )
    exit_code: models.IntegerField[int | None, int | None] = models.IntegerField(
        null=True, blank=True
    )
    redacted_stderr_tail: models.TextField[str, str] = models.TextField(default="")

    class Meta:
        db_table = "talktoharnesses_process"
        indexes = [
            models.Index(
                fields=["conversation", "status"],
                name="tth_process_status_idx",
            ),
        ]


class LaunchHistory(models.Model):
    process: models.OneToOneField[RuntimeProcess, RuntimeProcess] = models.OneToOneField(
        RuntimeProcess, on_delete=models.CASCADE, primary_key=True
    )
    conversation: models.ForeignKey[ConversationAggregate, ConversationAggregate] = (
        models.ForeignKey(ConversationAggregate, on_delete=models.CASCADE)
    )
    launch: models.JSONField[dict[str, object], dict[str, object]] = models.JSONField()
    created_at: models.DateTimeField[datetime, datetime] = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "talktoharnesses_launch_history"


class ConversationEventRecord(models.Model):
    event_id: models.UUIDField[UUID, UUID] = models.UUIDField(primary_key=True, editable=False)
    conversation: models.ForeignKey[ConversationAggregate, ConversationAggregate] = (
        models.ForeignKey(ConversationAggregate, on_delete=models.CASCADE)
    )
    sequence: models.PositiveBigIntegerField[int, int] = models.PositiveBigIntegerField()
    timestamp: models.DateTimeField[datetime, datetime] = models.DateTimeField()
    type: models.CharField[str, str] = models.CharField(max_length=64)
    payload: models.JSONField[dict[str, object], dict[str, object]] = models.JSONField()
    # Nullable: resolved from the validated event payload during backfill;
    # interaction- and activity-only events resolve through their projection
    # rows. Used for turn-owned retention deletion, not for replay ordering.
    turn_id: models.UUIDField[UUID | None, UUID | None] = models.UUIDField(
        null=True, blank=True, db_index=True
    )

    class Meta:
        db_table = "talktoharnesses_event"
        constraints = [
            models.UniqueConstraint(
                fields=("conversation", "sequence"),
                name="talktoharnesses_unique_event_sequence",
            )
        ]
        ordering = ("conversation_id", "sequence")


class CommandRecord(models.Model):
    command_id: models.UUIDField[UUID, UUID] = models.UUIDField(primary_key=True, editable=False)
    conversation: models.ForeignKey[ConversationAggregate, ConversationAggregate] = (
        models.ForeignKey(ConversationAggregate, on_delete=models.CASCADE)
    )
    conversation_id: UUID
    idempotency_key: models.CharField[str, str] = models.CharField(max_length=255)
    status: models.CharField[str, str] = models.CharField(max_length=32)
    worker_id: models.CharField[str | None, str | None] = models.CharField(
        max_length=255, null=True, blank=True
    )
    lease_expires_at: models.DateTimeField[datetime | None, datetime | None] = models.DateTimeField(
        null=True, blank=True
    )
    delivery_started_at: models.DateTimeField[datetime | None, datetime | None] = (
        models.DateTimeField(null=True, blank=True)
    )
    data: models.JSONField[dict[str, object], dict[str, object]] = models.JSONField()
    # Nullable: resolved from the validated command payload during backfill.
    # Used for turn-owned retention deletion (including coalesced commands).
    target_turn_id: models.UUIDField[UUID | None, UUID | None] = models.UUIDField(
        null=True, blank=True, db_index=True
    )
    recovery_attempt: models.ForeignKey[
        RecoveryAttemptRecord | None, RecoveryAttemptRecord | None
    ] = models.ForeignKey(
        "RecoveryAttemptRecord",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="commands",
    )

    class Meta:
        db_table = "talktoharnesses_command"
        constraints = [
            models.UniqueConstraint(
                fields=("conversation", "idempotency_key"),
                name="talktoharnesses_unique_command_key",
            )
        ]
        indexes = [
            # The claim poll seeks its few accepted and claimed rows here
            # instead of scanning every command ever accepted. Not a partial
            # index: SQLite only matches a partial index's condition against
            # literal values, and Django binds them as parameters.
            models.Index(fields=["status", "command_id"], name="tth_command_claim_idx"),
            models.Index(
                fields=["conversation", "status", "lease_expires_at"],
                name="tth_command_conv_status_idx",
            ),
        ]


class WorkerLeaseRecord(models.Model):
    """Process-wide worker lease slot (SQLite singleton or per-worker on PG)."""

    slot: models.CharField[str, str] = models.CharField(max_length=255, primary_key=True)
    worker_id: models.CharField[str, str] = models.CharField(max_length=255)
    started_at: models.DateTimeField[datetime, datetime] = models.DateTimeField()
    heartbeat_at: models.DateTimeField[datetime, datetime] = models.DateTimeField()
    expires_at: models.DateTimeField[datetime, datetime] = models.DateTimeField()
    draining: models.BooleanField[bool, bool] = models.BooleanField(default=False)

    class Meta:
        db_table = "talktoharnesses_worker_lease"


class RecoveryAttemptRecord(models.Model):
    """Append-only recovery attempt with fixed codes (no free-text diagnostics)."""

    attempt_id: models.UUIDField[UUID, UUID] = models.UUIDField(primary_key=True, editable=False)
    conversation: models.ForeignKey[ConversationAggregate, ConversationAggregate] = (
        models.ForeignKey(ConversationAggregate, on_delete=models.CASCADE)
    )
    conversation_id: UUID
    binding_id: models.UUIDField[UUID, UUID] = models.UUIDField()
    command_id: models.UUIDField[UUID | None, UUID | None] = models.UUIDField(null=True, blank=True)
    turn_id: models.UUIDField[UUID | None, UUID | None] = models.UUIDField(null=True, blank=True)
    worker_id: models.CharField[str, str] = models.CharField(max_length=255)
    fence: models.PositiveBigIntegerField[int, int] = models.PositiveBigIntegerField()
    trigger: models.CharField[str, str] = models.CharField(max_length=32)
    observed_delivery_phase: models.CharField[str, str] = models.CharField(max_length=32)
    action: models.CharField[str, str] = models.CharField(max_length=32)
    result: models.CharField[str | None, str | None] = models.CharField(
        max_length=32, null=True, blank=True
    )
    reason_code: models.CharField[str, str] = models.CharField(max_length=64)
    started_at: models.DateTimeField[datetime, datetime] = models.DateTimeField()
    completed_at: models.DateTimeField[datetime | None, datetime | None] = models.DateTimeField(
        null=True, blank=True
    )

    class Meta:
        db_table = "talktoharnesses_recovery_attempt"
        indexes = [
            models.Index(
                fields=["conversation", "-started_at"],
                name="tth_recovery_conv_started_idx",
            ),
        ]


class InteractionAnswerRecord(models.Model):
    interaction_id: models.UUIDField[UUID, UUID] = models.UUIDField(
        primary_key=True, editable=False
    )
    conversation: models.ForeignKey[ConversationAggregate | None, ConversationAggregate | None] = (
        models.ForeignKey(
            ConversationAggregate,
            on_delete=models.CASCADE,
            null=True,
            blank=True,
            related_name="interaction_answers",
        )
    )
    data: models.JSONField[dict[str, object], dict[str, object]] = models.JSONField()
    submitted_at: models.DateTimeField[datetime | None, datetime | None] = models.DateTimeField(
        null=True, blank=True
    )
    command: models.OneToOneField[CommandRecord | None, CommandRecord | None] = (
        models.OneToOneField(
            "CommandRecord",
            on_delete=models.SET_NULL,
            null=True,
            blank=True,
            related_name="interaction_answer",
        )
    )
    resolution_event_sequence: models.PositiveBigIntegerField[int | None, int | None] = (
        models.PositiveBigIntegerField(null=True, blank=True)
    )
    released_at: models.DateTimeField[datetime | None, datetime | None] = models.DateTimeField(
        null=True, blank=True
    )
    answer_command_suppressed: models.BooleanField[bool, bool] = models.BooleanField(default=False)

    class Meta:
        db_table = "talktoharnesses_interaction_answer"
        indexes = [
            models.Index(
                fields=["released_at"],
                name="tth_answer_released_idx",
            ),
        ]


class ApprovalRuleRecord(models.Model):
    rule_id: models.UUIDField[UUID, UUID] = models.UUIDField(primary_key=True, editable=False)
    principal_id: models.CharField[str, str] = models.CharField(max_length=255)
    decision: models.CharField[str, str] = models.CharField(max_length=16)
    scope_kind: models.CharField[str, str] = models.CharField(max_length=32)
    scope: models.JSONField[dict[str, object], dict[str, object]] = models.JSONField()
    matcher_kind: models.CharField[str, str] = models.CharField(max_length=32)
    matcher: models.JSONField[dict[str, object], dict[str, object]] = models.JSONField()
    created_at: models.DateTimeField[datetime, datetime] = models.DateTimeField()
    updated_at: models.DateTimeField[datetime, datetime] = models.DateTimeField()

    class Meta:
        db_table = "talktoharnesses_approval_rule"
        indexes = [
            models.Index(
                fields=["principal_id", "scope_kind"],
                name="tth_rule_principal_scope_idx",
            ),
            models.Index(
                fields=["principal_id", "-created_at", "-rule_id"],
                name="tth_rule_page_idx",
            ),
        ]


class InteractionAuditRecord(models.Model):
    audit_id: models.UUIDField[UUID, UUID] = models.UUIDField(primary_key=True, editable=False)
    principal_id: models.CharField[str, str] = models.CharField(max_length=255)
    interaction_id: models.UUIDField[UUID, UUID] = models.UUIDField()
    conversation_id: models.UUIDField[UUID, UUID] = models.UUIDField()
    turn_id: models.UUIDField[UUID, UUID] = models.UUIDField()
    kind: models.CharField[str, str] = models.CharField(max_length=32)
    decision: models.CharField[str | None, str | None] = models.CharField(
        max_length=32, null=True, blank=True
    )
    answers: models.JSONField[dict[str, object] | None, dict[str, object] | None] = (
        models.JSONField(null=True, blank=True)
    )
    automatic: models.BooleanField[bool, bool] = models.BooleanField(default=False)
    created_at: models.DateTimeField[datetime, datetime] = models.DateTimeField()
    provider_kind: models.CharField[str | None, str | None] = models.CharField(
        max_length=32, null=True, blank=True
    )
    provider_request_ids: models.JSONField[dict[str, object], dict[str, object]] = models.JSONField(
        default=dict
    )
    deciding_rule: models.ForeignKey[ApprovalRuleRecord | None, ApprovalRuleRecord | None] = (
        models.ForeignKey(
            ApprovalRuleRecord,
            on_delete=models.SET_NULL,
            null=True,
            blank=True,
            related_name="audits",
        )
    )
    deciding_rule_id_copy: models.UUIDField[UUID | None, UUID | None] = models.UUIDField(
        null=True, blank=True
    )
    rule_decision: models.CharField[str | None, str | None] = models.CharField(
        max_length=16, null=True, blank=True
    )
    rule_scope: models.JSONField[dict[str, object] | None, dict[str, object] | None] = (
        models.JSONField(null=True, blank=True)
    )
    rule_matcher: models.JSONField[dict[str, object] | None, dict[str, object] | None] = (
        models.JSONField(null=True, blank=True)
    )
    request_action: models.JSONField[dict[str, object] | None, dict[str, object] | None] = (
        models.JSONField(null=True, blank=True)
    )

    class Meta:
        db_table = "talktoharnesses_interaction_audit"
        indexes = [
            models.Index(
                fields=["principal_id", "-created_at", "-audit_id"],
                name="tth_audit_page_idx",
            ),
            models.Index(
                fields=["interaction_id"],
                name="tth_audit_interaction_idx",
            ),
        ]


# Silence unused typing import for JSONField generics under older type checkers.
_ = Any


class TurnModelCallsRecord(models.Model):
    """Whether a turn's model calls were read from the harness's records.

    Written once the turn has ended (``application/model_calls.py``); a turn
    without a row has no capture.
    """

    turn: models.OneToOneField[TurnRecord, TurnRecord] = models.OneToOneField(
        TurnRecord, on_delete=models.CASCADE, primary_key=True
    )
    conversation: models.ForeignKey[ConversationAggregate, ConversationAggregate] = (
        models.ForeignKey(ConversationAggregate, on_delete=models.CASCADE)
    )
    status: models.CharField[str, str] = models.CharField(max_length=32)
    reason: models.TextField[str | None, str | None] = models.TextField(null=True, blank=True)
    # PromptSectionKind values the harness's records leave out.
    unrecorded: models.JSONField[list[str], list[str]] = models.JSONField(default=list)
    recorded_at: models.DateTimeField[datetime, datetime] = models.DateTimeField()

    class Meta:
        db_table = "talktoharnesses_turn_model_calls"


class ModelCallRecord(models.Model):
    """One model call of a turn: the digests of the sections it sent, in order."""

    conversation: models.ForeignKey[ConversationAggregate, ConversationAggregate] = (
        models.ForeignKey(ConversationAggregate, on_delete=models.CASCADE)
    )
    turn: models.ForeignKey[TurnRecord, TurnRecord] = models.ForeignKey(
        TurnRecord, on_delete=models.CASCADE
    )
    call_index: models.PositiveIntegerField[int, int] = models.PositiveIntegerField()
    response_id: models.CharField[str | None, str | None] = models.CharField(
        max_length=255, null=True, blank=True
    )
    model: models.CharField[str | None, str | None] = models.CharField(
        max_length=255, null=True, blank=True
    )
    sent_at: models.DateTimeField[datetime | None, datetime | None] = models.DateTimeField(
        null=True, blank=True
    )
    completed_at: models.DateTimeField[datetime | None, datetime | None] = models.DateTimeField(
        null=True, blank=True
    )
    input: models.JSONField[list[str], list[str]] = models.JSONField(default=list)
    # ModelCallUsage as JSON; None where the harness recorded none.
    usage: models.JSONField[dict[str, Any] | None, dict[str, Any] | None] = models.JSONField(
        null=True, blank=True
    )

    class Meta:
        db_table = "talktoharnesses_model_call"
        constraints = [
            models.UniqueConstraint(fields=["turn", "call_index"], name="tth_model_call_turn_uniq"),
        ]


class PromptSectionRecord(models.Model):
    """A section some model call of the conversation sent, kept once per
    conversation, with the call that sent it first.

    ``first_turn_id`` is no foreign key: when retention removes that turn,
    the section moves to the first remaining call that sent it, or goes.
    """

    conversation: models.ForeignKey[ConversationAggregate, ConversationAggregate] = (
        models.ForeignKey(ConversationAggregate, on_delete=models.CASCADE)
    )
    digest: models.CharField[str, str] = models.CharField(max_length=64)
    kind: models.CharField[str, str] = models.CharField(max_length=32)
    role: models.CharField[str | None, str | None] = models.CharField(
        max_length=32, null=True, blank=True
    )
    title: models.TextField[str, str] = models.TextField()
    text: models.TextField[str, str] = models.TextField()
    # The text's length, so a turn's calls are served without their text.
    characters: models.PositiveIntegerField[int, int] = models.PositiveIntegerField()
    first_turn_id: models.UUIDField[UUID, UUID] = models.UUIDField()
    # The first turn's order_index, so a capture stored out of order can tell
    # which turn came first.
    first_turn_order: models.PositiveBigIntegerField[int, int] = models.PositiveBigIntegerField()
    first_call_index: models.PositiveIntegerField[int, int] = models.PositiveIntegerField()

    class Meta:
        db_table = "talktoharnesses_prompt_section"
        constraints = [
            models.UniqueConstraint(
                fields=["conversation", "digest"], name="tth_prompt_section_digest_uniq"
            ),
        ]
        indexes = [
            models.Index(
                fields=["conversation", "first_turn_id"],
                name="tth_prompt_section_turn_idx",
            ),
        ]
