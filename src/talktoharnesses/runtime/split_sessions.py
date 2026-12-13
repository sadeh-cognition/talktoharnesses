"""Split sessions that outlive what they were started under.

The harness of a split session runs in its sandbox, so a turn in flight need
not end with the process, or the lease, it was started under: whoever owns the
conversation next reattaches to the session from the committed cursor.
:class:`SplitSessions` is the runtime manager's part for that. It lets go of
a turn that continues on its split, takes such a session over again, and
closes the idle sessions that hold up an outdated sandbox.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from enum import Enum
from typing import TYPE_CHECKING
from uuid import UUID

from talktoharnesses.application.persistence import Persistence, WorkerFence
from talktoharnesses.application.recovery import turn_continues_on_split
from talktoharnesses.domain.enums import ErrorCode, ProcessStatus
from talktoharnesses.domain.errors import DomainError
from talktoharnesses.domain.models import (
    HarnessConfiguration,
    LaunchSnapshot,
    ProcessRecord,
    SplitStreamCursor,
)
from talktoharnesses.domain.transitions import ConversationState
from talktoharnesses.providers.adapter import HarnessAdapter, HarnessSession, SplitStreamAdapter
from talktoharnesses.runtime.managed_runtime import TEARDOWN_DETACH_SPLIT, ManagedRuntime
from talktoharnesses.runtime.policy import RuntimePolicy

if TYPE_CHECKING:
    from talktoharnesses.runtime.manager import RuntimeManager

logger = logging.getLogger(__name__)

# How often a commit is tried again when the conversation's version moved
# under it (a client's answer, say) for nothing that changes what is written.
_COMMIT_ATTEMPTS = 5

# What a split answers a reattach with, or fails to, when nothing is left to
# continue from: the session or its sandbox is gone, its frames are, another
# stream stays attached after the waits, or the split cannot be reached.
_NOTHING_TO_CONTINUE = frozenset(
    {
        ErrorCode.NOT_FOUND,
        ErrorCode.INVALID_CURSOR,
        ErrorCode.CONVERSATION_BUSY,
        ErrorCode.PROTOCOL_ERROR,
    }
)


class Reattach(Enum):
    """What became of taking a split session over."""

    # The conversation has a runtime on the session again.
    ADOPTED = "adopted"
    # Nothing is left to continue from: the session is closed and the
    # committed cursor cleared, so recovery decides again without it.
    GIVEN_UP = "given_up"
    # Nothing was decided: the session and its cursor are as they were, for a
    # later recovery or the conversation's next owner.
    LEFT = "left"


def _nothing_to_continue(error: Exception) -> bool:
    """Whether a reattach failed with the split's own verdict, or its silence."""
    if isinstance(error, TimeoutError):
        return True
    return isinstance(error, DomainError) and error.code in _NOTHING_TO_CONTINUE


def import_seen(
    adapter: HarnessAdapter,
    seen_native_ids: frozenset[str],
    seen_stream_offsets: frozenset[str],
) -> None:
    """Seed a split adapter's dedupe state before session create.

    The split must import seen sets before ``resume`` so replayed native events
    are deduplicated at the source.
    """
    if isinstance(adapter, SplitStreamAdapter):
        adapter.import_seen(seen_native_ids, seen_stream_offsets)


def with_stream_start(state: ConversationState, adapter: HarnessAdapter) -> ConversationState:
    """``state`` with the cursor of the split session ``adapter`` just opened.

    Committed with the session's start, so a turn is reattachable from its
    first frame on: before, the cursor first appeared with the session's first
    event batch, and a proxy that stopped before that left a turn nothing
    could reattach to.
    """
    if isinstance(adapter, SplitStreamAdapter):
        cursor = adapter.split_cursor()
        if cursor is not None:
            return state.model_copy(update={"split_stream": cursor})
    return state


def continues_on_split(
    state: ConversationState, adapter: HarnessAdapter | None, *, now: datetime
) -> bool:
    """Whether the conversation's turn in flight is left for a reattach.

    Recovery would reattach to the split session the committed cursor names,
    and ``adapter``, that of the runtime this process holds for the
    conversation (None when it holds none), has that very session. A session
    installed by a harness switch, a rotation or a handoff has no cursor until
    its first event batch: the committed one then still names its predecessor,
    and the turn cannot be left.
    """
    committed = state.split_stream
    if committed is None or not turn_continues_on_split(state, now=now):
        return False
    if adapter is None:
        return True
    held = adapter.split_cursor() if isinstance(adapter, SplitStreamAdapter) else None
    return held is not None and held.session_id == committed.session_id


class SplitSessions:
    """The split sessions among a runtime manager's runtimes.

    It works on the manager's own runtimes, locks and recovery slots, and is
    reached as ``RuntimeManager.split_sessions``.
    """

    def __init__(
        self,
        runtimes: RuntimeManager,
        persistence: Persistence,
        policy: RuntimePolicy,
        clock: Callable[[], datetime],
    ) -> None:
        self._runtimes = runtimes
        self._persistence = persistence
        self._policy = policy
        self._clock = clock

    # ------------------------------------------------------------------
    # Taking a session over
    # ------------------------------------------------------------------

    async def reattach(
        self,
        conversation_id: UUID,
        owner_id: str,
        configuration: HarnessConfiguration,
        cursor: SplitStreamCursor,
        *,
        worker_id: str,
        fence: int,
    ) -> Reattach:
        """Take over the split session that outlived the conversation's previous owner.

        The harness never stopped, so nothing is resumed and no session event
        is committed: a new process row records this incarnation, and the event
        pump replays the split frames after ``cursor``.

        Only the split's own verdict gives a session up (see
        :class:`Reattach`). Whatever fails here instead (no runtime slot, a
        manager that is shutting down, a write that does not go through)
        leaves it as it was. A lost lease raises STALE_OWNER and a
        cancellation propagates, both after letting go of the session.
        """
        try:
            async with self._runtimes._recovery_slot(conversation_id):
                return await self._reattach_in_slot(
                    conversation_id, owner_id, configuration, cursor, worker_id, fence
                )
        except Exception as error:  # noqa: BLE001
            if isinstance(error, DomainError) and error.code is ErrorCode.STALE_OWNER:
                raise
            logger.warning(
                "conversation %s: its split session was not reattached to and is "
                "left as it was (%r)",
                conversation_id,
                error,
            )
            return Reattach.LEFT

    async def _reattach_in_slot(
        self,
        conversation_id: UUID,
        owner_id: str,
        configuration: HarnessConfiguration,
        cursor: SplitStreamCursor,
        worker_id: str,
        fence: int,
    ) -> Reattach:
        state = await self._persistence.get_worker_snapshot(conversation_id)
        binding = state.binding
        launch = binding.launch_snapshot if binding is not None else None
        adapter = self._runtimes._plan_launch(configuration=configuration).adapter
        if (
            binding is None
            or binding.id != cursor.binding_id
            or binding.kind != configuration.kind
            or launch is None
            or not isinstance(adapter, SplitStreamAdapter)
        ):
            # Another binding's cursor, no recorded launch, or a harness that
            # runs on no split: nothing here can continue from the cursor.
            await self._forget_cursor(conversation_id, "cursor names no session", worker_id, fence)
            return Reattach.GIVEN_UP
        adapter.import_seen(state.seen_native_ids, state.seen_stream_offsets)
        session = HarnessSession(
            conversation_id=conversation_id,
            binding_id=binding.id,
            kind=binding.kind,
            native_session_id=binding.native_session_id,
            model=configuration.model,
            mode=configuration.mode,
            effort=configuration.effort,
            session_model=binding.session_model,
        )
        process_record: ProcessRecord | None = None
        try:
            try:
                # Bounded: recovery reattaches before anything else, and a
                # split that accepts the stream but never answers must not
                # hold it up.
                await asyncio.wait_for(
                    adapter.reattach(session, configuration=configuration, cursor=cursor),
                    timeout=self._policy.start_resume_timeout,
                )
            except Exception as verdict:
                if not _nothing_to_continue(verdict):
                    raise
                # The cursor goes before the session: should clearing it fail,
                # the session is still there for whoever reads the cursor next.
                await self._forget_cursor(conversation_id, repr(verdict), worker_id, fence)
            else:
                process_record = await self._record_process(
                    conversation_id, binding.id, launch, worker_id, fence
                )
        except BaseException:
            # Interrupted (a shutdown, a lost lease) or failed here, which says
            # nothing about the session: it stays on its split, cursor and
            # all, for a later recovery or the conversation's next owner.
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    adapter.detach(), timeout=self._policy.graceful_close_timeout
                )
            raise
        if process_record is None:
            # A session the split cannot be told to close ends with its detach
            # grace, and a split closes a binding's previous session before it
            # starts another.
            await self._runtimes._rollback_adapter_startup(
                adapter,
                conversation_id=conversation_id,
                binding_id=binding.id,
                configuration=configuration,
            )
            return Reattach.GIVEN_UP
        self._runtimes._install_runtime(
            ManagedRuntime(
                conversation_id=conversation_id,
                owner_id=owner_id,
                adapter=adapter,
                session=session,
                process=None,
                process_record=process_record,
                launch=launch,
                lease=WorkerFence(worker_id=worker_id, fence=fence),
            )
        )
        return Reattach.ADOPTED

    async def _record_process(
        self,
        conversation_id: UUID,
        binding_id: UUID,
        launch: LaunchSnapshot,
        worker_id: str,
        fence: int,
    ) -> ProcessRecord:
        """Commit the process row of the incarnation that reattached.

        The reattach may have waited for the split while a client wrote to the
        conversation, so the row is committed on the state as it is now.
        """
        process_record = ProcessRecord(
            conversation_id=conversation_id,
            binding_id=binding_id,
            status=ProcessStatus.RUNNING,
            started_at=self._clock(),
        )
        lease = WorkerFence(worker_id=worker_id, fence=fence)

        async def commit(state: ConversationState) -> None:
            await self._persistence.commit_runtime_lifecycle(
                conversation_id,
                state.conversation.version,
                state,
                process_record,
                launch,
                (),
                lease=lease,
            )

        await self._commit_on_current_state(conversation_id, commit)
        return process_record

    async def _forget_cursor(
        self, conversation_id: UUID, given_up: str, worker_id: str, fence: int
    ) -> None:
        """Clear the committed cursor of a split session whose reattach is given up.

        With it gone from the store, recovery decides again as for a
        conversation that has no split session.
        """
        lease = WorkerFence(worker_id=worker_id, fence=fence)

        async def commit(state: ConversationState) -> None:
            logger.warning(
                "conversation %s: reattach to its split session given up (%s) cursor=%s",
                conversation_id,
                given_up,
                state.split_stream,
            )
            if state.split_stream is None:
                return
            await self._persistence.commit_runtime_lifecycle(
                conversation_id,
                state.conversation.version,
                state.model_copy(update={"split_stream": None}),
                None,
                None,
                (),
                lease=lease,
            )

        await self._commit_on_current_state(conversation_id, commit)

    async def _commit_on_current_state(
        self, conversation_id: UUID, commit: Callable[[ConversationState], Awaitable[None]]
    ) -> None:
        """Run ``commit`` on the conversation's state, again while its version moves."""
        for attempt in range(_COMMIT_ATTEMPTS):
            state = await self._persistence.get_worker_snapshot(conversation_id)
            try:
                await commit(state)
                return
            except DomainError as conflict:
                if (
                    conflict.code is not ErrorCode.OPTIMISTIC_CONFLICT
                    or attempt == _COMMIT_ATTEMPTS - 1
                ):
                    raise

    # ------------------------------------------------------------------
    # Letting a turn go on without this process
    # ------------------------------------------------------------------

    async def continues(
        self,
        conversation_id: UUID,
        *,
        state: ConversationState | None = None,
    ) -> bool:
        """Whether the conversation's turn in flight is left for a reattach (see
        :func:`continues_on_split`): what shutdown, lease loss and recovery ask."""
        managed = self._runtimes._runtimes.get(conversation_id)
        if state is None:
            state = await self._persistence.get_worker_snapshot(conversation_id)
        return continues_on_split(
            state, managed.adapter if managed is not None else None, now=self._clock()
        )

    async def let_go(self, conversation_id: UUID, *, reason: str) -> None:
        """Give up a runtime this worker may no longer own.

        A turn that continues on its split is left there for whoever holds the
        conversation's lease next, without a write; any other runtime is
        closed, as :meth:`RuntimeManager.close` does.
        """
        if not await self._detach_if_continuing(conversation_id):
            await self._runtimes.close(conversation_id, reason=reason)

    async def detach_continuing(self) -> None:
        """Let go of every runtime whose turn the next owner reattaches to.

        The harness runs in the split, not here, so a proxy that stops, or a
        worker that lost its lease, need not end its turn. Nothing is written.
        Call once the event pumps have stopped: the cursor committed with the
        last event batch is where the reattach resumes.
        """
        # At once, to fit the shutdown budget: what stays behind is closed.
        await asyncio.gather(
            *map(self._detach_if_continuing, self._runtimes._runtimes), return_exceptions=True
        )

    async def _detach_if_continuing(self, conversation_id: UUID) -> bool:
        """Drop the conversation's runtime without interrupting or closing its
        split session when its turn continues there; whether it did.

        Nothing is committed: the turn, its command and the process row stay
        as a crash would leave them, which is what recovery reattaches from.
        """
        async with self._runtimes._lock_for(conversation_id):
            managed = self._runtimes.get_runtime(conversation_id)
            if managed is None:
                return False
            adapter = managed.adapter
            if not isinstance(adapter, SplitStreamAdapter):
                return False
            try:
                continues = await self.continues(conversation_id)
            except Exception:  # noqa: BLE001
                # Letting go costs at most a session that expires with its
                # detach grace; closing could end a turn that still runs.
                continues = True
                logger.warning(
                    "conversation %s: could not tell whether its turn continues "
                    "on the split; leaving its session for the next owner",
                    conversation_id,
                    exc_info=True,
                )
            if not continues:
                return False
            logger.info(
                "conversation %s: leaving its turn running on the split for a reattach",
                conversation_id,
            )
            managed.begin_close()
            try:
                await asyncio.wait_for(adapter.detach(), self._policy.graceful_close_timeout)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "conversation %s: detaching from its split session failed",
                    conversation_id,
                    exc_info=True,
                )
            finally:
                # The split supervises the process from here on: terminating
                # it would end the session the turn continues on.
                await self._runtimes._teardown_runtime(managed, disposition=TEARDOWN_DETACH_SPLIT)
            return True

    # ------------------------------------------------------------------
    # An outdated sandbox
    # ------------------------------------------------------------------

    async def close_idle_sharing_sandbox(self, adapter: HarnessAdapter) -> None:
        """Close the idle runtimes whose sessions run in ``adapter``'s sandbox.

        The sandbox is outdated and is replaced once its split holds no
        session. A session that is merely open (a runtime waiting for its next
        turn until the idle reap) would hold that up for nothing: closing it
        costs a native resume. Runtimes with work in flight stay.
        """
        if not isinstance(adapter, SplitStreamAdapter):
            return
        for managed in list(self._runtimes._runtimes.values()):
            if not adapter.shares_sandbox(managed.adapter):
                continue
            try:
                await self._runtimes.close_idle(managed.conversation_id, reason="sandbox_outdated")
            except Exception as exc:  # noqa: BLE001
                if isinstance(exc, DomainError) and exc.code is ErrorCode.CONVERSATION_BUSY:
                    continue  # a turn or other work in flight
                logger.warning(
                    "conversation %s: closing its idle runtime in an outdated sandbox failed",
                    managed.conversation_id,
                    exc_info=True,
                )
