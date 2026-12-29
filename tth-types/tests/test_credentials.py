from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from tth_types.credentials import CredentialStatus
from tth_types.enums import HarnessKind

_LOGIN = {"login_file": ".codex/auth.json", "api_key_variables": ["OPENAI_API_KEY"]}


def test_status_round_trips_on_the_wire() -> None:
    authenticated = CredentialStatus(
        kind=HarnessKind.CODEX,
        state="authenticated",
        source="host_login",
        login_file=".codex/auth.json",
        api_key_variables=("OPENAI_API_KEY",),
    )
    missing = CredentialStatus(
        kind=HarnessKind.OPENCODE,
        state="unauthenticated",
        required=False,
        reason="credential_missing",
        message="no OpenCode credentials on the TalkToHarnesses host",
        login_file=".local/share/opencode/auth.json",
    )

    expired = CredentialStatus(
        kind=HarnessKind.CLAUDE,
        state="unknown",
        source="configured_file",
        reason="credential_expired",
        message="the Claude credentials on the TalkToHarnesses host have expired",
        login_file=".claude/.credentials.json",
        api_key_variables=("ANTHROPIC_API_KEY",),
    )

    for status in (authenticated, missing, expired):
        assert CredentialStatus.model_validate_json(status.model_dump_json()) == status
    assert authenticated.model_dump(mode="json") == {
        "kind": "codex",
        "state": "authenticated",
        "source": "host_login",
        "required": True,
        "reason": None,
        "message": None,
        "login_file": ".codex/auth.json",
        "api_key_variables": ["OPENAI_API_KEY"],
        "can_sign_in": False,
        "has_managed_login": False,
    }


@pytest.mark.parametrize(
    "fields",
    [
        # An authenticated kind names its source and needs no explanation.
        {"state": "authenticated"},
        {"state": "authenticated", "source": "api_key", "reason": "credential_missing"},
        {"state": "authenticated", "source": "api_key", "message": "why"},
        # A kind without a credential has no source and says why.
        {"state": "unauthenticated"},
        {
            "state": "unauthenticated",
            "source": "host_login",
            "reason": "credential_missing",
            "message": "why",
        },
        {"state": "unauthenticated", "reason": "credential_missing"},
        # A login that cannot be used is still named, and explained.
        {"state": "unknown", "reason": "unsupported_login", "message": "why"},
        {"state": "unknown", "source": "host_login"},
        # Unknown fields and values are refused.
        {"state": "authenticated", "source": "keychain"},
        {"state": "unauthenticated", "reason": "credential_mising", "message": "why"},
        {"state": "authenticated", "source": "api_key", "label": "someone@example.com"},
    ],
)
def test_status_refuses_states_that_do_not_explain_themselves(fields: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        CredentialStatus.model_validate({"kind": "codex", **_LOGIN, **fields})
