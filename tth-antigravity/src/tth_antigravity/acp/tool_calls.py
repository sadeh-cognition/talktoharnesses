"""Payload and streaming state owned by one active ACP tool call."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from tth_antigravity.shared.redaction import StreamingTextRedactor


@dataclass(slots=True)
class ToolCallState:
    id: UUID
    name: str
    input: dict[str, Any] | None = None
    output: str = ""
    redactor: StreamingTextRedactor | None = None
    sequence: int = 0
    rejected: bool = False

    def stream(self, delta: str | None, patterns: tuple[str, ...]) -> str:
        if self.redactor is None:
            if delta is None:
                return ""
            self.redactor = StreamingTextRedactor(patterns)
        if delta is None:
            text = self.redactor.flush()
            self.redactor = None
            return text
        return self.redactor.feed(delta)
