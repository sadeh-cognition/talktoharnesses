"""Asynchronous Python facade over persistence, adapters, and durable commands."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable, Collection, Sequence
from datetime import UTC, datetime
from typing import Any, cast
from urllib.parse import urlsplit
from uuid import UUID, uuid4, uuid5

from pydantic import ValidationError
from tth_types.model_calls import ModelCallSections, TurnModelCalls
from tth_types.sandbox import SandboxPolicyRevision, SandboxStatus, SaveSandboxPolicy

from talktoharnesses.application.command_processor import CommandProcessor
from talktoharnesses.application.conflict_retry import retry_on_conflict
from talktoharnesses.application.cursors import check_id_count
from talktoharnesses.application.faults import FaultCallback
from talktoharnesses.application.handoff import (
    HandoffDocument,
    HandoffMessage,
    HandoffTool,
    handoff_sort_key,
    render_handoff,
)
from talktoharnesses.application.interaction_broker import InteractionBroker
from talktoharnesses.application.observability import get_observability
from talktoharnesses.application.persistence import Persistence
from talktoharnesses.application.publisher import CommittedEventPublisher
from talktoharnesses.application.readiness import ProbeAdapterFactory, ReadinessProbeMonitor
from talktoharnesses.application.transcripts import (
    copied_handoff,
    handoff_to_transcript,
    redact_transcript,
    transcript_to_handoff,
)
from talktoharnesses.application.worker_coordinator import WorkerCoordinator
from talktoharnesses.domain.approval_matching import normalize_approval_rule
from talktoharnesses.domain.enums import (
    CommandKind,
    CommandStatus,
    ErrorCode,
    InteractionStatus,
)
from talktoharnesses.domain.errors import DomainError
from talktoharnesses.domain.events import ConversationEvent, TranscriptImportedPayload
from talktoharnesses.domain.models import (
    ActivityProjection,
    ApprovalRule,
    Command,
    CommandProjection,
    ConversationHarnessBinding,
    ConversationRuleScope,
    ConversationSearchHit,
    ConversationShell,
    ConversationSnapshot,
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessInstance,
    HarnessInstanceRuleScope,
    HarnessModeInfo,
    HarnessModelInfo,
    HarnessProbeProjection,
    HarnessProjection,
    InteractionProjection,
    InterruptPayload,
    MessageProjection,
    Page,
    PlanProjection,
    RetentionPolicyProjection,
    RetentionPreviewProjection,
    SubmitTurnPayload,
    SubmitTurnResult,
    SwitchHarnessPayload,
    ToolProjection,
    Turn,
    TurnProjection,
    UserRuleScope,
    VersionAdvisory,
)
from talktoharnesses.domain.transcripts import (
    TranscriptDocument,
    load_transcript_document,
)
from talktoharnesses.domain.transitions import (
    ConversationState,
    TransitionResult,
    append_events,
    apply_steer,
    archive_conversation,
    cancel_queued_prompt,
    conversation_busy,
    edit_queued_prompt,
    new_conversation_state,
    pin_conversation,
    runtime_idle,
    set_retention_exemption,
    snooze_conversation,
    soft_delete_conversation,
    submit_turn,
    switch_in_flight,
    unarchive_conversation,
    unpin_conversation,
    unsnooze_conversation,
)
from talktoharnesses.domain.turn_summaries import (
    MAX_TURN_QUERY_CONVERSATIONS,
    ConversationUsage,
    TurnSummaries,
    TurnSummaryQuery,
)
from talktoharnesses.providers.effort import (
    advertised_model_id,
    validate_effort,
    validate_service_tier,
)
from talktoharnesses.providers.registry import AdapterRegistry, release_probe_adapter
from talktoharnesses.runtime.manager import RuntimeManager
from talktoharnesses.sandbox_policies import SandboxPolicyStore

logger = logging.getLogger(__name__)

# Removes a configuration's sandbox containers, keeping its session volumes;
# False while another runtime still uses them.
SandboxStopper = Callable[[HarnessConfiguration], Awaitable[bool]]
# Reads a configuration's sandbox, or begins preparing it without waiting.
SandboxReader = Callable[[HarnessConfiguration], Awaitable[SandboxStatus]]

# Keyed transcript imports derive their conversation id from owner and key.
_IMPORT_KEY_NAMESPACE = UUID("6f0b1d3e-3c1a-5b8e-9a57-6e2f4c1d8a90")


async def _no_sandbox(configuration: HarnessConfiguration) -> bool:
    """Without a sandbox layer there is nothing to stop."""
    del configuration
    return False


async def _unsandboxed(configuration: HarnessConfiguration) -> SandboxStatus:
    """Without a sandbox layer a harness runs where the proxy does."""
    del configuration
    return SandboxStatus(state="unsandboxed")


def _turn_projection(turn: Turn) -> TurnProjection:
    return TurnProjection(
        id=turn.id,
        conversation_id=turn.conversation_id,
        status=turn.status,
        user_message_id=turn.user_message_id,
        command_id=turn.command_id,
        created_at=turn.created_at,
        started_at=turn.started_at,
        completed_at=turn.completed_at,
        terminal_reason=turn.terminal_reason,
    )


def _adapter_probe_advisory(adapter: object) -> VersionAdvisory | None:
    """Advisory computed by the split against its packaged floor, if any."""
    getter = getattr(adapter, "last_probe_advisory", None)
    if callable(getter):
        advisory = getter()
        if isinstance(advisory, VersionAdvisory):
            return advisory
    return None


class TalkToHarnessesService:
    """Single async facade for owner-scoped harness and conversation operations.

    Constructs and owns :class:`CommandProcessor`. Call :meth:`start` /
    :meth:`stop` explicitly; never from Django ``AppConfig.ready()``.
    """

    def __init__(
        self,
        persistence: Persistence,
        registry: AdapterRegistry,
        publisher: CommittedEventPublisher,
        clock: Callable[[], datetime],
        runtime_manager: RuntimeManager,
        *,
        fault_callback: FaultCallback = None,
        readiness_adapter_factory: ProbeAdapterFactory | None = None,
        sandbox_policies: SandboxPolicyStore | None = None,
        stop_sandbox: SandboxStopper = _no_sandbox,
        sandbox_status: SandboxReader = _unsandboxed,
        prepare_sandbox: SandboxReader = _unsandboxed,
    ) -> None:
        self._sandbox_policies = sandbox_policies
        self._stop_sandbox = stop_sandbox
        self._sandbox_status = sandbox_status
        self._prepare_sandbox = prepare_sandbox
        self._persistence = persistence
        self._registry = registry
        self._publisher = publisher
        self._clock = clock
        self._runtime = runtime_manager
        # Split-computed version advisories from the most recent in-process probe.
        self._probe_advisories: dict[UUID, VersionAdvisory] = {}
        # Keyed transcript imports in flight on this worker, with their waiter count.
        self._import_locks: dict[UUID, tuple[asyncio.Lock, int]] = {}
        # Propagate into a pre-built runtime (production ASGI constructs it first).
        runtime_manager._fault_callback = fault_callback
        self._broker = InteractionBroker(persistence, publisher, clock=clock)
        self._processor = CommandProcessor(
            persistence,
            publisher,
            runtime_manager,
            clock=clock,
            interaction_broker=self._broker,
            lease_seconds=runtime_manager._policy.lease_duration,
            fault_callback=fault_callback,
        )
        self._coordinator = WorkerCoordinator(
            persistence,
            runtime_manager,
            publisher,
            self._processor,
            clock,
            runtime_manager._policy,
            fault_callback=fault_callback,
        )
        self._readiness = ReadinessProbeMonitor(
            persistence, registry, clock, adapter_factory=readiness_adapter_factory
        )
        self._started = False
        self._worker_id: str | None = None

    @property
    def processor(self) -> CommandProcessor:
        """Test/introspection access to the owned command processor."""
        return self._processor

    @property
    def coordinator(self) -> WorkerCoordinator:
        """Test/introspection access to the owned worker coordinator."""
        return self._coordinator

    @property
    def publisher(self) -> CommittedEventPublisher:
        """Committed-event publisher/broker used for SSE live delivery."""
        return self._publisher

    @property
    def started(self) -> bool:
        return self._started

    def readiness_snapshot(self) -> dict[str, bool]:
        """Worker readiness bits for the /ready route (WP5)."""
        snap = dict(self._coordinator.readiness_snapshot())
        snap["probe_fresh"] = self._readiness.is_fresh(self._clock())
        return snap

    async def is_ready(self) -> bool:
        """True when the worker is healthy and a harness probe is fresh."""
        if not self._started:
            return False
        snap = self._coordinator.readiness_snapshot()
        if not snap["ready_for_work"] or snap["draining"]:
            return False
        return await self._readiness.has_fresh_probe(self._clock())

    def _require_worker_ready(self) -> None:
        """Refuse a new command once started while the worker cannot claim it.

        Before :meth:`start`, commands queue for the worker it launches, and
        callers that drive the processor themselves never start the service.
        """
        if self._started:
            self._coordinator.require_ready_for_work()

    async def start(self, worker_id: str) -> None:
        """Start the durable command worker (idempotent)."""
        if self._started:
            return
        try:
            start = getattr(self._publisher, "start", None)
            if callable(start):
                await cast(Awaitable[None], start())
            await self._coordinator.acquire_and_heartbeat(worker_id)
            await self._broker.reconcile_on_startup()
            await self._coordinator.run_initial_recovery()
            await self._readiness.start()
            self._processor.set_claims_enabled(True)
            await self._processor.start(worker_id)
            self._worker_id = worker_id
            self._started = True
        except BaseException:
            deadline = time.monotonic() + self._runtime._policy.shutdown_budget
            await self._shutdown_components(deadline)
            raise

    async def stop(self) -> None:
        """Stop claims, then processor/runtime, then broker resources (idempotent)."""
        deadline = time.monotonic() + self._runtime._policy.shutdown_budget
        await self._shutdown_components(deadline)
        self._started = False
        self._worker_id = None

    async def _shutdown_components(self, deadline: float) -> None:
        await self._run_shutdown_step(
            self._coordinator.begin_shutdown(deadline), deadline, "coordinator_begin"
        )
        await self._run_shutdown_step(self._readiness.shutdown(deadline), deadline, "readiness")
        await self._run_shutdown_step(self._processor.stop(), deadline, "processor")
        await self._run_shutdown_step(
            self._coordinator.begin_shutdown(deadline),
            deadline,
            "coordinator_finalize_commands",
        )
        await self._run_shutdown_step(
            self._runtime.shutdown(deadline=deadline), deadline, "runtime"
        )
        stop = getattr(self._publisher, "stop", None)
        if callable(stop):
            await self._run_shutdown_step(cast(Awaitable[None], stop()), deadline, "publisher")
        await self._run_shutdown_step(
            self._coordinator.finish_shutdown(), deadline, "coordinator_finish"
        )

    @staticmethod
    async def _run_shutdown_step(
        awaitable: Awaitable[None],
        deadline: float,
        component: str,
    ) -> None:
        remaining = max(0.0, deadline - time.monotonic())
        task = asyncio.ensure_future(awaitable)
        try:
            await asyncio.wait_for(task, timeout=remaining)
        except TimeoutError:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
            logger.warning("shutdown_component_incomplete component=%s", component)
        except asyncio.CancelledError:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
            raise
        except Exception:
            logger.warning("shutdown_component_failed component=%s", component)

    # ------------------------------------------------------------------
    # Harnesses
    # ------------------------------------------------------------------

    def _policy_store(self) -> SandboxPolicyStore:
        if self._sandbox_policies is None:
            raise DomainError(ErrorCode.INVALID_STATE, "Sandbox policy storage is not configured.")
        return self._sandbox_policies

    async def get_sandbox_policy(
        self, owner_id: str, policy_id: UUID, revision: int | None = None
    ) -> SandboxPolicyRevision:
        return await self._policy_store().get(owner_id, policy_id, revision)

    async def save_sandbox_policy(
        self, owner_id: str, policy_id: UUID, request: SaveSandboxPolicy
    ) -> SandboxPolicyRevision:
        return await self._policy_store().save(owner_id, policy_id, request)

    async def _sandbox_configuration(
        self, owner_id: str, configuration: HarnessConfiguration, *, latest: bool = False
    ) -> HarnessConfiguration:
        # Library embeddings without managed Docker sandboxes retain their own
        # adapter contract. The production composition always supplies a store.
        if self._sandbox_policies is None:
            if configuration.isolation_key is not None:
                # Without policy sandboxes every harness of a kind shares one
                # endpoint, so the key would isolate nothing.
                raise DomainError(ErrorCode.INVALID_STATE, "Sandbox isolation is not configured.")
            return configuration
        ref = configuration.sandbox_policy
        if ref is None:
            raise DomainError(ErrorCode.SANDBOX_POLICY_REQUIRED, "Select a sandbox policy.")
        revision = await self._sandbox_policies.get(
            owner_id, ref.id, None if latest else ref.revision
        )
        if configuration.kind not in revision.policy.providers:
            raise DomainError(ErrorCode.SANDBOX_POLICY_DENIED, "Provider is not permitted.")
        # Header credentials stay on the host: the sandbox receives a gateway
        # URL that the host relay maps back to this server and its headers.
        # The relay appends the agent's path and query to the stored URL, so
        # URLs carrying their own credentials or query are refused.
        if any(
            urlsplit(server.url).username or urlsplit(server.url).query
            for server in configuration.mcp_servers
        ):
            raise DomainError(
                ErrorCode.SANDBOX_POLICY_DENIED,
                "MCP credentials in URLs are not supported; send them as headers.",
            )
        return configuration.model_copy(update={"sandbox_policy": revision.ref})

    async def create_harness(
        self,
        owner_id: str,
        *,
        name: str,
        configuration: HarnessConfiguration,
        harness_id: UUID | None = None,
    ) -> HarnessProjection:
        # An empty mode or tier means the default one, which is stored as none.
        if configuration.mode == "" or configuration.service_tier == "":
            configuration = configuration.model_copy(
                update={
                    "mode": configuration.mode or None,
                    "service_tier": configuration.service_tier or None,
                }
            )
        configuration = await self._sandbox_configuration(owner_id, configuration)
        now = self._clock()
        instance = HarnessInstance(
            id=harness_id or uuid4(),
            owner_id=owner_id,
            name=name,
            kind=configuration.kind,
            configuration=configuration,
            created_at=now,
        )
        return await self._persistence.create_harness(instance)

    async def list_harnesses(
        self,
        owner_id: str,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[HarnessProjection]:
        return await self._persistence.list_harnesses(owner_id, cursor=cursor, limit=limit)

    async def get_harness(self, owner_id: str, harness_id: UUID) -> HarnessProjection:
        return await self._persistence.get_harness(harness_id, owner_id)

    async def delete_harness(self, owner_id: str, harness_id: UUID) -> None:
        await self._persistence.delete_harness(harness_id, owner_id)

    async def probe_harness(self, owner_id: str, harness_id: UUID) -> HarnessProbeProjection:
        harness = await self._persistence.get_harness(harness_id, owner_id)
        configuration = await self._sandbox_configuration(owner_id, harness.configuration)
        adapter = self._registry.create(harness.kind)
        try:
            capabilities = await adapter.probe(configuration)
        except DomainError:
            raise
        except Exception as exc:
            raise DomainError(
                ErrorCode.PROVIDER_INCOMPATIBLE,
                "harness probe failed",
                details={"harness_id": str(harness_id)},
            ) from exc
        finally:
            await release_probe_adapter(adapter)
        probed_at = self._clock()
        projection = await self._persistence.save_harness_probe(
            harness_id,
            owner_id,
            capabilities,
            probed_at=probed_at,
        )
        self._readiness.notify_success(probed_at, harness_id)
        advisory = _adapter_probe_advisory(adapter)
        if advisory is not None:
            self._probe_advisories[harness_id] = advisory
            projection = projection.model_copy(update={"version_advisory": advisory})
        return projection

    async def get_harness_sandbox(self, owner_id: str, harness_id: UUID) -> SandboxStatus:
        """The harness's sandbox as this process sees it (:class:`SandboxStatus`)."""
        harness = await self._persistence.get_harness(harness_id, owner_id)
        return await self._sandbox_status(
            await self._sandbox_configuration(owner_id, harness.configuration)
        )

    async def prepare_harness_sandbox(self, owner_id: str, harness_id: UUID) -> SandboxStatus:
        """Begin preparing the harness's sandbox without waiting for it, so a
        client need not hold a request open through an image build; a probe or
        a turn meanwhile waits for the same preparation."""
        harness = await self._persistence.get_harness(harness_id, owner_id)
        return await self._prepare_sandbox(
            await self._sandbox_configuration(owner_id, harness.configuration)
        )

    async def get_harness_capabilities(
        self, owner_id: str, harness_id: UUID
    ) -> HarnessProbeProjection:
        projection = await self._persistence.get_harness_probe(harness_id, owner_id)
        if projection.version_advisory is None:
            # Advisories come from the split at probe time; reads reuse the last
            # in-process probe result (None after a proxy restart until re-probe).
            advisory = self._probe_advisories.get(harness_id)
            if advisory is not None:
                projection = projection.model_copy(update={"version_advisory": advisory})
        return projection

    async def get_harness_models(
        self, owner_id: str, harness_id: UUID
    ) -> tuple[HarnessModelInfo, ...]:
        probe = await self._persistence.get_harness_probe(harness_id, owner_id)
        return probe.capabilities.models

    async def get_harness_modes(
        self, owner_id: str, harness_id: UUID
    ) -> tuple[HarnessModeInfo, ...]:
        probe = await self._persistence.get_harness_probe(harness_id, owner_id)
        return probe.capabilities.modes

    # ------------------------------------------------------------------
    # Conversations
    # ------------------------------------------------------------------

    async def create_conversation(
        self,
        owner_id: str,
        harness_id: UUID,
        *,
        conversation_id: UUID | None = None,
        title: str | None = None,
        approval_subject: str | None = None,
    ) -> ConversationSnapshot:
        harness = await self._persistence.get_harness(harness_id, owner_id)
        configuration = await self._sandbox_configuration(
            owner_id, harness.configuration, latest=True
        )
        now = self._clock()
        cid = conversation_id or uuid4()
        binding = ConversationHarnessBinding(
            conversation_id=cid,
            kind=harness.kind,
            configuration=configuration,
            harness_instance_id=harness.id,
            created_at=now,
        )
        capabilities: HarnessCapabilities | None = None
        try:
            probe = await self._persistence.get_harness_probe(harness_id, owner_id)
            capabilities = probe.capabilities
        except DomainError:
            capabilities = None
        state = new_conversation_state(
            owner_id=owner_id,
            now=now,
            binding=binding,
            conversation_id=cid,
            capabilities=capabilities,
        )
        if approval_subject:
            state = state.model_copy(
                update={
                    "conversation": state.conversation.model_copy(
                        update={"approval_subject": approval_subject}
                    )
                }
            )
        if title:
            state = state.model_copy(
                update={
                    "conversation": state.conversation.model_copy(
                        update={
                            "title_manual": title,
                            "current_binding_id": binding.id,
                        }
                    )
                }
            )
        else:
            state = state.model_copy(
                update={
                    "conversation": state.conversation.model_copy(
                        update={"current_binding_id": binding.id}
                    )
                }
            )
        await self._persistence.save_snapshot(state)
        return await self._persistence.get_conversation_snapshot(cid, owner_id)

    async def list_conversations(
        self,
        owner_id: str,
        *,
        cursor: str | None = None,
        limit: int = 50,
        include_archived: bool = True,
        ids: Collection[UUID] | None = None,
    ) -> Page[ConversationShell]:
        check_id_count(ids)
        return await self._persistence.list_conversations(
            owner_id,
            cursor=cursor,
            limit=limit,
            include_archived=include_archived,
            ids=ids,
        )

    async def search_conversations(
        self,
        owner_id: str,
        query: str,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[ConversationSearchHit]:
        return await self._persistence.search_conversations(
            owner_id, query, cursor=cursor, limit=limit
        )

    async def get_conversation(self, owner_id: str, conversation_id: UUID) -> ConversationSnapshot:
        return await self._persistence.get_conversation_snapshot(conversation_id, owner_id)

    async def archive_conversation(
        self, owner_id: str, conversation_id: UUID
    ) -> ConversationSnapshot:
        return await self._mutate(owner_id, conversation_id, archive_conversation)

    async def unarchive_conversation(
        self, owner_id: str, conversation_id: UUID
    ) -> ConversationSnapshot:
        return await self._mutate(owner_id, conversation_id, unarchive_conversation)

    async def pin_conversation(self, owner_id: str, conversation_id: UUID) -> ConversationSnapshot:
        return await self._mutate(owner_id, conversation_id, pin_conversation)

    async def unpin_conversation(
        self, owner_id: str, conversation_id: UUID
    ) -> ConversationSnapshot:
        return await self._mutate(owner_id, conversation_id, unpin_conversation)

    async def snooze_conversation(
        self,
        owner_id: str,
        conversation_id: UUID,
        *,
        until: datetime,
    ) -> ConversationSnapshot:
        def _fn(state: ConversationState, *, now: datetime) -> TransitionResult:
            return snooze_conversation(state, now=now, until=until)

        return await self._mutate(owner_id, conversation_id, _fn)

    async def unsnooze_conversation(
        self, owner_id: str, conversation_id: UUID
    ) -> ConversationSnapshot:
        return await self._mutate(owner_id, conversation_id, unsnooze_conversation)

    async def soft_delete_conversation(self, owner_id: str, conversation_id: UUID) -> None:
        state = await self._persistence.get_snapshot(conversation_id, owner_id)
        # Validate first so a busy or unknown conversation keeps its runtime.
        soft_delete_conversation(state, now=self._clock())
        # Close before committing the delete: closing persists process/session
        # events through get_snapshot, which refuses soft-deleted conversations.
        # The close is reserved under OCC, so a turn or switch committed after
        # the validation keeps its runtime and the delete is refused as busy.
        await self._runtime.close_idle(conversation_id, reason="deleted")

        async def _commit() -> Sequence[ConversationEvent]:
            state = await self._persistence.get_snapshot(conversation_id, owner_id)
            result = soft_delete_conversation(state, now=self._clock())
            return await self._persistence.commit_facade_mutation(
                conversation_id,
                owner_id,
                state.conversation.version,
                result.state,
                result.events,
            )

        await self._publish(await retry_on_conflict(_commit))

    async def get_retention_policy(self, owner_id: str) -> RetentionPolicyProjection:
        return await self._persistence.get_retention_policy(owner_id)

    async def replace_retention_policy(
        self, owner_id: str, months: int
    ) -> RetentionPolicyProjection:
        return await self._persistence.replace_retention_policy(owner_id, months, now=self._clock())

    async def preview_retention(self, owner_id: str) -> RetentionPreviewProjection:
        return await self._persistence.preview_retention(owner_id, now=self._clock())

    async def set_retention_exemption(
        self,
        owner_id: str,
        conversation_id: UUID,
        *,
        exempt: bool,
    ) -> ConversationSnapshot:
        def _fn(state: ConversationState, *, now: datetime) -> TransitionResult:
            return set_retention_exemption(state, now=now, exempt=exempt)

        return await self._mutate(owner_id, conversation_id, _fn)

    # ------------------------------------------------------------------
    # Transcript export / import
    # ------------------------------------------------------------------

    async def export_transcript(
        self,
        owner_id: str,
        conversation_id: UUID,
    ) -> TranscriptDocument:
        handoff, title = await self._persistence.read_retained_export(conversation_id, owner_id)
        return handoff_to_transcript(handoff, title)

    async def import_transcript(
        self,
        owner_id: str,
        harness_id: UUID,
        document: TranscriptDocument | dict[str, Any] | str | bytes,
        *,
        idempotency_key: str | None = None,
    ) -> ConversationSnapshot:
        """Import a transcript as a new conversation seeded into a fresh session.

        Seeding is a full model turn and can outlast a client's request timeout.
        With an ``idempotency_key`` the conversation id is derived from the
        owner and key, so a retry of the same import returns the conversation
        the first attempt created (waiting for it while it still seeds on this
        worker) instead of seeding a second one; a retry naming another harness
        is an idempotency conflict.
        """
        return await self._seeded_once(
            owner_id,
            harness_id,
            idempotency_key,
            lambda conversation_id: self._import_transcript(
                owner_id, harness_id, document, conversation_id
            ),
        )

    async def fork_conversation(
        self,
        owner_id: str,
        conversation_id: UUID,
        harness_id: UUID,
        *,
        approval_subject: str | None = None,
        idempotency_key: str | None = None,
    ) -> ConversationSnapshot:
        """Fork the owner's conversation: a new conversation on ``harness_id``
        that begins with a copy of its history and a fresh session told it.

        The copy is the retained messages and tool results of the turns that
        have ended, under new ids; a turn still queued, running or waiting is
        left out. The source is not changed, and nothing links the two
        afterwards: each has its own session, turns and events. The fork has
        no manual title, so it is titled by its first copied prompt until it
        receives one of its own (``_recompute_derived_title``).

        Seeding is a full model turn, as for an import, and ``idempotency_key``
        works as there, for this source: a retry returns the fork the first
        attempt made, without reading the source again.
        """

        async def fork(fork_id: UUID) -> ConversationSnapshot:
            copied = await self._persistence.read_retained_handoff(
                conversation_id, owner_id=owner_id, ended_only=True
            )
            return await self._seed_conversation(
                owner_id,
                harness_id,
                copied_handoff(copied),
                fork_id,
                approval_subject=approval_subject,
            )

        return await self._seeded_once(
            owner_id,
            harness_id,
            idempotency_key,
            fork,
            scope=f"fork\0{conversation_id}",
        )

    async def _seeded_once(
        self,
        owner_id: str,
        harness_id: UUID,
        idempotency_key: str | None,
        create: Callable[[UUID], Awaitable[ConversationSnapshot]],
        *,
        scope: str | None = None,
    ) -> ConversationSnapshot:
        """``create`` a seeded conversation, once per owner, optional scope, and
        key: the id it is given is new, or derived from them, and a keyed repeat
        returns the conversation the first attempt created."""
        if idempotency_key is None:
            return await create(uuid4())
        if not idempotency_key.strip():
            raise DomainError(ErrorCode.INVALID_STATE, "Idempotency-Key must not be blank")
        scoped_key = (
            f"{owner_id}\0{idempotency_key}"
            if scope is None
            else f"{owner_id}\0{scope}\0{idempotency_key}"
        )
        conversation_id = uuid5(_IMPORT_KEY_NAMESPACE, scoped_key)
        lock, waiters = self._import_locks.get(conversation_id, (asyncio.Lock(), 0))
        self._import_locks[conversation_id] = (lock, waiters + 1)
        try:
            async with lock:
                replay = await self._imported_conversation(owner_id, harness_id, conversation_id)
                if replay is not None:
                    return replay
                try:
                    return await create(conversation_id)
                except DomainError:
                    # Another worker committed the same import first.
                    replay = await self._imported_conversation(
                        owner_id, harness_id, conversation_id
                    )
                    if replay is None:
                        raise
                    return replay
        finally:
            lock, waiters = self._import_locks[conversation_id]
            if waiters == 1:
                del self._import_locks[conversation_id]
            else:
                self._import_locks[conversation_id] = (lock, waiters - 1)

    async def _imported_conversation(
        self, owner_id: str, harness_id: UUID, conversation_id: UUID
    ) -> ConversationSnapshot | None:
        """The conversation an earlier import with the same key created, if any."""
        try:
            snapshot = await self._persistence.get_conversation_snapshot(conversation_id, owner_id)
        except DomainError as exc:
            if exc.code is ErrorCode.NOT_FOUND:
                return None
            raise
        if snapshot.detail.harness_id not in {None, harness_id}:
            raise DomainError(
                ErrorCode.IDEMPOTENCY_CONFLICT,
                "idempotency key reused with a different payload",
                details={"conversation_id": str(conversation_id)},
            )
        return snapshot

    async def _import_transcript(
        self,
        owner_id: str,
        harness_id: UUID,
        document: TranscriptDocument | dict[str, Any] | str | bytes,
        conversation_id: UUID,
    ) -> ConversationSnapshot:
        try:
            if isinstance(document, TranscriptDocument):
                validated = load_transcript_document(document.model_dump(mode="json"))
            else:
                validated = load_transcript_document(document)
        except ValidationError as exc:
            raise DomainError(ErrorCode.INVALID_STATE, "invalid transcript document") from exc
        patterns = getattr(self._runtime, "_redaction_patterns", ())
        validated = redact_transcript(validated, patterns)
        return await self._seed_conversation(
            owner_id,
            harness_id,
            transcript_to_handoff(validated),
            conversation_id,
            title=validated.title,
        )

    async def _seed_conversation(
        self,
        owner_id: str,
        harness_id: UUID,
        handoff: HandoffDocument,
        conversation_id: UUID,
        *,
        title: str | None = None,
        approval_subject: str | None = None,
    ) -> ConversationSnapshot:
        """Create ``conversation_id`` on the harness with ``handoff`` as its
        history: a fresh session is told it, its rows are written as completed
        turns, and ``transcript_imported`` names them. An import's ``title``
        is its manual title; a fork has none."""
        harness = await self._persistence.get_harness(harness_id, owner_id)
        configuration = await self._sandbox_configuration(
            owner_id, harness.configuration, latest=True
        )
        now = self._clock()
        binding_id = uuid4()
        binding = ConversationHarnessBinding(
            id=binding_id,
            conversation_id=conversation_id,
            kind=harness.kind,
            configuration=configuration,
            harness_instance_id=harness.id,
            created_at=now,
        )
        try:
            candidate = await self._runtime.start_candidate(
                conversation_id=conversation_id,
                owner_id=owner_id,
                binding_id=binding_id,
                configuration=configuration,
            )
            await self._runtime.seed_candidate(candidate, render_handoff(handoff))
            active = binding.model_copy(
                update={
                    "native_session_id": candidate.session.native_session_id,
                    "session_model": candidate.session.session_model,
                    "launch_snapshot": candidate.launch,
                    "is_active": True,
                }
            )
            state = new_conversation_state(
                owner_id=owner_id,
                now=now,
                binding=active,
                conversation_id=conversation_id,
                capabilities=candidate.launch.capabilities,
            )
            state = state.model_copy(
                update={
                    "conversation": state.conversation.model_copy(
                        update={
                            "title_manual": title,
                            "approval_subject": approval_subject or None,
                            "current_binding_id": active.id,
                        }
                    )
                }
            )
            # The turns as the commit writes them, in conversation order.
            turn_ids = tuple(
                dict.fromkeys(
                    entry.turn_id for entry in sorted(handoff.entries, key=handoff_sort_key)
                )
            )
            state, events = append_events(
                state,
                now,
                [
                    TranscriptImportedPayload(
                        turn_count=len(turn_ids),
                        message_count=sum(
                            isinstance(entry, HandoffMessage) for entry in handoff.entries
                        ),
                        tool_count=sum(isinstance(entry, HandoffTool) for entry in handoff.entries),
                        turn_ids=turn_ids,
                    )
                ],
            )
            committed = await self._persistence.commit_transcript_import(
                state,
                handoff,
                events,
                process=candidate.process_record,
                launch_history_entry=candidate.launch,
            )
        except BaseException:
            await self._runtime.close_candidate(binding_id)
            raise
        try:
            await self._publish(committed)
        except Exception:
            logger.exception(
                "publisher failed after transcript import commit; events remain durable"
            )
        await self._runtime.promote_candidate(conversation_id, binding_id)
        return await self._persistence.get_conversation_snapshot(conversation_id, owner_id)

    # ------------------------------------------------------------------
    # History
    # ------------------------------------------------------------------

    async def page_turns(
        self,
        owner_id: str,
        conversation_id: UUID,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[TurnProjection]:
        return await self._persistence.page_turns(
            conversation_id, owner_id, cursor=cursor, limit=limit
        )

    async def get_turn_model_calls(
        self, owner_id: str, conversation_id: UUID, turn_id: UUID
    ) -> TurnModelCalls:
        """What the turn's harness sent its model on each model call, read from
        the harness's own records when the turn ended; every section the calls
        sent once, with its length and the call of the conversation that sent
        it first (its text is read with ``get_model_call_sections``).
        NOT_FOUND for a conversation the owner cannot read or a turn not in it."""
        return await self._persistence.get_turn_model_calls(conversation_id, owner_id, turn_id)

    async def get_model_call_sections(
        self, owner_id: str, conversation_id: UUID, turn_id: UUID, index: int
    ) -> ModelCallSections:
        """The full text of every section one model call of the turn sent,
        once each, in the order first sent. NOT_FOUND for a conversation the
        owner cannot read, a turn not in it, or a call not recorded."""
        return await self._persistence.get_model_call_sections(
            conversation_id, owner_id, turn_id, index
        )

    async def query_turn_summaries(self, owner_id: str, query: TurnSummaryQuery) -> TurnSummaries:
        """Turns across the owner's conversations, newest first, with each
        turn's prompt, tool-call count, usage and conversation title,
        harness and model."""
        check_id_count(query.conversation_ids, MAX_TURN_QUERY_CONVERSATIONS)
        return await self._persistence.query_turn_summaries(owner_id, query)

    async def conversation_usage(
        self, owner_id: str, conversation_ids: Collection[UUID]
    ) -> tuple[ConversationUsage, ...]:
        """Turn counts and summed usage of the owner's conversations among the ids."""
        check_id_count(conversation_ids)
        if not conversation_ids:
            return ()
        return await self._persistence.conversation_usage(owner_id, conversation_ids)

    async def page_messages(
        self,
        owner_id: str,
        conversation_id: UUID,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[MessageProjection]:
        return await self._persistence.page_messages(
            conversation_id, owner_id, cursor=cursor, limit=limit
        )

    async def page_tools(
        self,
        owner_id: str,
        conversation_id: UUID,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[ToolProjection]:
        return await self._persistence.page_tools(
            conversation_id, owner_id, cursor=cursor, limit=limit
        )

    async def page_plans(
        self,
        owner_id: str,
        conversation_id: UUID,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[PlanProjection]:
        return await self._persistence.page_plans(
            conversation_id, owner_id, cursor=cursor, limit=limit
        )

    async def page_activity(
        self,
        owner_id: str,
        conversation_id: UUID,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[ActivityProjection]:
        return await self._persistence.page_activity(
            conversation_id, owner_id, cursor=cursor, limit=limit
        )

    # ------------------------------------------------------------------
    # Turn control
    # ------------------------------------------------------------------

    async def submit_turn(
        self,
        owner_id: str,
        conversation_id: UUID,
        *,
        prompt: str,
        idempotency_key: str,
        model: str | None = None,
    ) -> SubmitTurnResult:
        if not idempotency_key or not idempotency_key.strip():
            raise DomainError(ErrorCode.INVALID_STATE, "Idempotency-Key is required")
        events, submitted = await retry_on_conflict(
            lambda: self._submit_turn_once(
                owner_id,
                conversation_id,
                prompt=prompt,
                idempotency_key=idempotency_key,
                model=model,
            )
        )
        await self._publish(events)
        return submitted

    async def _submit_turn_once(
        self,
        owner_id: str,
        conversation_id: UUID,
        *,
        prompt: str,
        idempotency_key: str,
        model: str | None,
    ) -> tuple[Sequence[ConversationEvent], SubmitTurnResult]:
        state = await self._persistence.get_snapshot(conversation_id, owner_id)
        result = submit_turn(
            state,
            prompt=prompt,
            idempotency_key=idempotency_key,
            now=self._clock(),
            model=model,
        )
        if result.command is None:
            raise DomainError(ErrorCode.INVALID_STATE, "submit_turn produced no command")

        # Idempotent replay: same key + different payload is a conflict.
        if not result.events:
            existing = result.command
            if isinstance(existing.payload, SubmitTurnPayload) and (
                existing.payload.prompt != prompt or existing.payload.model != model
            ):
                raise DomainError(
                    ErrorCode.IDEMPOTENCY_CONFLICT,
                    "idempotency key reused with a different payload",
                    details={"idempotency_key": idempotency_key},
                )
            try:
                turn = self._target_turn(result.state, existing)
                turn_projection = _turn_projection(turn)
            except DomainError:
                # After the original turn has already terminalized, the worker
                # snapshot no longer holds it — resolve the durable projection.
                turn_projection = await self._turn_projection_for_command(
                    conversation_id,
                    owner_id,
                    existing,
                )
            return (), SubmitTurnResult(
                command=CommandProjection.from_command(existing),
                turn=turn_projection,
            )

        self._require_worker_ready()
        events = await self._commit_commands(
            conversation_id,
            owner_id,
            state.conversation.version,
            result.state,
            result.events,
            (result.command,),
        )
        turn = self._target_turn(result.state, result.command)
        return events, SubmitTurnResult(
            command=CommandProjection.from_command(result.command),
            turn=_turn_projection(turn),
        )

    async def edit_queued_prompt(
        self,
        owner_id: str,
        conversation_id: UUID,
        *,
        prompt: str,
    ) -> ConversationSnapshot:
        async def _commit() -> Sequence[ConversationEvent]:
            state = await self._persistence.get_snapshot(conversation_id, owner_id)
            result = edit_queued_prompt(state, prompt=prompt, now=self._clock())
            return await self._persistence.commit_facade_mutation(
                conversation_id,
                owner_id,
                state.conversation.version,
                result.state,
                result.events,
            )

        await self._publish(await retry_on_conflict(_commit))
        return await self._persistence.get_conversation_snapshot(conversation_id, owner_id)

    async def cancel_queued_prompt(
        self, owner_id: str, conversation_id: UUID
    ) -> CommandProjection | None:
        events, projection = await retry_on_conflict(
            lambda: self._cancel_queued_prompt_once(owner_id, conversation_id)
        )
        await self._publish(events)
        return projection

    async def _cancel_queued_prompt_once(
        self, owner_id: str, conversation_id: UUID
    ) -> tuple[Sequence[ConversationEvent], CommandProjection | None]:
        state = await self._persistence.get_snapshot(conversation_id, owner_id)
        queued_cmd_id = state.queued_turn.command_id if state.queued_turn else None
        result = cancel_queued_prompt(state, now=self._clock())
        commands: tuple[Command, ...] = ()
        projection: CommandProjection | None = None
        if queued_cmd_id is not None and queued_cmd_id in result.state.commands:
            settled = result.state.commands[queued_cmd_id]
            commands = (settled,)
            projection = CommandProjection.from_command(settled)
        events = await self._commit_commands(
            conversation_id,
            owner_id,
            state.conversation.version,
            result.state,
            result.events,
            commands,
        )
        return events, projection

    async def steer(
        self,
        owner_id: str,
        conversation_id: UUID,
        *,
        prompt: str,
        idempotency_key: str,
    ) -> CommandProjection:
        if not idempotency_key or not idempotency_key.strip():
            raise DomainError(ErrorCode.INVALID_STATE, "Idempotency-Key is required")
        events, command = await retry_on_conflict(
            lambda: self._steer_once(
                owner_id, conversation_id, prompt=prompt, idempotency_key=idempotency_key
            )
        )
        await self._publish(events)
        return CommandProjection.from_command(command)

    async def _steer_once(
        self,
        owner_id: str,
        conversation_id: UUID,
        *,
        prompt: str,
        idempotency_key: str,
    ) -> tuple[Sequence[ConversationEvent], Command]:
        state = await self._persistence.get_snapshot(conversation_id, owner_id)
        result = apply_steer(
            state,
            prompt=prompt,
            idempotency_key=idempotency_key,
            now=self._clock(),
        )
        if result.command is None:
            raise DomainError(ErrorCode.INVALID_STATE, "steer produced no command")
        if not result.events:
            return (), result.command
        self._require_worker_ready()
        events = await self._commit_commands(
            conversation_id,
            owner_id,
            state.conversation.version,
            result.state,
            result.events,
            (result.command,),
        )
        return events, result.command

    async def close_runtime(
        self, owner_id: str, conversation_id: UUID, *, release_sandbox: bool = False
    ) -> None:
        """Release the idle conversation's live runtime; the next turn resumes it.

        History and the native session id are kept. Refused while a turn is
        running or queued, a background activity is running, or a harness
        switch is in flight. The close is reserved under the conversation lock,
        so a turn that starts concurrently keeps its runtime.

        Runtimes are per worker and are not transferred, so a close that lands
        on a worker other than the one holding the conversation lease is
        refused rather than reported as done.

        ``release_sandbox`` then also stops the conversation's sandbox scope,
        whether or not this worker still held a runtime: its containers and
        network go, its volumes stay, so the next turn still resumes natively.
        A scope another runtime in this process uses is kept.
        """
        state = await self._persistence.get_snapshot(conversation_id, owner_id)
        if not runtime_idle(state):
            raise DomainError(
                ErrorCode.CONVERSATION_BUSY,
                "conversation is not idle",
                details={"conversation_id": str(conversation_id)},
            )
        if not await self._runtime.close_idle(conversation_id, reason="client_close"):
            await self._refuse_foreign_runtime(conversation_id)
        if release_sandbox and state.binding is not None:
            await self._stop_conversation_sandbox(conversation_id, state.binding.configuration)

    async def _refuse_foreign_runtime(self, conversation_id: UUID) -> None:
        """Refuse a close whose runtime another live worker still runs.

        This worker holds no runtime for the conversation, so the close is an
        idempotent no-op unless another worker does: closes and reaps persist
        the process exit, so a starting or running incarnation under a live
        foreign lease is a runtime this worker cannot reach.
        """
        if not await self._persistence.has_live_process(conversation_id):
            return
        ownership = await self._persistence.get_conversation_ownership(conversation_id)
        if (
            ownership is None
            or ownership.worker_id == self._worker_id
            or ownership.lease_expires_at < self._clock()
        ):
            return
        raise DomainError(
            ErrorCode.CONVERSATION_BUSY,
            "conversation runtime is held by another worker",
            details={
                "conversation_id": str(conversation_id),
                "reason": "runtime_owned_by_other_worker",
            },
        )

    async def _stop_conversation_sandbox(
        self, conversation_id: UUID, configuration: HarnessConfiguration
    ) -> None:
        """Best effort: the scope reaper stops what a failure here leaves running."""
        try:
            stopped = await self._stop_sandbox(configuration)
        except Exception:
            logger.warning(
                "sandbox stop failed for conversation %s", conversation_id, exc_info=True
            )
            return
        logger.info("sandbox stop for conversation %s: stopped=%s", conversation_id, stopped)

    async def interrupt(
        self,
        owner_id: str,
        conversation_id: UUID,
        *,
        idempotency_key: str | None = None,
    ) -> CommandProjection:
        """Persist an interrupt command for the worker; does not complete the turn here."""
        # Interrupts land mid-stream, while the worker commits event batches.
        events, command = await retry_on_conflict(
            lambda: self._interrupt_once(owner_id, conversation_id, idempotency_key=idempotency_key)
        )
        await self._publish(events)
        return CommandProjection.from_command(command)

    async def _interrupt_once(
        self,
        owner_id: str,
        conversation_id: UUID,
        *,
        idempotency_key: str | None,
    ) -> tuple[Sequence[ConversationEvent], Command]:
        state = await self._persistence.get_snapshot(conversation_id, owner_id)
        if state.active_turn is None:
            raise DomainError(ErrorCode.NO_ACTIVE_TURN, "no active turn to interrupt")
        now = self._clock()
        key = idempotency_key or f"interrupt:{state.active_turn.id}:{uuid4()}"
        for existing in state.commands.values():
            if existing.idempotency_key == key:
                return (), existing
        self._require_worker_ready()
        command = Command(
            conversation_id=conversation_id,
            kind=CommandKind.INTERRUPT,
            status=CommandStatus.ACCEPTED,
            idempotency_key=key,
            target_turn_id=state.active_turn.id,
            payload=InterruptPayload(),
            created_at=now,
        )
        commands = dict(state.commands)
        commands[command.id] = command
        new_state = state.model_copy(
            update={
                "commands": commands,
                "conversation": state.conversation.model_copy(
                    update={"version": state.conversation.version + 1, "updated_at": now}
                ),
            }
        )
        events = await self._commit_commands(
            conversation_id,
            owner_id,
            state.conversation.version,
            new_state,
            (),
            (command,),
        )
        return events, command

    # ------------------------------------------------------------------
    # Harness switching
    # ------------------------------------------------------------------

    async def switch_harness(
        self,
        owner_id: str,
        conversation_id: UUID,
        *,
        harness_id: UUID,
        idempotency_key: str,
    ) -> CommandProjection:
        """Accept a durable switch to another owned harness on an idle conversation."""
        if not idempotency_key or not idempotency_key.strip():
            raise DomainError(ErrorCode.INVALID_STATE, "Idempotency-Key is required")
        events, command = await retry_on_conflict(
            lambda: self._switch_harness_once(
                owner_id, conversation_id, harness_id=harness_id, idempotency_key=idempotency_key
            )
        )
        await self._publish(events)
        return CommandProjection.from_command(command)

    async def refresh_sandbox_policy(
        self,
        owner_id: str,
        conversation_id: UUID,
        *,
        idempotency_key: str,
    ) -> CommandProjection | None:
        """Accept a durable switch that moves an idle conversation onto the
        latest revision of its sandbox policy.

        A binding keeps the revision it was created under, so a later revision
        never changes a running conversation by itself; this is the owner's
        explicit request to adopt it. The switch keeps the rest of the
        binding's configuration and its source harness, which may since have
        been deleted, and seeds the new session with the retained transcript
        like any switch. Returns ``None`` when the binding already runs the
        latest revision.
        """
        if not idempotency_key or not idempotency_key.strip():
            raise DomainError(ErrorCode.INVALID_STATE, "Idempotency-Key is required")
        events, command = await retry_on_conflict(
            lambda: self._refresh_sandbox_policy_once(
                owner_id, conversation_id, idempotency_key=idempotency_key
            )
        )
        await self._publish(events)
        return None if command is None else CommandProjection.from_command(command)

    async def _refresh_sandbox_policy_once(
        self,
        owner_id: str,
        conversation_id: UUID,
        *,
        idempotency_key: str,
    ) -> tuple[Sequence[ConversationEvent], Command | None]:
        state = await self._persistence.get_snapshot(conversation_id, owner_id)
        # The request carries nothing but the key, so a replay is any refresh
        # accepted under it, whatever the binding has become since.
        existing = self._replay_switch(
            state, idempotency_key, lambda payload: payload.sandbox_policy_refresh
        )
        if existing is not None:
            return (), existing

        binding = state.binding
        if binding is None:
            raise DomainError(ErrorCode.INVALID_STATE, "conversation has no binding")
        configuration = await self._sandbox_configuration(
            owner_id, binding.configuration, latest=True
        )
        # Nothing to adopt is not a switch, so it needs neither a ready worker
        # nor an idle conversation: callers refresh on every resume.
        if configuration.sandbox_policy == binding.configuration.sandbox_policy:
            return (), None
        self._require_worker_ready()
        self._require_switchable(state, "conversation must be idle to refresh its sandbox policy")
        return await self._accept_switch(
            owner_id,
            state,
            SwitchHarnessPayload(
                configuration=configuration,
                harness_instance_id=binding.harness_instance_id,
                sandbox_policy_refresh=True,
            ),
            idempotency_key=idempotency_key,
        )

    async def _switch_harness_once(
        self,
        owner_id: str,
        conversation_id: UUID,
        *,
        harness_id: UUID,
        idempotency_key: str,
    ) -> tuple[Sequence[ConversationEvent], Command]:
        state = await self._persistence.get_snapshot(conversation_id, owner_id)
        existing = self._replay_switch(
            state,
            idempotency_key,
            lambda payload: (
                not payload.sandbox_policy_refresh and payload.harness_instance_id == harness_id
            ),
        )
        if existing is not None:
            return (), existing

        self._require_worker_ready()
        harness = await self._persistence.get_harness(harness_id, owner_id)
        self._require_switchable(state, "conversation must be idle to switch harness")
        await self._validate_switch_target(owner_id, harness)
        configuration = await self._sandbox_configuration(
            owner_id, harness.configuration, latest=True
        )
        return await self._accept_switch(
            owner_id,
            state,
            SwitchHarnessPayload(configuration=configuration, harness_instance_id=harness.id),
            idempotency_key=idempotency_key,
        )

    @staticmethod
    def _replay_switch(
        state: ConversationState,
        idempotency_key: str,
        matches: Callable[[SwitchHarnessPayload], bool],
    ) -> Command | None:
        """The switch already accepted under ``idempotency_key``, if any.

        A command under the key that is not a switch ``matches`` accepts is a
        different request reusing it.
        """
        existing = next(
            (c for c in state.commands.values() if c.idempotency_key == idempotency_key),
            None,
        )
        if existing is None:
            return None
        if not isinstance(existing.payload, SwitchHarnessPayload) or not matches(existing.payload):
            raise DomainError(
                ErrorCode.IDEMPOTENCY_CONFLICT,
                "idempotency key reused with a different payload",
                details={"idempotency_key": idempotency_key},
            )
        return existing

    @staticmethod
    def _require_switchable(state: ConversationState, message: str) -> None:
        """Accept a switch only on an idle conversation with none in flight.

        A switch copies the binding when it is accepted, so a second one
        accepted before the first runs would undo or repeat it.
        """
        if conversation_busy(state) or switch_in_flight(state):
            raise DomainError(
                ErrorCode.CONVERSATION_BUSY,
                message,
                details={"conversation_id": str(state.conversation.id)},
            )

    async def _accept_switch(
        self,
        owner_id: str,
        state: ConversationState,
        payload: SwitchHarnessPayload,
        *,
        idempotency_key: str,
    ) -> tuple[Sequence[ConversationEvent], Command]:
        """Commit an accepted switch command for the command worker to run."""
        conversation_id = state.conversation.id
        now = self._clock()
        command = Command(
            conversation_id=conversation_id,
            kind=CommandKind.SWITCH_HARNESS,
            status=CommandStatus.ACCEPTED,
            idempotency_key=idempotency_key,
            payload=payload,
            created_at=now,
        )
        commands = dict(state.commands)
        commands[command.id] = command
        new_state = state.model_copy(
            update={
                "commands": commands,
                "conversation": state.conversation.model_copy(
                    update={"version": state.conversation.version + 1, "updated_at": now}
                ),
            }
        )
        events = await self._commit_commands(
            conversation_id,
            owner_id,
            state.conversation.version,
            new_state,
            (),
            (command,),
        )
        return events, command

    async def _validate_switch_target(self, owner_id: str, harness: HarnessProjection) -> None:
        """Require a successful probe and a supported finite model/mode."""
        try:
            probe = await self._persistence.get_harness_probe(harness.id, owner_id)
        except DomainError as exc:
            raise DomainError(
                ErrorCode.PROVIDER_INCOMPATIBLE,
                "target harness has no successful probe",
                details={"harness_id": str(harness.id)},
            ) from exc
        configuration = harness.configuration
        capabilities = probe.capabilities
        if (
            configuration.model
            and capabilities.models
            and all(
                m.id != advertised_model_id(capabilities, configuration.model)
                for m in capabilities.models
            )
        ):
            raise DomainError(
                ErrorCode.PROVIDER_INCOMPATIBLE,
                "target harness does not support the requested model",
                details={"model": configuration.model},
            )
        # "default" is every kind's own mode, accepted though never advertised.
        if (
            configuration.mode not in {None, "", "default"}
            and capabilities.modes
            and all(m.id != configuration.mode for m in capabilities.modes)
        ):
            raise DomainError(
                ErrorCode.PROVIDER_INCOMPATIBLE,
                "target harness does not support the requested mode",
                details={"mode": configuration.mode},
            )
        validate_effort(configuration, capabilities)
        validate_service_tier(configuration, capabilities)

    # ------------------------------------------------------------------
    # Interactions
    # ------------------------------------------------------------------

    async def list_pending_interactions(
        self,
        owner_id: str,
        conversation_id: UUID,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Page[InteractionProjection]:
        return await self._persistence.page_pending_interactions(
            conversation_id, owner_id, cursor=cursor, limit=limit
        )

    async def update_interaction_draft(
        self,
        owner_id: str,
        conversation_id: UUID,
        interaction_id: UUID,
        *,
        draft: dict[str, Any],
    ) -> InteractionProjection:
        # The broker re-reads its snapshot each attempt and publishes only after
        # its own commit; drafts are last-writer-wins, so a rerun is safe.
        return await retry_on_conflict(
            lambda: self._broker.update_draft(
                owner_id, conversation_id, interaction_id, draft=draft
            )
        )

    async def resolve_interaction(
        self,
        owner_id: str,
        conversation_id: UUID,
        interaction_id: UUID,
        *,
        decision: Any = None,
        answers: dict[str, Any] | None = None,
        create_rule: Any = None,
        idempotency_key: str | None = None,
    ) -> CommandProjection:
        # The answer and any create-and-allow rule commit atomically, and a
        # rerun after a conflict sees an answer that did land as already given.
        answer = await retry_on_conflict(
            lambda: self._broker.resolve_manual(
                owner_id,
                conversation_id,
                interaction_id,
                decision=decision,
                answers=answers,
                create_rule=create_rule,
                idempotency_key=idempotency_key,
            )
        )
        self._processor.wake()
        return answer

    # ------------------------------------------------------------------
    # Approval rules and audits
    # ------------------------------------------------------------------

    async def create_approval_rule(self, owner_id: str, rule: Any) -> Any:
        normalized = await self._normalize_owned_approval_rule(owner_id, rule)
        return await self._persistence.create_approval_rule(normalized)

    async def list_approval_rules(
        self, owner_id: str, *, cursor: str | None = None, limit: int = 50
    ) -> Any:
        return await self._persistence.page_approval_rules(owner_id, cursor=cursor, limit=limit)

    async def get_approval_rule(self, owner_id: str, rule_id: UUID) -> Any:
        return await self._persistence.get_approval_rule(rule_id, owner_id)

    async def replace_approval_rule(self, owner_id: str, rule: Any) -> Any:
        normalized = await self._normalize_owned_approval_rule(owner_id, rule)
        return await self._persistence.replace_approval_rule(normalized)

    async def _normalize_owned_approval_rule(
        self,
        owner_id: str,
        rule: Any,
    ) -> ApprovalRule:
        if not isinstance(rule, ApprovalRule):
            raise DomainError(ErrorCode.INVALID_STATE, "invalid approval rule")
        if rule.principal_id != owner_id:
            raise DomainError(ErrorCode.INVALID_STATE, "rule principal must match caller")
        if isinstance(rule.scope, ConversationRuleScope):
            await self._persistence.get_snapshot(rule.scope.conversation_id, owner_id)
        elif isinstance(rule.scope, HarnessInstanceRuleScope):
            await self._persistence.get_harness(rule.scope.harness_instance_id, owner_id)
        elif isinstance(rule.scope, UserRuleScope) and rule.scope.user_id != owner_id:
            raise DomainError(ErrorCode.INVALID_STATE, "rule user scope must match caller")
        try:
            return normalize_approval_rule(rule)
        except ValueError as exc:
            raise DomainError(ErrorCode.INVALID_STATE, str(exc)) from exc

    async def delete_approval_rule(self, owner_id: str, rule_id: UUID) -> None:
        await self._persistence.delete_approval_rule(rule_id, owner_id)

    async def list_interaction_audits(
        self, owner_id: str, *, cursor: str | None = None, limit: int = 50
    ) -> Any:
        return await self._persistence.page_interaction_audits(owner_id, cursor=cursor, limit=limit)

    async def get_interaction_audit(self, owner_id: str, audit_id: UUID) -> Any:
        return await self._persistence.get_interaction_audit(audit_id, owner_id)

    # ------------------------------------------------------------------
    # Event sync
    # ------------------------------------------------------------------

    async def get_snapshot(self, owner_id: str, conversation_id: UUID) -> ConversationSnapshot:
        return await self._persistence.get_conversation_snapshot(conversation_id, owner_id)

    async def get_high_water_sequence(self, owner_id: str, conversation_id: UUID) -> int:
        return await self._persistence.get_high_water_sequence(conversation_id, owner_id)

    async def get_stream_high_water_sequence(
        self,
        owner_id: str,
        conversation_id: UUID,
    ) -> int:
        """Owner-scoped high water for an already-authorized live stream."""
        return await self._persistence.get_high_water_sequence(
            conversation_id,
            owner_id,
            include_deleted=True,
        )

    async def get_stream_snapshot(
        self,
        owner_id: str,
        conversation_id: UUID,
    ) -> ConversationSnapshot:
        """Owner-scoped snapshot for an already-authorized live stream."""
        return await self._persistence.get_conversation_snapshot(
            conversation_id,
            owner_id,
            include_deleted=True,
        )

    async def replay_events(
        self,
        owner_id: str,
        conversation_id: UUID,
        *,
        after_sequence: int,
        event_count_limit: int = 5000,
        byte_limit: int = 5 * 1024 * 1024,
    ) -> Sequence[ConversationEvent]:
        # Owner-scope first (cross-owner / deleted look like missing).
        await self._persistence.get_conversation_snapshot(conversation_id, owner_id)
        return await self._persistence.replay(
            conversation_id,
            after_sequence,
            event_count_limit,
            byte_limit,
        )

    async def replay_stream_events(
        self,
        owner_id: str,
        conversation_id: UUID,
        *,
        after_sequence: int,
        event_count_limit: int = 5000,
        byte_limit: int = 5 * 1024 * 1024,
    ) -> Sequence[ConversationEvent]:
        """Replay for a stream authorized before a possible soft delete."""
        await self.get_stream_high_water_sequence(owner_id, conversation_id)
        return await self._persistence.replay(
            conversation_id,
            after_sequence,
            event_count_limit,
            byte_limit,
        )

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    async def _mutate(
        self,
        owner_id: str,
        conversation_id: UUID,
        transition: Callable[..., TransitionResult],
    ) -> ConversationSnapshot:
        async def _commit() -> tuple[Sequence[ConversationEvent], TransitionResult]:
            state = await self._persistence.get_snapshot(conversation_id, owner_id)
            result = transition(state, now=self._clock())
            events = await self._persistence.commit_facade_mutation(
                conversation_id,
                owner_id,
                state.conversation.version,
                result.state,
                result.events,
            )
            return events, result

        events, result = await retry_on_conflict(_commit)
        await self._publish(events)
        # Soft-deleted conversations are not readable after commit.
        if result.state.conversation.deleted_at is not None:
            raise DomainError(ErrorCode.NOT_FOUND, "conversation not found")
        return await self._persistence.get_conversation_snapshot(conversation_id, owner_id)

    async def _commit_commands(
        self,
        conversation_id: UUID,
        owner_id: str,
        expected_version: int,
        state: ConversationState,
        events: Sequence[ConversationEvent],
        commands: Sequence[Command],
    ) -> Sequence[ConversationEvent]:
        """Commit a mutation with the commands it accepts and wake this
        process's worker for them, so they are claimed now and not at its next
        poll. A worker in another process finds them by polling."""
        committed = await self._persistence.commit_facade_mutation(
            conversation_id,
            owner_id,
            expected_version,
            state,
            events,
            commands=commands,
        )
        self._processor.wake()
        return committed

    async def _publish(self, events: Sequence[ConversationEvent]) -> None:
        if events:
            get_observability().observe_committed_events(events)
            await self._publisher.publish(events)

    @staticmethod
    def _target_turn(state: ConversationState, command: Command) -> Turn:
        if command.target_turn_id is not None:
            if state.queued_turn is not None and state.queued_turn.id == command.target_turn_id:
                return state.queued_turn
            if state.active_turn is not None and state.active_turn.id == command.target_turn_id:
                return state.active_turn
        if state.queued_turn is not None:
            return state.queued_turn
        if state.active_turn is not None:
            return state.active_turn
        raise DomainError(ErrorCode.INVALID_STATE, "command has no target turn")

    async def _turn_projection_for_command(
        self,
        conversation_id: UUID,
        owner_id: str,
        command: Command,
    ) -> TurnProjection:
        target = command.target_turn_id
        if target is None:
            raise DomainError(ErrorCode.INVALID_STATE, "command has no target turn")
        cursor: str | None = None
        while True:
            page = await self._persistence.page_turns(
                conversation_id,
                owner_id,
                cursor=cursor,
                limit=50,
            )
            for item in page.items:
                if item.id == target:
                    return item
            if page.next_cursor is None:
                break
            cursor = page.next_cursor
        raise DomainError(
            ErrorCode.INVALID_STATE,
            "command target turn not found",
            details={"target_turn_id": str(target)},
        )


# Silence unused import used only for type documentation of pending status.
_ = InteractionStatus


def utc_clock() -> datetime:
    """Default UTC clock for production wiring."""
    return datetime.now(UTC)
