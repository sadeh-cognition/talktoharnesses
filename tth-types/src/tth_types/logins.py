"""A provider sign-in that TalkToHarnesses runs for a harness kind (ADR 0010).

A flow runs the kind's own CLI login in a short-lived container. Its state
carries at most one interaction, of four types, so a client needs no knowledge
of any provider; what a provider needs beyond the step itself travels as the
interaction's ``note``. Models here are the wire contract; the secret a sign-in
produces never appears in them.
"""

from __future__ import annotations

import json
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, Field, model_validator

from tth_types.base import FROZEN, UtcDateTime
from tth_types.enums import HarnessKind

__all__ = [
    "BrowserInteraction",
    "CredentialsInteraction",
    "DeviceCodeInteraction",
    "LoginAnswer",
    "LoginFailure",
    "LoginField",
    "LoginFlow",
    "LoginInteraction",
    "LoginOutput",
    "LoginState",
    "StartLogin",
    "TerminalInteraction",
    "parse_login_interaction",
]

LoginState = Literal["starting", "waiting", "verifying", "succeeded", "failed", "cancelled"]
# Why a flow failed: the login container could not start (``start_failed``),
# the kind's image has no login command (``unsupported_image``), the CLI ended
# without a login (``no_login``), it wrote a login TalkToHarnesses cannot use
# (``unsupported_login``), nobody finished in time (``expired``), or the proxy
# stopped (``interrupted``).
LoginFailure = Literal[
    "start_failed",
    "unsupported_image",
    "no_login",
    "unsupported_login",
    "expired",
    "interrupted",
]


# What the provider needs before a step can work, such as a setting of the
# account, as a sentence to show the user beside the step. It speaks of the
# provider and its pages only, never of TalkToHarnesses.
LoginNote = Annotated[str | None, Field(min_length=1, max_length=500)]


class LoginField(BaseModel):
    """One value the CLI asks for; ``secret`` values are not shown while typed."""

    model_config = FROZEN

    name: str = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")
    label: str = Field(min_length=1, max_length=200)
    secret: bool = False


class BrowserInteraction(BaseModel):
    """Open ``url`` and sign in there; the CLI notices by itself."""

    model_config = FROZEN

    type: Literal["browser"] = "browser"
    url: str = Field(min_length=1, max_length=4096, pattern=r"^https://")
    note: LoginNote = None


class DeviceCodeInteraction(BaseModel):
    """Open ``url`` and enter ``code`` there; the CLI notices by itself."""

    model_config = FROZEN

    type: Literal["device_code"] = "device_code"
    url: str = Field(min_length=1, max_length=4096, pattern=r"^https://")
    code: str = Field(min_length=1, max_length=64)
    note: LoginNote = None


class CredentialsInteraction(BaseModel):
    """Values to send back with :class:`LoginAnswer`; ``url``, when set, is
    the page that hands them out (a code to paste after signing in there)."""

    model_config = FROZEN

    type: Literal["credentials"] = "credentials"
    fields: tuple[LoginField, ...] = Field(min_length=1, max_length=8)
    url: str | None = Field(default=None, min_length=1, max_length=4096, pattern=r"^https://")
    note: LoginNote = None

    @model_validator(mode="after")
    def names_are_unique(self) -> Self:
        names = [field.name for field in self.fields]
        if len(set(names)) != len(names):
            raise ValueError("Each field of a credentials interaction needs its own name.")
        return self


class TerminalInteraction(BaseModel):
    """The CLI's own terminal: show the flow's output and send keystrokes back.

    ``columns`` and ``rows`` are the size the CLI draws for.
    """

    model_config = FROZEN

    type: Literal["terminal"] = "terminal"
    columns: int = Field(ge=20, le=500)
    rows: int = Field(ge=5, le=200)


LoginInteraction = Annotated[
    BrowserInteraction | DeviceCodeInteraction | CredentialsInteraction | TerminalInteraction,
    Field(discriminator="type"),
]


class _InteractionEnvelope(BaseModel):
    interaction: LoginInteraction


def parse_login_interaction(value: object) -> LoginInteraction:
    """``value`` (decoded JSON) as an interaction.

    Raises ``pydantic.ValidationError`` for anything else, and ``TypeError`` or
    ``ValueError`` for a value JSON cannot carry.
    """
    # Through JSON, where a list is a tuple; the models are strict in Python.
    encoded = json.dumps({"interaction": value})
    return _InteractionEnvelope.model_validate_json(encoded).interaction


class LoginFlow(BaseModel):
    """One sign-in of a kind as the proxy running it sees it.

    ``waiting`` flows carry the ``interaction`` the user has to act on;
    ``failed`` flows carry a ``failure`` and a ``message``. ``output_end`` is
    how many bytes the CLI has written so far (see :class:`LoginOutput`). A
    flow that is not finished by ``expires_at`` fails as ``expired``.
    """

    model_config = FROZEN

    id: UUID
    kind: HarnessKind
    state: LoginState
    interaction: LoginInteraction | None = None
    failure: LoginFailure | None = None
    message: str | None = None
    output_end: int = Field(default=0, ge=0)
    started_at: UtcDateTime
    expires_at: UtcDateTime

    @model_validator(mode="after")
    def state_explains_itself(self) -> Self:
        if self.interaction is not None and self.state != "waiting":
            raise ValueError("Only a waiting flow has an interaction.")
        if self.state == "waiting" and self.interaction is None:
            raise ValueError("A waiting flow names what it waits for.")
        explained = self.failure is not None and self.message is not None
        unexplained = self.failure is None and self.message is None
        if not (explained if self.state == "failed" else unexplained):
            raise ValueError("Only a failed flow has a failure and a message.")
        return self

    @property
    def finished(self) -> bool:
        return self.state in ("succeeded", "failed", "cancelled")


class StartLogin(BaseModel):
    """How to start a flow. ``terminal`` skips the kind's output parser and
    offers its CLI's terminal from the start, at ``columns`` by ``rows``."""

    model_config = FROZEN

    terminal: bool = False
    columns: int | None = Field(default=None, ge=20, le=500)
    rows: int | None = Field(default=None, ge=5, le=200)

    @model_validator(mode="after")
    def size_is_whole(self) -> Self:
        if (self.columns is None) != (self.rows is None):
            raise ValueError("Give both columns and rows, or neither.")
        return self


class LoginAnswer(BaseModel):
    """An answer to a waiting flow's interaction.

    ``fields`` answers a ``credentials`` interaction, one value per field.
    ``input`` (keystrokes, as text) and ``columns`` with ``rows`` (a new
    terminal size) answer a ``terminal`` one. ``browser`` and ``device_code``
    interactions take no answer.
    """

    model_config = FROZEN

    fields: dict[str, str] = Field(default_factory=dict, max_length=8)
    input: str | None = Field(default=None, max_length=65536)
    columns: int | None = Field(default=None, ge=20, le=500)
    rows: int | None = Field(default=None, ge=5, le=200)

    @model_validator(mode="after")
    def answers_one_interaction(self) -> Self:
        if (self.columns is None) != (self.rows is None):
            raise ValueError("Give both columns and rows, or neither.")
        terminal = self.input is not None or self.columns is not None
        if bool(self.fields) == terminal:
            raise ValueError("Answer with fields, or with terminal input or a size.")
        if any(len(value) > 8192 for value in self.fields.values()):
            raise ValueError("A field value is at most 8192 characters.")
        return self


class LoginOutput(BaseModel):
    """A piece of what a flow's CLI wrote to its terminal.

    ``data`` is base64 of the raw bytes from ``offset`` up to ``end``; ask
    again with ``after=end`` for what follows. ``offset`` is later than the
    ``after`` asked for when older output is no longer kept.
    """

    model_config = FROZEN

    offset: int = Field(ge=0)
    end: int = Field(ge=0)
    data: str

    @model_validator(mode="after")
    def range_is_ordered(self) -> Self:
        if self.end < self.offset:
            raise ValueError("Output ends at or after its offset.")
        return self
