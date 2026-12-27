"""Wire-contract smoke tests for the shared schema package."""

from __future__ import annotations

from uuid import uuid4

import pytest
from pydantic import ValidationError

from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.events import UsageUpdatedPayload, event_payload_adapter
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessModelInfo,
    HarnessProviderInfo,
)
from tth_types.public_messages import public_message
from tth_types.sandbox import SandboxPolicyRef
from tth_types.split_api import (
    CreateSessionRequest,
    HarnessEventFrame,
    ProbeRequest,
    SplitError,
)


def _config() -> HarnessConfiguration:
    return HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp")


def test_event_payload_round_trip() -> None:
    payload = UsageUpdatedPayload(turn_id=uuid4(), input_tokens=5, output_tokens=7)
    frame = HarnessEventFrame(item=payload, new_native_ids=("n1",))
    decoded = HarnessEventFrame.model_validate_json(frame.model_dump_json())
    assert decoded == frame
    assert event_payload_adapter.validate_json(payload.model_dump_json()) == payload


def test_probe_and_session_bodies_round_trip() -> None:
    probe = ProbeRequest(configuration=_config(), adapter_version="1")
    assert ProbeRequest.model_validate_json(probe.model_dump_json()) == probe
    create = CreateSessionRequest(
        mode="start",
        conversation_id=uuid4(),
        binding_id=uuid4(),
        configuration=_config(),
        adapter_version="1",
    )
    assert CreateSessionRequest.model_validate_json(create.model_dump_json()) == create


def test_error_codes_round_trip() -> None:
    error = DomainError(ErrorCode.NOT_FOUND, "missing", details={"kind": "grok"})
    wire = SplitError(
        code=error.code.value,
        message=public_message(error.code, details=error.details),
        details=error.details,
    )
    decoded = SplitError.model_validate_json(wire.model_dump_json())
    assert decoded == wire
    assert ErrorCode(decoded.code) is ErrorCode.NOT_FOUND
    assert decoded.message == "not found"


def test_capabilities_list_every_provider_their_models_name() -> None:
    model = HarnessModelInfo(id="opencode-go/glm-5.3", provider="opencode-go")
    providers = (HarnessProviderInfo(id="opencode-go", label="OpenCode Go"),)
    caps = HarnessCapabilities(
        kind=HarnessKind.OPENCODE, version="1", models=(model,), providers=providers
    )
    assert HarnessCapabilities.model_validate_json(caps.model_dump_json()) == caps
    with pytest.raises(ValidationError, match="must be listed in providers"):
        HarnessCapabilities(kind=HarnessKind.OPENCODE, version="1", models=(model,))
    with pytest.raises(ValidationError, match="must be unique"):
        HarnessCapabilities(
            kind=HarnessKind.OPENCODE,
            version="1",
            models=(model,),
            providers=providers * 2,
        )
    # Pydantic's copy skips validators; capabilities check the copy too.
    with pytest.raises(ValueError, match="must be listed in providers"):
        caps.model_copy(update={"providers": ()})
    with pytest.raises(ValidationError):
        HarnessModelInfo(id="x", provider="")


def test_an_isolation_key_needs_a_policy_and_round_trips() -> None:
    assert _config().model_dump(mode="json")["isolation_key"] is None
    policy = SandboxPolicyRef(id=uuid4(), revision=1)
    keyed = HarnessConfiguration(
        kind=HarnessKind.GROK,
        working_directory="/tmp",
        sandbox_policy=policy,
        isolation_key="person:7",
    )
    assert keyed.model_dump(mode="json")["isolation_key"] == "person:7"
    assert HarnessConfiguration.model_validate_json(keyed.model_dump_json()) == keyed
    for bad in ("", "has space", "x" * 65):
        with pytest.raises(ValidationError):
            HarnessConfiguration(
                kind=HarnessKind.GROK,
                working_directory="/tmp",
                sandbox_policy=policy,
                isolation_key=bad,
            )
    # Without a policy every harness of a kind shares one sandbox.
    with pytest.raises(ValidationError, match="needs a sandbox policy"):
        HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp", isolation_key="k")
