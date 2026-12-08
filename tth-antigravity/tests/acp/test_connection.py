"""AcpConnection correlation and lifecycle tests using a fake process."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import pytest
from tth_types.enums import ErrorCode
from tth_types.errors import DomainError

from tth_antigravity.acp.connection import AcpConnection
from tth_antigravity.acp.jsonrpc import JsonRpcRemoteError, ProtocolCloseError
from tth_antigravity.acp.protocol import antigravity_acp_protocol


class FakeProcess:
    def __init__(self) -> None:
        self.process_id = uuid4()
        self.stdin_writes: list[bytes] = []
        self._stdout_q: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._stdout_taken = False

    async def write_stdin(self, data: bytes) -> None:
        self.stdin_writes.append(data)

    def stdout(self) -> AsyncIterator[bytes]:
        if self._stdout_taken:
            raise RuntimeError("single consumer")
        self._stdout_taken = True

        async def _iter() -> AsyncIterator[bytes]:
            while True:
                item = await self._stdout_q.get()
                if item is None:
                    return
                yield item

        return _iter()

    async def feed(self, line: str) -> None:
        await self._stdout_q.put((line if line.endswith("\n") else line + "\n").encode())

    async def eof(self) -> None:
        await self._stdout_q.put(None)


@pytest.mark.asyncio
async def test_request_response_and_delivery() -> None:
    proc = FakeProcess()
    conn = AcpConnection(proc, protocol=antigravity_acp_protocol())  # type: ignore[arg-type]
    await conn.start()
    future, delivered = await conn.request("initialize", {"protocolVersion": 1})
    assert delivered is not None
    assert proc.stdin_writes
    await proc.feed('{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":1}}')
    result = await asyncio.wait_for(future, timeout=1)
    assert result["protocolVersion"] == 1
    await conn.close()


@pytest.mark.parametrize("option", [None, {}, {"id": "model", "type": "select", "options": [None]}])
async def test_configuration_notification_rejects_malformed_options(option: object) -> None:
    proc = FakeProcess()
    conn = AcpConnection(proc, protocol=antigravity_acp_protocol())  # type: ignore[arg-type]
    await conn.start()
    pending, _ = await conn.request("initialize", {"protocolVersion": 1})
    await proc.feed(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "s",
                    "update": {"sessionUpdate": "config_option_update", "configOptions": [option]},
                },
            }
        )
    )
    with pytest.raises(DomainError) as exc:
        await asyncio.wait_for(pending, 1)
    assert exc.value.code is ErrorCode.UNSUPPORTED_NATIVE_EVENT
    await conn.close()


async def test_configuration_notification_delivers_typed_options() -> None:
    from tth_antigravity.acp.jsonrpc import JsonRpcNotification
    from tth_antigravity.acp.schemas.antigravity_ext import (
        AntigravityConfigUpdateParams,
        AntigravitySelectConfigOption,
    )

    proc = FakeProcess()
    conn = AcpConnection(proc, protocol=antigravity_acp_protocol())  # type: ignore[arg-type]
    received: list[AntigravitySelectConfigOption] = []
    delivered = asyncio.Event()

    async def update(notification: JsonRpcNotification | AntigravityConfigUpdateParams) -> None:
        assert isinstance(notification, AntigravityConfigUpdateParams)
        received.extend(notification.update.configOptions)
        delivered.set()

    conn.set_session_update_handler(update)
    await conn.start()
    import sys

    validations = 0

    def count_validation(frame: Any, event: str, _arg: Any) -> None:
        nonlocal validations
        if (
            event == "call"
            and frame.f_code.co_name == "model_validate"
            and frame.f_locals.get("cls") is AntigravityConfigUpdateParams
        ):
            validations += 1

    previous_profile = sys.getprofile()
    sys.setprofile(count_validation)
    await proc.feed(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "s",
                    "update": {
                        "sessionUpdate": "config_option_update",
                        "configOptions": [
                            {
                                "id": "model",
                                "category": "model",
                                "type": "select",
                                "currentValue": "m",
                                "options": [{"name": "Model", "value": "m"}],
                            }
                        ],
                    },
                },
            }
        )
    )
    try:
        await asyncio.wait_for(delivered.wait(), 1)
    finally:
        sys.setprofile(previous_profile)
    assert validations == 1
    assert isinstance(received[0], AntigravitySelectConfigOption)
    assert received[0].currentValue == "m"
    await conn.close()


@pytest.mark.asyncio
async def test_jsonrpc_error_response() -> None:
    proc = FakeProcess()
    conn = AcpConnection(proc, protocol=antigravity_acp_protocol())  # type: ignore[arg-type]
    await conn.start()
    future, _ = await conn.request("session/prompt", {"sessionId": "s", "prompt": []})
    await proc.feed('{"jsonrpc":"2.0","id":1,"error":{"code":-32601,"message":"not found"}}')
    with pytest.raises(JsonRpcRemoteError) as exc:
        await asyncio.wait_for(future, timeout=1)
    assert exc.value.code == -32601
    await conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("response_id", [999, "1"])
@pytest.mark.parametrize(
    "response_body", ['"result":{}', '"error":{"code":-32603,"message":"stale error"}']
)
async def test_unmatched_response_does_not_fail_pending_request(
    response_id: int | str, response_body: str, caplog: pytest.LogCaptureFixture
) -> None:
    import json

    proc = FakeProcess()
    conn = AcpConnection(proc, protocol=antigravity_acp_protocol())  # type: ignore[arg-type]
    await conn.start()
    pending, _ = await conn.request("session/prompt", {"sessionId": "s", "prompt": []})
    await proc.feed('{"jsonrpc":"2.0","id":' + json.dumps(response_id) + "," + response_body + "}")
    await proc.feed('{"jsonrpc":"2.0","id":1,"result":{"stopReason":"end_turn"}}')
    assert await asyncio.wait_for(pending, timeout=1) == {"stopReason": "end_turn"}
    assert "Discarding ACP response with no pending request" in caplog.text
    await conn.close()


@pytest.mark.parametrize("retire", ["complete", "cancel_pending", "cancel_future"])
async def test_late_response_does_not_fail_next_request(
    retire: str, caplog: pytest.LogCaptureFixture
) -> None:
    proc = FakeProcess()
    conn = AcpConnection(proc, protocol=antigravity_acp_protocol())  # type: ignore[arg-type]
    await conn.start()
    previous, _ = await conn.request("session/prompt", {"sessionId": "s", "prompt": []})
    if retire == "complete":
        await proc.feed('{"jsonrpc":"2.0","id":1,"result":{"stopReason":"end_turn"}}')
        await asyncio.wait_for(previous, timeout=1)
    elif retire == "cancel_pending":
        assert conn.cancel_pending(1)
    else:
        previous.cancel()
    pending, _ = await conn.request("session/prompt", {"sessionId": "s", "prompt": []})
    await proc.feed('{"jsonrpc":"2.0","id":1,"result":{"stopReason":"cancelled"}}')
    await proc.feed('{"jsonrpc":"2.0","id":2,"result":{"stopReason":"end_turn"}}')
    assert await asyncio.wait_for(pending, timeout=1) == {"stopReason": "end_turn"}
    # A reply the caller has abandoned reads differently from one whose id was
    # never sent: only the former still has a pending entry to abandon.
    expected = "an abandoned request" if retire == "cancel_future" else "no pending request"
    assert f"Discarding ACP response with {expected}" in caplog.text
    await conn.close()


@pytest.mark.asyncio
async def test_eof_fails_pending() -> None:
    proc = FakeProcess()
    conn = AcpConnection(proc, protocol=antigravity_acp_protocol())  # type: ignore[arg-type]
    await conn.start()
    future, _ = await conn.request("initialize", {"protocolVersion": 1})
    await proc.eof()
    with pytest.raises(ProtocolCloseError):
        await asyncio.wait_for(future, timeout=1)
    await conn.close()


@pytest.mark.asyncio
async def test_close_is_idempotent() -> None:
    proc = FakeProcess()
    conn = AcpConnection(proc, protocol=antigravity_acp_protocol())  # type: ignore[arg-type]
    await conn.start()
    await conn.close()
    await conn.close()


@pytest.mark.asyncio
async def test_non_allowlisted_outbound_rejected() -> None:
    proc = FakeProcess()
    conn = AcpConnection(proc, protocol=antigravity_acp_protocol())  # type: ignore[arg-type]
    await conn.start()
    with pytest.raises(DomainError) as exc:
        await conn.request("x.ai/fs/list", {})
    assert exc.value.code is ErrorCode.UNSUPPORTED_NATIVE_EVENT
    await conn.close()


@pytest.mark.asyncio
async def test_inbound_permission_handler_may_respond_later() -> None:
    proc = FakeProcess()
    conn = AcpConnection(proc, protocol=antigravity_acp_protocol())  # type: ignore[arg-type]
    seen: list[object] = []

    async def handler(req: object) -> None:
        seen.append(req)
        # defer response
        return None

    conn.set_request_handler("session/request_permission", handler)
    await conn.start()
    await proc.feed('{"jsonrpc":"2.0","id":"p1","method":"session/request_permission","params":{}}')
    await asyncio.sleep(0.05)
    assert len(seen) == 1
    await conn.respond("p1", {"outcome": {"outcome": "cancelled"}})
    assert any(b"p1" in chunk for chunk in proc.stdin_writes)
    await conn.close()


@pytest.mark.asyncio
async def test_permission_request_rejects_unallowlisted_action_fields() -> None:
    proc = FakeProcess()
    conn = AcpConnection(proc, protocol=antigravity_acp_protocol())  # type: ignore[arg-type]

    async def handler(_req: object) -> None:
        return None

    conn.set_request_handler("session/request_permission", handler)
    await conn.start()
    pending, _ = await conn.request("initialize", {"protocolVersion": 1})
    await proc.feed(
        '{"jsonrpc":"2.0","id":"p1","method":"session/request_permission",'
        '"params":{"network":true}}'
    )
    with pytest.raises(DomainError) as exc:
        await asyncio.wait_for(pending, timeout=1)
    assert exc.value.code is ErrorCode.UNSUPPORTED_NATIVE_EVENT
    await conn.close()


@pytest.mark.asyncio
async def test_session_update_is_validated_with_strict_variant_schema() -> None:
    proc = FakeProcess()
    conn = AcpConnection(proc, protocol=antigravity_acp_protocol())  # type: ignore[arg-type]
    await conn.start()
    pending, _ = await conn.request("initialize", {"protocolVersion": 1})
    await proc.feed(
        '{"jsonrpc":"2.0","method":"session/update","params":'
        '{"sessionId":"s","update":{"sessionUpdate":"usage_update",'
        '"inputTokens":"not-an-integer"}}}'
    )
    with pytest.raises(DomainError) as exc:
        await asyncio.wait_for(pending, timeout=1)
    assert exc.value.code is ErrorCode.UNSUPPORTED_NATIVE_EVENT
    await conn.close()


@pytest.mark.asyncio
async def test_notify_respond_error_cancel_and_frame_faults() -> None:
    proc = FakeProcess()
    conn = AcpConnection(proc, protocol=antigravity_acp_protocol())  # type: ignore[arg-type]
    await conn.start()

    with pytest.raises(DomainError):
        await conn.notify("not/allowlisted", {})
    await conn.notify("session/cancel", {"sessionId": "s"})
    await conn.respond_error("e1", -32000, "nope", data={"x": 1})
    assert any(b"e1" in chunk for chunk in proc.stdin_writes)

    future, _ = await conn.request("initialize", {"protocolVersion": 1})
    assert conn.cancel_pending(1) is True
    assert conn.cancel_pending(1) is False
    with pytest.raises(asyncio.CancelledError):
        await future

    # Malformed frame content → protocol fault closes writes.
    await proc.feed("{not-json\n")
    await asyncio.sleep(0.05)
    with pytest.raises(DomainError):
        await conn.notify("session/cancel", {"sessionId": "s"})
    await conn.close()


@pytest.mark.asyncio
async def test_inbound_request_without_handler_and_control_notification() -> None:
    from tth_antigravity.acp.protocol import AcpProtocolConfig

    proc = FakeProcess()
    protocol = AcpProtocolConfig(
        outbound_methods=frozenset({"initialize"}),
        inbound_request_methods=frozenset({"session/request_permission"}),
        control_notifications=frozenset({"_x.ai/ping"}),
        request_validators={},
        parse_session_update=lambda notification: notification,
    )
    conn = AcpConnection(proc, protocol=protocol)  # type: ignore[arg-type]
    seen: list[str] = []

    async def control(note: object) -> None:
        seen.append(getattr(note, "method", ""))

    conn.set_notification_handler("_x.ai/ping", control)
    await conn.start()
    pending, _ = await conn.request("initialize", {"protocolVersion": 1})
    await proc.feed('{"jsonrpc":"2.0","method":"_x.ai/ping","params":{}}')
    await asyncio.sleep(0.02)
    assert seen == ["_x.ai/ping"]

    await proc.feed('{"jsonrpc":"2.0","id":"p1","method":"session/request_permission","params":{}}')
    with pytest.raises(DomainError) as exc:
        await asyncio.wait_for(pending, timeout=1)
    assert exc.value.code is ErrorCode.UNSUPPORTED_NATIVE_EVENT
    await conn.close()


@pytest.mark.asyncio
async def test_antigravity_protocol_allows_resume_config_and_close() -> None:

    proc = FakeProcess()
    conn = AcpConnection(proc, protocol=antigravity_acp_protocol())  # type: ignore[arg-type]
    await conn.start()
    with pytest.raises(DomainError) as exc:
        await conn.request(
            "session/load",
            {"sessionId": "s", "cwd": "/workspace", "mcpServers": []},
        )
    assert exc.value.code is ErrorCode.UNSUPPORTED_NATIVE_EVENT
    future, _ = await conn.request(
        "session/resume",
        {"sessionId": "s", "cwd": "/workspace", "mcpServers": []},
    )
    await proc.feed('{"jsonrpc":"2.0","id":1,"result":{"sessionId":"s","configOptions":[]}}')
    assert await future == {"sessionId": "s", "configOptions": []}
    future, _ = await conn.request(
        "session/set_config_option",
        {"sessionId": "s", "configId": "model", "value": "gemini-3.8-flash"},
    )
    await proc.feed('{"jsonrpc":"2.0","id":2,"result":{"configOptions":[]}}')
    assert await future == {"configOptions": []}
    future, _ = await conn.request("session/close", {"sessionId": "s"})
    await proc.feed('{"jsonrpc":"2.0","id":3,"result":{}}')
    assert await future == {}
    await conn.close()


@pytest.mark.asyncio
async def test_antigravity_elicitation_request_reaches_its_handler() -> None:
    from tth_antigravity.acp.protocol import antigravity_acp_protocol

    proc = FakeProcess()
    conn = AcpConnection(proc, protocol=antigravity_acp_protocol())  # type: ignore[arg-type]
    seen: list[Any] = []

    async def handler(request: Any) -> Any:
        seen.append(request.params)
        return {"action": "cancel"}

    conn.set_request_handler("elicitation/create", handler)
    await conn.start()
    await proc.feed(
        '{"jsonrpc":"2.0","id":"e1","method":"elicitation/create","params":'
        '{"sessionId":"s","toolCallId":"c","mode":"form","message":"q?",'
        '"requestedSchema":{"type":"object","properties":{"q1":{"type":"string",'
        '"title":"Pick","oneOf":[{"const":"1","title":"A"}]}}}}}'
    )
    for _ in range(50):
        if proc.stdin_writes:
            break
        await asyncio.sleep(0.01)
    assert seen and seen[0]["mode"] == "form"
    assert json.loads(proc.stdin_writes[-1]) == {
        "jsonrpc": "2.0",
        "id": "e1",
        "result": {"action": "cancel"},
    }
    await conn.close()


@pytest.mark.asyncio
async def test_antigravity_rejects_an_unallowlisted_elicitation_shape() -> None:
    from tth_antigravity.acp.protocol import antigravity_acp_protocol

    proc = FakeProcess()
    conn = AcpConnection(proc, protocol=antigravity_acp_protocol())  # type: ignore[arg-type]

    async def handler(_request: Any) -> Any:
        return {"action": "cancel"}

    conn.set_request_handler("elicitation/create", handler)
    await conn.start()
    pending, _ = await conn.request("session/prompt", {"sessionId": "s", "prompt": []})
    # A URL-mode elicitation is not a form agy was seen to send.
    await proc.feed(
        '{"jsonrpc":"2.0","id":"e2","method":"elicitation/create","params":'
        '{"sessionId":"s","mode":"url","url":"https://example.com"}}'
    )
    with pytest.raises(DomainError) as exc:
        await asyncio.wait_for(pending, timeout=1)
    assert exc.value.code is ErrorCode.UNSUPPORTED_NATIVE_EVENT
    await conn.close()


def test_fault_details_include_protocol_kind_without_logging_values() -> None:
    from tth_antigravity.acp.connection import _describe_fault_details

    assert _describe_fault_details({"kind": "tool_call"}) == "kind=tool_call"
    summary = _describe_fault_details(
        {
            "params": {
                "toolCall": {
                    "kind": "execute",
                    "rawInput": {
                        "variant": "UseTool",
                        "kind": "SECRET_KIND",
                        "content": "TOP SECRET",
                        "tool_input": {"kind": "SECRET_NESTED", "variant": "SECRET_VAR"},
                    },
                },
                "update": {
                    "sessionUpdate": "tool_call",
                    "kind": "edit",
                    "args": {"kind": "SECRET_ARG"},
                },
            }
        }
    )
    assert "params.toolCall.kind=execute" in summary
    assert "params.toolCall.rawInput.variant=UseTool" in summary
    assert "params.update.sessionUpdate=tool_call" in summary
    assert "params.update.kind=edit" in summary
    assert "params.toolCall.rawInput.kind" in summary
    assert "params.toolCall.rawInput.content" in summary
    assert "params.toolCall.rawInput.tool_input.kind" in summary
    assert "params.toolCall.rawInput.tool_input.variant" in summary
    assert "params.update.args.kind" in summary
    for secret in ("TOP SECRET", "SECRET_KIND", "SECRET_NESTED", "SECRET_VAR", "SECRET_ARG"):
        assert secret not in summary
