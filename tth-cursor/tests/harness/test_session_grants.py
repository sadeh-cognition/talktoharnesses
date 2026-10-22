"""``allow_session`` is held by the adapter and never selects a native "always" option."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from tth_types.adapter import HarnessInteractionRequest, HarnessSession
from tth_types.enums import ApprovalDecision
from tth_types.harness import ApprovalRequestPayload, InteractionAnswer

from tth_cursor.acp.grants import grant_key
from tth_cursor.harness.adapter import CursorAdapter

# The options Cursor Agent 2026.08.11 offered for a shell command, live.
OPTIONS = [
    {"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"},
    {"optionId": "allow-always", "name": "Allow always", "kind": "allow_always"},
    {"optionId": "reject-once", "name": "Reject", "kind": "reject_once"},
]


def _request(rpc_id: str, command: str, *, description: str = "") -> Any:
    raw: dict[str, Any] = {"command": command}
    if description:
        raw["description"] = description
    return SimpleNamespace(
        id=rpc_id,
        params={
            "sessionId": "native",
            "toolCall": {
                "toolCallId": f"call-{rpc_id}",
                "kind": "execute",
                "title": f"`{command}`",
                "rawInput": raw,
            },
            "options": OPTIONS,
        },
    )


def _adapter() -> tuple[CursorAdapter, HarnessSession, list[tuple[object, object]]]:
    adapter = CursorAdapter()
    adapter._normalizer.set_session("native")
    adapter._normalizer.begin_turn(uuid4())
    session = HarnessSession(
        conversation_id=uuid4(), binding_id=uuid4(), kind=adapter.kind, native_session_id="native"
    )
    adapter._session = session
    responded: list[tuple[object, object]] = []

    async def respond(rpc_id: object, result: object) -> None:
        responded.append((rpc_id, result))

    adapter._connection = SimpleNamespace(respond=respond)  # type: ignore[assignment]
    return adapter, session, responded


async def _ask(adapter: CursorAdapter, request: Any) -> HarnessInteractionRequest:
    assert await adapter._on_permission_request(request) is None
    published = adapter._event_q.get_nowait()
    assert isinstance(published, HarnessInteractionRequest)
    return published


def _selected(option_id: str) -> dict[str, object]:
    return {"outcome": {"outcome": "selected", "optionId": option_id}}


@pytest.mark.asyncio
async def test_allow_session_answers_once_and_allows_the_same_call_again() -> None:
    adapter, session, responded = _adapter()
    command = "python3 -c \"open('m.txt','a').write('x')\""
    asked = await _ask(adapter, _request("rpc-1", command))
    request = asked.payload.request
    assert isinstance(request, ApprovalRequestPayload)
    assert ApprovalDecision.ALLOW_SESSION in request.available_decisions
    await adapter.answer_interaction(
        session,
        InteractionAnswer(
            interaction_id=asked.payload.interaction_id, decision=ApprovalDecision.ALLOW_SESSION
        ),
    )
    # Never "allow-always": the provider would save it for every conversation.
    assert responded == [("rpc-1", _selected("allow-once"))]

    # The same call, with another description, is allowed without asking.
    again = await adapter._on_permission_request(
        _request("rpc-2", command, description="run it again")
    )
    assert again == _selected("allow-once")
    assert adapter._event_q.empty() and not adapter._pending_interactions

    # Another command still asks.
    await _ask(adapter, _request("rpc-3", "python3 -c \"open('other.txt','a').write('x')\""))


@pytest.mark.asyncio
async def test_other_answers_grant_nothing_and_deny_rejects_once() -> None:
    adapter, session, responded = _adapter()
    command = "ls"
    for rpc_id, decision in (
        ("rpc-1", ApprovalDecision.ALLOW_ONCE),
        ("rpc-2", ApprovalDecision.DENY),
    ):
        asked = await _ask(adapter, _request(rpc_id, command))
        await adapter.answer_interaction(
            session,
            InteractionAnswer(interaction_id=asked.payload.interaction_id, decision=decision),
        )
    assert responded == [("rpc-1", _selected("allow-once")), ("rpc-2", _selected("reject-once"))]
    await _ask(adapter, _request("rpc-3", command))


@pytest.mark.asyncio
async def test_a_new_adapter_holds_no_grants() -> None:
    adapter, session, _responded = _adapter()
    asked = await _ask(adapter, _request("rpc-1", "ls"))
    await adapter.answer_interaction(
        session,
        InteractionAnswer(
            interaction_id=asked.payload.interaction_id, decision=ApprovalDecision.ALLOW_SESSION
        ),
    )
    fresh, _session, _ = _adapter()
    await _ask(fresh, _request("rpc-2", "ls"))


def test_a_request_without_a_tool_call_grants_nothing() -> None:
    assert grant_key({"options": OPTIONS}) is None


@pytest.mark.asyncio
async def test_cancel_cancels_the_prompt_and_every_pending_request() -> None:
    adapter, session, responded = _adapter()
    calls: list[tuple[str, object]] = []

    async def respond(rpc_id: object, result: object) -> None:
        calls.append(("respond", rpc_id))
        responded.append((rpc_id, result))

    async def notify(method: str, params: object) -> None:
        calls.append((method, params))

    adapter._connection = SimpleNamespace(respond=respond, notify=notify)  # type: ignore[assignment]
    first = await _ask(adapter, _request("rpc-1", "ls"))
    await _ask(adapter, _request("rpc-2", "pwd"))
    await adapter.answer_interaction(
        session,
        InteractionAnswer(
            interaction_id=first.payload.interaction_id, decision=ApprovalDecision.CANCEL
        ),
    )
    # Cursor reads a cancelled permission alone as a rejection and goes on.
    cancelled = {"outcome": {"outcome": "cancelled"}}
    assert calls[0] == ("session/cancel", {"sessionId": "native"})
    assert sorted(responded) == [("rpc-1", cancelled), ("rpc-2", cancelled)]
    assert not adapter._pending_interactions


def test_a_call_without_a_known_input_grants_nothing() -> None:
    # Keyed on kind and title alone, a grant would cover the tool with any arguments.
    call = {"toolCallId": "call-1", "kind": "other", "title": "server: tool"}
    assert grant_key({"toolCall": call}) is None
    assert grant_key({"toolCall": {**call, "rawInput": {}}}) is None


@pytest.mark.asyncio
async def test_a_grant_covers_the_input_the_tool_call_reported() -> None:
    """Cursor's permission requests carry no rawInput; the tool call reported it."""
    adapter, session, _responded = _adapter()

    def request(rpc_id: str, call_id: str, query: str) -> Any:
        adapter._normalizer.on_session_update(
            {
                "sessionId": "native",
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": call_id,
                    "kind": "other",
                    "title": "server: tool",
                    "rawInput": {"query": query},
                },
            }
        )
        call = {"toolCallId": call_id, "kind": "other", "title": "server: tool"}
        return SimpleNamespace(
            id=rpc_id, params={"sessionId": "native", "toolCall": call, "options": OPTIONS}
        )

    asked = await _ask(adapter, request("rpc-1", "call-1", "a"))
    await adapter.answer_interaction(
        session,
        InteractionAnswer(
            interaction_id=asked.payload.interaction_id, decision=ApprovalDecision.ALLOW_SESSION
        ),
    )
    assert await adapter._on_permission_request(request("rpc-2", "call-2", "a")) == _selected(
        "allow-once"
    )
    await _ask(adapter, request("rpc-3", "call-3", "b"))
