"""What the service needs of the layer that runs provider sign-ins (ADR 0010)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Protocol
from uuid import UUID

from tth_types.enums import HarnessKind
from tth_types.logins import LoginAnswer, LoginFlow, LoginOutput, StartLogin
from tth_types.providers import HarnessProviderConfigUpdate, HarnessProviderStatus

__all__ = ["MANAGE_PROVIDER_LOGINS", "ProviderConfigs", "ProviderLogins"]

# The Django permission, on the API user, to start, follow, answer and cancel
# sign-ins and to sign a kind out. Credentials are installation-wide, so it is
# not tied to an owner.
MANAGE_PROVIDER_LOGINS = "talktoharnesses.manage_provider_logins"


class ProviderLogins(Protocol):
    """Sign-ins of harness kinds on this host; see
    :class:`talktoharnesses.remote.login_flows.LoginFlows`."""

    async def begin(self, kind: HarnessKind, request: StartLogin) -> LoginFlow: ...

    def get(self, kind: HarnessKind, login_id: UUID) -> LoginFlow: ...

    def list(self, kind: HarnessKind) -> tuple[LoginFlow, ...]: ...

    async def answer(self, kind: HarnessKind, login_id: UUID, answer: LoginAnswer) -> LoginFlow: ...

    async def cancel(self, kind: HarnessKind, login_id: UUID) -> LoginFlow: ...

    def output(self, kind: HarnessKind, login_id: UUID, after: int = 0) -> LoginOutput: ...

    def events(
        self, kind: HarnessKind, login_id: UUID, after: int = 0, *, keepalive: float = 15.0
    ) -> AsyncIterator[LoginFlow | LoginOutput | None]: ...

    async def sign_out(self, kind: HarnessKind) -> bool: ...


class ProviderConfigs(Protocol):
    """Host-side provider configurations for ``tth-harness``."""

    async def list(self) -> tuple[HarnessProviderStatus, ...]: ...

    async def save(
        self, provider: str, update: HarnessProviderConfigUpdate
    ) -> HarnessProviderStatus: ...

    async def delete(self, provider: str) -> HarnessProviderStatus: ...
