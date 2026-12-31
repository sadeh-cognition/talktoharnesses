"""The fork route, over HTTP against the Django persistence."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from django.contrib.auth import get_user_model
from django.test import Client
from tests.http_service import install_service, json_request
from tests.phase8_fixtures import commit_turn
from tests.runtime.fakes import FakeAdapter
from tests.worker_fixtures import mark_worker_ready

from talktoharnesses.application.service import TalkToHarnessesService
from talktoharnesses.django.auth import (
    authenticate_bearer_sync,
    issue_token_sync,
    owner_id_for_user,
)
from talktoharnesses.django.persistence import DjangoPersistence
from talktoharnesses.domain import HarnessConfiguration, HarnessKind
from talktoharnesses.domain.enums import TurnStatus
from talktoharnesses.domain.events import HarnessEvent, TurnCompletedPayload
from talktoharnesses.providers.adapter import HarnessSession, TurnRequest
from talktoharnesses.providers.registry import AdapterRegistry


def _now() -> datetime:
    return datetime(2026, 8, 8, 16, 0, 0, tzinfo=UTC)


class _SeededAdapter(FakeAdapter):
    """Starts a session and takes the copied history, as a fork needs."""

    sdk_managed = True
    kind = HarnessKind.GROK


@pytest.fixture
def service(db: Any) -> Iterator[TalkToHarnessesService]:
    registry = AdapterRegistry()
    registry.register(HarnessKind.GROK, _SeededAdapter)  # type: ignore[arg-type]
    yield from install_service(registry, clock=_now, worker_id="test", prepare=mark_worker_ready)


@pytest.fixture
def auth_header(db: Any) -> str:
    User: Any = get_user_model()
    user = User.objects.create_user(username="fork-user", password="x")
    return f"Bearer {issue_token_sync(user).token}"


def _fork(client: Client, conversation_id: UUID, payload: dict[str, Any], **headers: str) -> Any:
    post: Any = client.post
    return post(
        f"/api/v1/conversations/{conversation_id}/fork",
        data=json.dumps(payload),
        content_type="application/json",
        **headers,
    )


@pytest.mark.django_db
def test_fork_route_makes_a_conversation_with_the_sources_history(
    service: TalkToHarnessesService, auth_header: str, tmp_path: Any
) -> None:
    owner = owner_id_for_user(authenticate_bearer_sync(auth_header))

    async def setup() -> tuple[UUID, UUID]:
        harness = await service.create_harness(
            owner,
            name="h",
            configuration=HarnessConfiguration(
                kind=HarnessKind.GROK, working_directory=str(tmp_path)
            ),
        )
        snapshot = await service.create_conversation(owner, harness.id)
        persistence = DjangoPersistence()
        state = await persistence.get_snapshot(snapshot.detail.conversation.id, owner)
        await commit_turn(
            persistence,
            state,
            prompt="build the thing",
            key="t1",
            now=_now(),
            assistant_text="done",
        )
        return harness.id, snapshot.detail.conversation.id

    harness_id, source_id = async_to_sync(setup)()
    client = Client()

    forked = _fork(
        client,
        source_id,
        {"harness_id": str(harness_id), "approval_subject": "person:1"},
        HTTP_AUTHORIZATION=auth_header,
        HTTP_IDEMPOTENCY_KEY="fork-1",
    )

    assert forked.status_code == 201, forked.content
    detail = forked.json()["detail"]
    fork_id = detail["conversation"]["id"]
    assert fork_id != str(source_id)
    assert detail["conversation"]["approval_subject"] == "person:1"
    assert detail["conversation"]["title_manual"] is None
    assert detail["conversation"]["title_derived"] == "build the thing"
    # Copied rows arrive in canonical conversation-wide order directly.
    assert [
        (message["order_index"], message["role"], message["text"]) for message in detail["messages"]
    ] == [
        (1, "user", "build the thing"),
        (2, "assistant", "done"),
    ]
    # Its turn is its own and marked copied.
    (turn,) = detail["turns"]
    assert turn["copied"] is True
    source = client.get(f"/api/v1/conversations/{source_id}", HTTP_AUTHORIZATION=auth_header)
    assert turn["id"] not in {item["id"] for item in source.json()["detail"]["turns"]}
    assert len(source.json()["detail"]["messages"]) == 2

    # A repeated request with the same payload answers with the same fork.
    again = _fork(
        client,
        source_id,
        {"harness_id": str(harness_id), "approval_subject": "person:1"},
        HTTP_AUTHORIZATION=auth_header,
        HTTP_IDEMPOTENCY_KEY="fork-1",
    )
    assert again.status_code == 201
    assert again.json()["detail"]["conversation"]["id"] == fork_id

    # Reusing the key with a different or omitted approval_subject is a conflict.
    mismatch = _fork(
        client,
        source_id,
        {"harness_id": str(harness_id)},
        HTTP_AUTHORIZATION=auth_header,
        HTTP_IDEMPOTENCY_KEY="fork-1",
    )
    assert mismatch.status_code == 409
    assert mismatch.json()["code"] == "idempotency_conflict"

    # Up to one of its turns, named by its id.
    (source_turn,) = source.json()["detail"]["turns"]
    assert detail["fork_through_turn_id"] is None
    assert detail["fork_last_copied_turn_id"] == source_turn["id"]
    # Reusing the whole-chat key with an explicit through_turn_id conflicts.
    through_conflict = _fork(
        client,
        source_id,
        {
            "harness_id": str(harness_id),
            "approval_subject": "person:1",
            "through_turn_id": source_turn["id"],
        },
        HTTP_AUTHORIZATION=auth_header,
        HTTP_IDEMPOTENCY_KEY="fork-1",
    )
    assert through_conflict.status_code == 409
    assert through_conflict.json()["code"] == "idempotency_conflict"

    up_to = _fork(
        client,
        source_id,
        {"harness_id": str(harness_id), "through_turn_id": source_turn["id"]},
        HTTP_AUTHORIZATION=auth_header,
        HTTP_IDEMPOTENCY_KEY="fork-turn",
    )
    assert up_to.status_code == 201, up_to.content
    assert len(up_to.json()["detail"]["messages"]) == 2
    assert up_to.json()["detail"]["fork_through_turn_id"] == source_turn["id"]
    assert up_to.json()["detail"]["fork_last_copied_turn_id"] == source_turn["id"]
    # Reusing the partial-fork key for a whole-chat fork conflicts.
    whole_conflict = _fork(
        client,
        source_id,
        {"harness_id": str(harness_id)},
        HTTP_AUTHORIZATION=auth_header,
        HTTP_IDEMPOTENCY_KEY="fork-turn",
    )
    assert whole_conflict.status_code == 409
    assert whole_conflict.json()["code"] == "idempotency_conflict"
    other_turn = _fork(
        client,
        source_id,
        {"harness_id": str(harness_id), "through_turn_id": str(uuid4())},
        HTTP_AUTHORIZATION=auth_header,
    )
    assert other_turn.status_code == 404

    unknown = _fork(
        client, uuid4(), {"harness_id": str(harness_id)}, HTTP_AUTHORIZATION=auth_header
    )
    assert unknown.status_code == 404
    assert unknown.json()["code"] == "not_found"
    assert _fork(client, source_id, {"harness_id": str(harness_id)}).status_code == 401


class _LiveForkAdapter(FakeAdapter):
    """Holds the adopted session's stream open and completes each live turn."""

    sdk_managed = True
    kind = HarnessKind.GROK

    def __init__(self) -> None:
        super().__init__()
        self._events: asyncio.Queue[HarnessEvent | None] = asyncio.Queue()

    async def submit(self, session: HarnessSession, request: TurnRequest) -> None:
        await super().submit(session, request)
        await self._events.put(
            TurnCompletedPayload(turn_id=request.turn_id, terminal_reason="end_turn")
        )

    def events(self, session: HarnessSession) -> AsyncIterator[HarnessEvent]:
        del session

        async def _gen() -> AsyncIterator[HarnessEvent]:
            while True:
                event = await self._events.get()
                if event is None:
                    return
                yield event

        return _gen()

    async def close(self, session: HarnessSession) -> None:
        await super().close(session)
        await self._events.put(None)


@pytest.fixture
def live_service(db: Any) -> Iterator[TalkToHarnessesService]:
    registry = AdapterRegistry()
    registry.register(HarnessKind.GROK, _LiveForkAdapter)  # type: ignore[arg-type]
    yield from install_service(registry, clock=_now, worker_id="test", prepare=mark_worker_ready)


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_first_turn_completes_after_the_fork_request_returns(
    live_service: TalkToHarnessesService, auth_header: str, tmp_path: Any
) -> None:
    owner = await sync_to_async(
        lambda: owner_id_for_user(authenticate_bearer_sync(auth_header)),
        thread_sensitive=True,
    )()
    try:
        harness = await live_service.create_harness(
            owner,
            name="fork",
            configuration=HarnessConfiguration(
                kind=HarnessKind.GROK, working_directory=str(tmp_path)
            ),
        )
        source = await live_service.create_conversation(owner, harness.id)
        # The sync client runs the async view on this loop, but its database
        # executor ends with the request, just as with synchronous middleware.
        response = await sync_to_async(json_request)(
            Client(),
            "post",
            f"/api/v1/conversations/{source.detail.conversation.id}/fork",
            {"harness_id": str(harness.id)},
            HTTP_AUTHORIZATION=auth_header,
        )
        assert response.status_code == 201, response.content
        fork_id = UUID(response.json()["detail"]["conversation"]["id"])

        submitted = await live_service.submit_turn(
            owner, fork_id, prompt="hello", idempotency_key="first"
        )
        claimed = await live_service._persistence.claim_commands("test", 8, lease_duration=30.0)
        selected = next(item for item in claimed if item.command.id == submitted.command.id)
        live_service.processor.set_fence(fork_id, selected.fence)
        await asyncio.wait_for(
            live_service.processor._execute_command(selected.command), timeout=5.0
        )

        for _ in range(100):
            fork = await live_service.get_conversation(owner, fork_id)
            if fork.detail.turns and fork.detail.turns[-1].status is TurnStatus.COMPLETED:
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("first turn after fork did not complete")
    finally:
        await live_service.processor.stop()
        await live_service._runtime.shutdown()
