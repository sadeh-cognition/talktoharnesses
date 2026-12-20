"""A streamed turn in ``tth-harness``, for the streaming contract."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from pathlib import Path
from uuid import uuid4

import httpx
from tth_types.events import HarnessEvent
from tth_types.providers import HARNESS_PROVIDER_DEFINITIONS

from tth_harness.agent.loop import run_turn
from tth_harness.providers.openai_compat import OpenAICompatProvider

EXEMPTIONS: dict[str, str] = {
    "redaction": (
        "tth-harness receives no credentials inside the sandbox (host provider relay "
        "injects them externally) and does not apply text redaction to model output."
    )
}


def _sse(reasoning: Sequence[str], text: Sequence[str]) -> bytes:
    chunks: list[dict[str, object]] = [
        {"model": "test-model", "choices": [{"delta": {"reasoning_content": piece}}]}
        for piece in reasoning
    ]
    chunks.extend(
        {"model": "test-model", "choices": [{"delta": {"content": piece}}]} for piece in text
    )
    chunks.append(
        {"model": "test-model", "choices": [{"delta": {}, "finish_reason": "stop"}]}
    )
    lines = [f"data: {json.dumps(chunk)}\n\n" for chunk in chunks]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")


def normalize(
    *, reasoning: Sequence[str], text: Sequence[str], redaction: Sequence[str] = ()
) -> list[HarnessEvent]:
    del redaction
    events: list[HarnessEvent] = []
    provider = OpenAICompatProvider(
        HARNESS_PROVIDER_DEFINITIONS["openai"],
        "http://tth-gateway.invalid:8080/__tth/provider",
    )
    payload = _sse(reasoning, text)

    async def _run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _req: httpx.Response(200, content=payload))
        ) as client:
            await run_turn(
                client=client,
                provider=provider,
                raw_model="test-model",
                mode="model",
                effort=None,
                service_tier=None,
                turn_id=uuid4(),
                command_id=None,
                prompt="hi",
                messages=[],
                working_directory=Path("."),
                tool_executor=None,
                mcp_bridge=None,
                steer_queue=asyncio.Queue(),
                emit=events.append,
                on_save=lambda: None,
            )

    asyncio.run(_run())
    return events
