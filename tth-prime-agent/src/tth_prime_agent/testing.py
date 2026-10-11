"""Protocol-complete echo adapter for running the split without the real SDK.

Activate with ``TTH_SPLIT_ADAPTER_FACTORY=tth_prime_agent.testing:echo_adapter_factory``.
Each submitted turn emits started → assistant message ("echo: <prompt>") →
completed. A prompt carrying ``[echo-delay=N]`` keeps the turn in flight: the
first delta ("echo: ") is queued at once and the rest after N seconds, so tests
can interrupt the proxy mid-turn. Used by cross-process integration tests and
local development.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from uuid import UUID, uuid4

from tth_types.adapter import (
    HarnessInteractionRequest,
    HarnessSession,
    ResumeSessionRequest,
    StartSessionRequest,
    SteerRequest,
    TurnRequest,
)
from tth_types.enums import HarnessKind
from tth_types.events import (
    AssistantMessageCompletedPayload,
    AssistantMessageDeltaPayload,
    AssistantMessageStartedPayload,
    HarnessEvent,
    TurnCompletedPayload,
)
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessEffortInfo,
    HarnessModelInfo,
    InteractionAnswer,
)

_DELAY = re.compile(r"\[echo-delay=(\d+(?:\.\d+)?)\]\s*")


class EchoAdapter:
    kind = HarnessKind.PRIME_AGENT
    sdk_managed = True

    def __init__(self) -> None:
        self._queue: asyncio.Queue[HarnessEvent | HarnessInteractionRequest | None] = (
            asyncio.Queue()
        )
        self._seen: set[str] = set()
        self._session: HarnessSession | None = None
        self._delayed: set[asyncio.Task[None]] = set()

    def set_redaction_patterns(self, patterns: tuple[str, ...]) -> None:
        del patterns

    def import_seen(self, native_ids: frozenset[str], offsets: frozenset[str]) -> None:
        del offsets
        self._seen.update(native_ids)

    def export_seen(self) -> tuple[frozenset[str], frozenset[str]]:
        return frozenset(self._seen), frozenset()

    async def probe(self, config: HarnessConfiguration) -> HarnessCapabilities:
        del config
        return HarnessCapabilities(
            kind=HarnessKind.PRIME_AGENT,
            version="0.0.0+echo",
            supports_resume=True,
            supports_interrupt=True,
            models=(HarnessModelInfo(id="echo-model", label="Echo"),),
            efforts=(HarnessEffortInfo(id="high", label="High"),),
        )

    async def start(self, request: StartSessionRequest) -> HarnessSession:
        self._session = HarnessSession(
            conversation_id=request.conversation_id,
            binding_id=request.binding_id,
            kind=HarnessKind.PRIME_AGENT,
            native_session_id=str(uuid4()),
            model=request.configuration.model,
        )
        return self._session

    async def resume(self, request: ResumeSessionRequest) -> HarnessSession:
        self._session = HarnessSession(
            conversation_id=request.conversation_id,
            binding_id=request.binding_id,
            kind=HarnessKind.PRIME_AGENT,
            native_session_id=request.native_session_id,
        )
        return self._session

    async def submit(self, session: HarnessSession, request: TurnRequest) -> None:
        del session
        self._seen.add(f"echo-{request.turn_id}")
        message_id = uuid4()
        delay = _DELAY.search(request.prompt)
        prompt = _DELAY.sub("", request.prompt)
        # turn_started is proxy-owned; adapters emit only content and terminals.
        await self._queue.put(
            AssistantMessageStartedPayload(turn_id=request.turn_id, message_id=message_id)
        )
        if delay is None:
            await self._finish(request.turn_id, message_id, prompt, sequence=1)
            return
        await self._queue.put(
            AssistantMessageDeltaPayload(
                turn_id=request.turn_id, message_id=message_id, sequence=1, text="echo: "
            )
        )
        task = asyncio.create_task(
            self._finish(
                request.turn_id, message_id, prompt, sequence=2, after=float(delay.group(1))
            )
        )
        self._delayed.add(task)
        task.add_done_callback(self._delayed.discard)

    async def _finish(
        self,
        turn_id: UUID,
        message_id: UUID,
        prompt: str,
        *,
        sequence: int,
        after: float = 0.0,
    ) -> None:
        if after:
            await asyncio.sleep(after)
        text = f"echo: {prompt}"
        await self._queue.put(
            AssistantMessageDeltaPayload(
                turn_id=turn_id,
                message_id=message_id,
                sequence=sequence,
                text=text if sequence == 1 else prompt,
            )
        )
        await self._queue.put(
            AssistantMessageCompletedPayload(turn_id=turn_id, message_id=message_id, text=text)
        )
        await self._queue.put(TurnCompletedPayload(turn_id=turn_id, has_assistant_message=True))

    async def steer(self, session: HarnessSession, request: SteerRequest) -> bool:
        del session, request
        return False

    async def interrupt(self, session: HarnessSession) -> None:
        del session

    async def answer_interaction(self, session: HarnessSession, answer: InteractionAnswer) -> None:
        del session, answer

    def events(
        self, session: HarnessSession
    ) -> AsyncIterator[HarnessEvent | HarnessInteractionRequest]:
        del session

        async def _gen() -> AsyncIterator[HarnessEvent | HarnessInteractionRequest]:
            while True:
                item = await self._queue.get()
                if item is None:
                    return
                yield item

        return _gen()

    async def close(self, session: HarnessSession) -> None:
        del session
        for task in list(self._delayed):
            task.cancel()
        await self._queue.put(None)


def echo_adapter_factory() -> EchoAdapter:
    return EchoAdapter()


class SpawnEchoAdapter(EchoAdapter):
    """Echo adapter that also exercises the supervised-spawn path.

    ``build_argv`` runs a sleeping python child under the split's supervisor
    (point ``TALKTOHARNESSES_PRIME_AGENT_EXECUTABLE`` at a python interpreter).
    """

    sdk_managed = False

    def __init__(self) -> None:
        super().__init__()
        self.handle: object | None = None

    def build_argv(self, configuration: HarnessConfiguration) -> tuple[str, ...]:
        del configuration
        return ("-c", "import time; time.sleep(300)")

    def bind_process(self, handle: object) -> None:
        self.handle = handle


def spawn_echo_adapter_factory() -> SpawnEchoAdapter:
    return SpawnEchoAdapter()
