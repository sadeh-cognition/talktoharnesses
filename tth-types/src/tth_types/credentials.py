"""Whether each harness kind has a provider credential on a TalkToHarnesses host.

Credentials are installation-wide: one per kind, shared by every API user. A
status names where the credential comes from and how to supply one, never the
credential itself or an absolute host path.
"""

from __future__ import annotations

from typing import Literal, Self

from pydantic import BaseModel, model_validator

from tth_types.base import FROZEN
from tth_types.enums import HarnessKind

__all__ = [
    "CredentialReason",
    "CredentialSource",
    "CredentialState",
    "CredentialStatus",
]

CredentialState = Literal["authenticated", "unauthenticated", "unknown"]
# ``managed_login`` is a login TalkToHarnesses made itself (ADR 0010).
CredentialSource = Literal["api_key", "configured_file", "host_login", "managed_login"]
CredentialReason = Literal[
    "credential_missing",
    "credential_expired",
    "auth_file_missing",
    "unsupported_login",
]


class CredentialStatus(BaseModel):
    """One kind's provider credential as the proxy serving the request finds it.

    ``authenticated`` when the kind has a credential its sandboxes can use,
    with ``source`` naming it; an API key that is set is used over a login.
    TalkToHarnesses inspects the local credential file (including local expiry
    timestamps and ended-login markers) without asking the provider whether it
    is still valid. ``unauthenticated`` when there is none, a configured login
    file is gone, or the local login has expired. ``unknown`` when a login is
    there that TalkToHarnesses cannot use, such as a login file in a form it
    does not support.

    ``reason`` and ``message`` say why a kind is not ``authenticated``.
    ``required`` is false for a kind whose sandboxes start without a
    credential. ``login_file`` is where the kind's own CLI keeps its login,
    relative to the home directory, and ``api_key_variables`` are the
    environment variables that hold an API key for it.

    ``can_sign_in`` says a sign-in through the API (``tth_types.logins``) would
    become the kind's login: false where the host keeps no such logins, its
    operator fixed the kind's login file, or an API key variable overrides it.
    ``has_managed_login`` says such a login is kept, in use or not, and can be
    removed by signing out.
    """

    model_config = FROZEN

    kind: HarnessKind
    state: CredentialState
    source: CredentialSource | None = None
    required: bool = True
    reason: CredentialReason | None = None
    message: str | None = None
    login_file: str
    api_key_variables: tuple[str, ...] = ()
    can_sign_in: bool = False
    has_managed_login: bool = False

    @model_validator(mode="after")
    def state_explains_itself(self) -> Self:
        if (self.state == "unauthenticated") != (self.source is None):
            raise ValueError("Only an unauthenticated kind has no credential source.")
        explained = self.reason is not None and self.message is not None
        unexplained = self.reason is None and self.message is None
        if not (unexplained if self.state == "authenticated" else explained):
            raise ValueError("Only a kind that is not authenticated has a reason and a message.")
        return self
