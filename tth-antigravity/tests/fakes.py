"""A scripted fake ``agy acp`` process and the adapter contract suite's factories.

The fake speaks the ACP shapes agy 1.4.12 sent (see ``tests/fixtures``): select
``configOptions`` for ``model`` and ``thought_level``, ``-32000`` until a login,
agy's tool-call variant, ``session/request_permission`` and ``elicitation/create``
reverse requests, and ``session/resume`` (reattaching without replaying history).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from tth_types.adapter import HarnessAdapter
from tth_types.enums import HarnessKind
from tth_types.harness import HarnessCapabilities, HarnessConfiguration

from tth_antigravity.harness.adapter import AntigravityAdapter
from tth_antigravity.runtime.process_bound import ProcessBoundAdapter

AGY_VERSION = "1.4.12"
AGENT_NAME = "Antigravity ACP Server"

MODELS: tuple[tuple[str, str], ...] = (
    ("gemini-4-argon", "Gemini 4 Argon"),
    ("gemini-3.8-flash", "Gemini 3.8 Flash"),
)
THOUGHT_LEVELS: tuple[tuple[str, str], ...] = (
    ("low", "Low"),
    ("medium", "Medium"),
    ("high", "High"),
)
MODES: tuple[tuple[str, str], ...] = (
    ("default", "Default"),
    ("accept-edits", "Accept edits"),
    ("auto", "Auto"),
    ("plan", "Plan"),
)


@dataclass
class Notify:
    """Send one ``session/update`` with this ``update``."""

    update: dict[str, Any]


@dataclass
class Ask:
    """Send a reverse request and wait for the client's answer."""

    method: str
    params: dict[str, Any]


@dataclass
class Finish:
    """Answer the prompt."""

    stop_reason: str = "end_turn"
    usage: dict[str, Any] | None = None


@dataclass
class Hang:
    """Leave the prompt unanswered until ``session/cancel``."""


Step = Notify | Ask | Finish | Hang


def text(chunk: str) -> Notify:
    return Notify(
        {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": chunk}}
    )


def run_command_call(call_id: str, command: str, *, summary: str = "Run it") -> dict[str, Any]:
    args = {
        "CommandLine": command,
        "IsDaemon": False,
        "WaitMsBeforeAsync": 5000,
        "toolSummary": summary,
    }
    return {
        "sessionUpdate": "tool_call",
        "toolCallId": call_id,
        "name": "run_command",
        "args": args,
        "status": "pending",
        "kind": "execute",
        "title": command,
        "rawInput": args,
    }


def permission(session_id: str, call: dict[str, Any]) -> Ask:
    return Ask(
        "session/request_permission",
        {
            "sessionId": session_id,
            "toolCall": call,
            "options": [
                {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                {"optionId": "deny", "name": "Deny", "kind": "reject_once"},
            ],
        },
    )


def color_question(session_id: str, call_id: str = "call_q") -> Ask:
    return Ask(
        "elicitation/create",
        {
            "sessionId": session_id,
            "toolCallId": call_id,
            "mode": "form",
            "message": "The agent has 2 questions.",
            "requestedSchema": {
                "type": "object",
                "properties": {
                    "q1": {
                        "type": "string",
                        "title": "Pick a color",
                        "oneOf": [
                            {"const": "1", "title": "(Recommended) Red"},
                            {"const": "2", "title": "Blue"},
                        ],
                    },
                    "q1_other": {
                        "type": "string",
                        "title": "Other",
                        "description": "Optional free-form answer to: Pick a color",
                    },
                    "q2": {
                        "type": "array",
                        "title": "Pick fruits",
                        "items": {
                            "anyOf": [
                                {"const": "1", "title": "Apple"},
                                {"const": "2", "title": "Pear"},
                                {"const": "3", "title": "Plum"},
                            ]
                        },
                    },
                },
            },
        },
    )


@dataclass
class FakeAgyProcess:
    """In-memory ``agy acp`` behind the ProcessHandle surface the adapter uses."""

    session_id: str = field(default_factory=lambda: f"{uuid4()}")
    agent_name: str = AGENT_NAME
    agent_version: str = AGY_VERSION
    load_session: bool = True
    resume_session: bool = True
    # Until ``authenticate``, session requests fail with -32000.
    requires_auth: bool = False
    # Prompt text -> scripted steps; unscripted prompts answer "ok" and end.
    script: dict[str, list[Step]] = field(default_factory=dict)
    # Idle updates emitted right after session/resume answers (e.g.
    # available_commands_update, session_info_update, config_option_update).
    resume_updates: list[dict[str, Any]] = field(default_factory=list)
    model: str = "gemini-4-argon"
    thought_level: str = "medium"
    modes: tuple[tuple[str, str], ...] = ()
    mode: str = "default"

    def __post_init__(self) -> None:
        self.process_id = uuid4()
        self.pid = 4242
        self.returncode: int | None = None
        self.forced = False
        self.forced_reason: str | None = None
        self.stderr_truncated = False
        self.retained_stderr_bytes = 0
        self.redacted_stderr_tail = ""
        self.requests: list[dict[str, Any]] = []
        self.responses: list[dict[str, Any]] = []
        self.notifications: list[dict[str, Any]] = []
        self._stdout_q: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._stdout_taken = False
        self._answers: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._cancelled = asyncio.Event()
        self._next_reverse_id = 0
        self._authenticated = False

    # -- ProcessHandle surface ------------------------------------------------

    async def write_stdin(self, data: bytes) -> None:
        line = data.decode("utf-8").strip()
        if not line:
            return
        msg = json.loads(line)
        if "method" in msg and "id" in msg:
            self.requests.append(msg)
            asyncio.create_task(self._serve(msg))
        elif "method" in msg:
            self.notifications.append(msg)
            if msg["method"] == "session/cancel":
                self._cancelled.set()
        else:
            self.responses.append(msg)
            waiter = self._answers.pop(str(msg.get("id")), None)
            if waiter is not None and not waiter.done():
                waiter.set_result(msg)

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

    async def shutdown(self, *, timeout: float = 5.0) -> None:
        try:
            await asyncio.wait_for(self.close(), timeout)
        except TimeoutError:
            await self.force_terminate(reason="shutdown_timeout")

    async def close(self) -> None:
        self.returncode = 0
        await self._stdout_q.put(None)

    async def force_terminate(self, reason: str | None = None) -> None:
        self.forced = True
        self.forced_reason = reason
        self.returncode = -9
        await self._stdout_q.put(None)

    def events(self) -> AsyncIterator[object]:
        async def _gen() -> AsyncIterator[object]:
            if False:  # pragma: no cover
                yield None

        return _gen()

    # -- helpers for tests ----------------------------------------------------

    def methods(self) -> list[str]:
        return [str(request["method"]) for request in self.requests]

    def config_values(self) -> list[tuple[str, str]]:
        return [
            (str(r["params"]["configId"]), str(r["params"]["value"]))
            for r in self.requests
            if r["method"] == "session/set_config_option"
        ]

    # -- agent behaviour ------------------------------------------------------

    def _config_options(self) -> list[dict[str, Any]]:
        def select(option_id: str, name: str, current: str, values: tuple[tuple[str, str], ...]):
            return {
                "id": option_id,
                "name": name,
                "category": option_id,
                "type": "select",
                "currentValue": current,
                "options": [{"value": value, "name": label} for value, label in values],
            }

        options = [
            select("model", "Model", self.model, MODELS),
            select("thought_level", "Thinking Level", self.thought_level, THOUGHT_LEVELS),
        ]
        if self.modes:
            options.append(select("mode", "Mode", self.mode, self.modes))
        return options

    async def _serve(self, msg: dict[str, Any]) -> None:
        req_id = msg["id"]
        method = msg["method"]
        params: dict[str, Any] = msg.get("params") or {}
        if method == "initialize":
            session_capabilities: dict[str, dict[str, Any]] = (
                {"resume": {}, "close": {}, "load": {}}
                if self.resume_session
                else {"close": {}, "load": {}}
            )
            await self._reply(
                req_id,
                {
                    "protocolVersion": 1,
                    "agentInfo": {"name": self.agent_name, "version": self.agent_version},
                    "agentCapabilities": {
                        "loadSession": self.load_session,
                        "sessionCapabilities": session_capabilities,
                        "_meta": {"antigravity": {"tier": True}},
                    },
                    "authMethods": [
                        {"id": "oauth-personal", "name": "Log in with Google"},
                        {"id": "gemini-api-key", "name": "Gemini API key"},
                    ],
                },
            )
        elif method == "authenticate":
            self._authenticated = True
            await self._reply(req_id, {})
        elif (
            method in ("session/new", "session/resume")
            and self.requires_auth
            and not self._authenticated
        ):
            await self._error(req_id, -32000, "Authentication required")
        elif method == "session/new":
            await self._reply(
                req_id, {"sessionId": self.session_id, "configOptions": self._config_options()}
            )
        elif method == "session/resume":
            await self._reply(
                req_id, {"sessionId": params["sessionId"], "configOptions": self._config_options()}
            )
            for update in self.resume_updates:
                await self._notify(update)
        elif method == "session/set_config_option":
            config_id, value = params["configId"], params["value"]
            if config_id == "model" and value in dict(MODELS):
                self.model = value
            elif config_id == "thought_level" and value in dict(THOUGHT_LEVELS):
                self.thought_level = value
            elif config_id == "mode" and value in dict(self.modes):
                self.mode = value
            else:
                await self._error(req_id, -32602, f"unknown {config_id}={value}")
                return
            await self._reply(req_id, {"configOptions": self._config_options()})
        elif method == "session/prompt":
            await self._prompt(req_id, params)
        else:
            await self._reply(req_id, {})

    async def _prompt(self, req_id: object, params: dict[str, Any]) -> None:
        prompt = params["prompt"][0]["text"]
        self._cancelled.clear()
        await self._notify(
            {"sessionUpdate": "user_message_chunk", "content": {"type": "text", "text": prompt}}
        )
        steps = self.script.get(prompt) or [text("ok"), Finish()]
        for step in steps:
            if isinstance(step, Notify):
                await self._notify(step.update)
            elif isinstance(step, Ask):
                answered = await self._ask(step)
                if answered is None:
                    await self._reply(req_id, {"stopReason": "cancelled"})
                    return
            elif isinstance(step, Hang):
                await self._cancelled.wait()
                await self._reply(req_id, {"stopReason": "cancelled"})
                return
            else:
                result: dict[str, Any] = {"stopReason": step.stop_reason}
                if step.usage is not None:
                    result["usage"] = step.usage
                await self._reply(req_id, result)
                return

    async def _ask(self, step: Ask) -> dict[str, Any] | None:
        self._next_reverse_id += 1
        rpc_id = str(self._next_reverse_id)
        waiter: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._answers[rpc_id] = waiter
        await self._put(
            {"jsonrpc": "2.0", "id": rpc_id, "method": step.method, "params": step.params}
        )
        cancelled = asyncio.create_task(self._cancelled.wait())
        done, _pending = await asyncio.wait(
            {waiter, cancelled}, return_when=asyncio.FIRST_COMPLETED
        )
        cancelled.cancel()
        if waiter in done and not self._cancelled.is_set():
            return waiter.result()
        # session/cancel: the client still answers the request as cancelled.
        await waiter
        return None

    async def _notify(self, update: dict[str, Any]) -> None:
        await self._put(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": self.session_id, "update": update},
            }
        )

    async def _reply(self, req_id: object, result: dict[str, Any]) -> None:
        await self._put({"jsonrpc": "2.0", "id": req_id, "result": result})

    async def _error(self, req_id: object, code: int, message: str) -> None:
        await self._put(
            {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}
        )

    async def _put(self, payload: dict[str, Any]) -> None:
        await self._stdout_q.put((json.dumps(payload) + "\n").encode())


def patch_probe(monkeypatch: Any) -> None:
    """Skip the real ``agy --version`` and model discovery for adapter tests."""

    async def probe_antigravity(config: HarnessConfiguration):
        from tth_antigravity.harness.compatibility import match_release

        release = match_release(AGY_VERSION, platform="linux")
        return release.to_harness_capabilities(), release

    monkeypatch.setattr("tth_antigravity.harness.adapter.probe_antigravity", probe_antigravity)


def make_adapter_factory(
    kind: HarnessKind,
    monkeypatch: Any,
) -> Callable[[], tuple[HarnessAdapter, Callable[[HarnessAdapter], Any]]]:
    assert kind is HarnessKind.ANTIGRAVITY
    patch_probe(monkeypatch)

    def factory() -> tuple[HarnessAdapter, Callable[[HarnessAdapter], Any]]:
        proc = FakeAgyProcess()
        adapter: HarnessAdapter = AntigravityAdapter()

        def bind_process(bound: HarnessAdapter) -> None:
            if not isinstance(bound, ProcessBoundAdapter):
                raise TypeError(f"adapter does not support bind_process: {type(bound)!r}")
            bound.bind_process(proc)  # type: ignore[arg-type]

        return adapter, bind_process

    return factory


def config_for(kind: HarnessKind) -> HarnessConfiguration:
    return HarnessConfiguration(kind=kind, working_directory="/tmp", model="gemini-3.8-flash")


def capabilities_for(kind: HarnessKind) -> HarnessCapabilities:
    return HarnessCapabilities(kind=kind, version="test")
