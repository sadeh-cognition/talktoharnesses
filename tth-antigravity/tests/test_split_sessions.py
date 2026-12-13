"""Split session lifecycle over HTTP: detach, reattach and replay.

Vendored identically into every split (see scripts/check_split_drift.py).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest
from django.test import AsyncClient
from tth_types.harness import HarnessConfiguration
from tth_types.split_api import (
    FRAME_END,
    FRAME_HARNESS_EVENT,
    CreateSessionRequest,
    SessionCreated,
    SplitError,
)

from tth_antigravity.service import KIND
from tth_antigravity.sessions import get_session_store

if TYPE_CHECKING:
    from tests.conftest import FakeAdapter


def _request(working_directory: str) -> CreateSessionRequest:
    return CreateSessionRequest(
        mode="start",
        conversation_id=uuid4(),
        binding_id=uuid4(),
        configuration=HarnessConfiguration(kind=KIND, working_directory=working_directory),
        adapter_version="test",
    )


async def _create(client: AsyncClient, request: CreateSessionRequest) -> SessionCreated:
    response = await client.post(
        "/v1/sessions", data=request.model_dump_json(), content_type="application/json"
    )
    assert response.status_code == 201, response.content
    return SessionCreated.model_validate_json(response.content)


async def _settle() -> None:
    for _ in range(3):
        await asyncio.sleep(0)


async def test_streaming_an_unknown_session_is_not_found(fake_adapter: FakeAdapter) -> None:
    response = await AsyncClient().get(f"/v1/sessions/{uuid4()}/events?after=0")

    assert response.status_code == 404


async def test_a_dropped_stream_detaches_the_session_until_the_grace_period_ends(
    fake_adapter: FakeAdapter, tmp_path: Any
) -> None:
    client = AsyncClient()
    sid = (await _create(client, _request(str(tmp_path)))).session_id
    store = get_session_store()
    store._policy = store._policy.model_copy(update={"detach_grace": 0.05})
    await store.get(sid).enqueue(FRAME_HARNESS_EVENT, "{}")
    response: Any = await client.get(f"/v1/sessions/{sid}/events")
    content: AsyncIterator[bytes] = response.streaming_content

    await anext(content)
    response.close()
    await _settle()

    # The harness keeps running so a restarted proxy can reattach.
    entry = store.get(sid)
    assert (entry.expiry is not None, entry.last_sent_id) == (True, 1)
    assert not fake_adapter.closed

    await asyncio.sleep(0.1)
    assert len(store) == 0
    assert fake_adapter.closed


async def test_a_stream_that_delivered_the_end_frame_closes_the_session(
    fake_adapter: FakeAdapter, tmp_path: Any
) -> None:
    client = AsyncClient()
    sid = (await _create(client, _request(str(tmp_path)))).session_id
    store = get_session_store()
    await store.get(sid).enqueue(FRAME_END, "{}")
    response: Any = await client.get(f"/v1/sessions/{sid}/events")
    content: AsyncIterator[bytes] = response.streaming_content

    await anext(content)
    response.close()
    await _settle()

    # Nothing is left to reattach for, so the session closes without a grace period.
    assert len(store) == 0
    assert fake_adapter.closed


async def test_reattach_replays_the_frames_after_the_cursor(
    fake_adapter: FakeAdapter, tmp_path: Any
) -> None:
    client = AsyncClient()
    sid = (await _create(client, _request(str(tmp_path)))).session_id
    store = get_session_store()
    for _ in range(3):
        await store.get(sid).enqueue(FRAME_HARNESS_EVENT, "{}")
    first: Any = await client.get(f"/v1/sessions/{sid}/events")
    first_content: AsyncIterator[bytes] = first.streaming_content
    for _ in range(3):
        await anext(first_content)
    first.close()
    await _settle()

    # The proxy committed frame 1 before it died; frames 2 and 3 come again.
    again: Any = await client.get(f"/v1/sessions/{sid}/events?after=1")
    again_content: AsyncIterator[bytes] = again.streaming_content
    replayed = [await anext(again_content), await anext(again_content)]

    assert [frame.split(b"\n")[1] for frame in replayed] == [b"id: 2", b"id: 3"]
    assert store.get(sid).expiry is None
    again.close()
    await store.close(sid)


@pytest.mark.parametrize(("sent", "after"), [(0, 5), (3, 0), (0, -1)])
async def test_reattach_after_a_cursor_the_split_cannot_serve_is_refused(
    fake_adapter: FakeAdapter, tmp_path: Any, sent: int, after: int
) -> None:
    client = AsyncClient()
    sid = (await _create(client, _request(str(tmp_path)))).session_id
    store = get_session_store()
    # Frames sent before the cursor but no longer retained cannot be replayed.
    store.get(sid).last_sent_id = sent

    response = await client.get(f"/v1/sessions/{sid}/events?after={after}")

    assert response.status_code == 409
    assert SplitError.model_validate_json(response.content).code == "invalid_cursor"
    await store.close(sid)


async def test_a_new_session_for_the_same_binding_replaces_the_orphan(
    fake_adapter: FakeAdapter, tmp_path: Any
) -> None:
    client = AsyncClient()
    request = _request(str(tmp_path))
    first = await _create(client, request)
    second_request = request.model_copy(update={"session_id": uuid4()})

    second = await _create(client, second_request)

    assert second.session_id == second_request.session_id
    assert len(get_session_store()) == 1
    assert (await client.delete(f"/v1/sessions/{first.session_id}")).status_code == 404
    await get_session_store().close(second.session_id)


def _turn() -> str:
    from tth_types.adapter import TurnRequest

    return TurnRequest(turn_id=uuid4(), command_id=uuid4(), prompt="hello").model_dump_json()


@pytest.mark.parametrize("failure", [False, True])
async def test_duplicate_turn_replays_original_outcome(
    fake_adapter: FakeAdapter, tmp_path: Any, monkeypatch: pytest.MonkeyPatch, failure: bool
) -> None:
    from tth_types.adapter import TurnRequest
    from tth_types.enums import ErrorCode
    from tth_types.errors import DomainError

    calls = 0

    async def submit_once(session: Any, request: TurnRequest) -> None:
        nonlocal calls
        calls += 1
        if failure:
            raise DomainError(ErrorCode.CONVERSATION_BUSY, "a turn is already running")

    monkeypatch.setattr(fake_adapter, "submit", submit_once)
    client = AsyncClient()
    sid = (await _create(client, _request(str(tmp_path)))).session_id
    turn = _turn()
    for _ in range(2):
        response = await client.post(
            f"/v1/sessions/{sid}/turns", data=turn, content_type="application/json"
        )
        assert response.status_code == (409 if failure else 204)
    assert calls == 1
    # The next turn reaches the harness.
    response = await client.post(
        f"/v1/sessions/{sid}/turns", data=_turn(), content_type="application/json"
    )
    assert response.status_code == (409 if failure else 204)
    assert calls == 2
    await get_session_store().close(sid, reason="closed")


async def test_changed_duplicate_turn_is_refused(
    fake_adapter: FakeAdapter, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tth_types.adapter import TurnRequest
    from tth_types.enums import ErrorCode

    submitted: list[TurnRequest] = []

    async def record(session: Any, request: TurnRequest) -> None:
        submitted.append(request)

    monkeypatch.setattr(fake_adapter, "submit", record)
    client = AsyncClient()
    sid = (await _create(client, _request(str(tmp_path)))).session_id
    turn = TurnRequest.model_validate_json(_turn())
    path = f"/v1/sessions/{sid}/turns"
    response = await client.post(path, data=turn.model_dump_json(), content_type="application/json")
    assert response.status_code == 204
    changed = turn.model_copy(update={"prompt": "something else"})
    response = await client.post(
        path, data=changed.model_dump_json(), content_type="application/json"
    )
    assert response.status_code == 409
    assert (
        SplitError.model_validate_json(response.content).code
        == ErrorCode.IDEMPOTENCY_CONFLICT.value
    )
    assert submitted == [turn]
    await get_session_store().close(sid, reason="closed")


async def test_closing_a_session_cancels_its_turn_delivery(
    fake_adapter: FakeAdapter, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tth_types.adapter import TurnRequest

    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def hanging_submit(session: Any, request: TurnRequest) -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(fake_adapter, "submit", hanging_submit)
    client = AsyncClient()
    sid = (await _create(client, _request(str(tmp_path)))).session_id
    entry = get_session_store().get(sid)
    caller = asyncio.create_task(entry.submit(TurnRequest.model_validate_json(_turn())))
    await asyncio.wait_for(entered.wait(), 1)

    await get_session_store().close(sid, reason="closed")

    assert cancelled.is_set()
    with pytest.raises(asyncio.CancelledError):
        await caller


@pytest.mark.parametrize("failure", [False, True])
async def test_duplicate_answer_replays_original_outcome(
    fake_adapter: FakeAdapter, tmp_path: Any, monkeypatch: pytest.MonkeyPatch, failure: bool
) -> None:
    from tth_types.enums import ErrorCode
    from tth_types.errors import DomainError
    from tth_types.harness import InteractionAnswer

    calls = 0

    async def answer_once(session: Any, answer: InteractionAnswer) -> None:
        nonlocal calls
        calls += 1
        if failure:
            raise DomainError(ErrorCode.INVALID_STATE, "approval decision unavailable")

    monkeypatch.setattr(fake_adapter, "answer_interaction", answer_once)
    client = AsyncClient()
    sid = (await _create(client, _request(str(tmp_path)))).session_id
    answer = InteractionAnswer(interaction_id=uuid4())
    path = f"/v1/sessions/{sid}/answers"
    for _ in range(2):
        response = await client.post(
            path, data=answer.model_dump_json(), content_type="application/json"
        )
        assert response.status_code == (422 if failure else 204)
        if failure:
            assert (
                SplitError.model_validate_json(response.content).code
                == ErrorCode.INVALID_STATE.value
            )
    assert calls == 1
    await get_session_store().close(sid, reason="closed")


async def test_answer_delivery_survives_a_lost_http_caller(
    fake_adapter: FakeAdapter, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tth_types.harness import InteractionAnswer

    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def slow_answer(session: Any, answer: InteractionAnswer) -> None:
        nonlocal calls
        calls += 1
        entered.set()
        await release.wait()

    monkeypatch.setattr(fake_adapter, "answer_interaction", slow_answer)
    client = AsyncClient()
    sid = (await _create(client, _request(str(tmp_path)))).session_id
    entry = get_session_store().get(sid)
    answer = InteractionAnswer(interaction_id=uuid4())
    caller = asyncio.create_task(entry.answer_interaction(answer))
    await asyncio.wait_for(entered.wait(), 1)
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    release.set()
    response = await client.post(
        f"/v1/sessions/{sid}/answers",
        data=answer.model_dump_json(),
        content_type="application/json",
    )
    assert response.status_code == 204
    assert calls == 1
    await get_session_store().close(sid, reason="closed")


async def test_changed_duplicate_answer_is_refused(
    fake_adapter: FakeAdapter, tmp_path: Any
) -> None:
    from tth_types.enums import ApprovalDecision, ErrorCode
    from tth_types.harness import InteractionAnswer

    client = AsyncClient()
    sid = (await _create(client, _request(str(tmp_path)))).session_id
    answer = InteractionAnswer(interaction_id=uuid4(), decision=ApprovalDecision.ALLOW_ONCE)
    path = f"/v1/sessions/{sid}/answers"
    response = await client.post(
        path, data=answer.model_dump_json(), content_type="application/json"
    )
    assert response.status_code == 204
    changed = answer.model_copy(update={"decision": ApprovalDecision.DENY})
    response = await client.post(
        path, data=changed.model_dump_json(), content_type="application/json"
    )
    assert response.status_code == 409
    assert (
        SplitError.model_validate_json(response.content).code
        == ErrorCode.IDEMPOTENCY_CONFLICT.value
    )
    assert len(fake_adapter.answers) == 1
    await get_session_store().close(sid, reason="closed")


async def test_duplicate_release_stream_does_not_orphan_expiry_task(
    fake_adapter: FakeAdapter, tmp_path: Any
) -> None:
    del fake_adapter
    client = AsyncClient()
    sid = (await _create(client, _request(str(tmp_path)))).session_id
    store = get_session_store()
    entry, _ = store.attach_stream(sid)
    await store.release_stream(sid)
    first_expiry = entry.expiry
    assert first_expiry is not None
    # A duplicate release while already detached must keep the existing expiry task.
    await store.release_stream(sid)
    assert entry.expiry is first_expiry
    assert not first_expiry.cancelled()
    await store.close(sid, reason="closed")


async def test_closed_session_entry_cannot_transition_out_of_closed(
    fake_adapter: FakeAdapter, tmp_path: Any
) -> None:
    del fake_adapter
    client = AsyncClient()
    sid = (await _create(client, _request(str(tmp_path)))).session_id
    store = get_session_store()
    entry = store.get(sid)
    await store.close(sid, reason="closed")
    assert entry.closed

    entry.attach()
    assert entry.closed
    assert not entry.stream_attached

    expiry = asyncio.create_task(asyncio.sleep(60))
    entry.detach(expiry)
    assert entry.closed
    assert entry.expiry is None
    await asyncio.gather(expiry, return_exceptions=True)
    assert expiry.cancelled()
