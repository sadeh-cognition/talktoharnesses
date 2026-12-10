"""Django-Ninja API surface smoke tests."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client
from pydantic import ValidationError
from tth_types.credentials import CredentialStatus
from tth_types.enums import ErrorCode
from tth_types.errors import DomainError
from tth_types.logins import (
    DeviceCodeInteraction,
    LoginAnswer,
    LoginFlow,
    LoginOutput,
    StartLogin,
)
from tth_types.model_calls import (
    ModelCall,
    ModelCallSections,
    ModelCallUsage,
    PromptSection,
    PromptSectionKind,
    TurnModelCalls,
    TurnModelCallsCapture,
    TurnModelCallsReport,
    TurnModelCallsStatus,
    section_digest,
)
from tth_types.sandbox import SandboxPolicy, SaveSandboxPolicy

from talktoharnesses.application.service import TalkToHarnessesService
from talktoharnesses.django.api import api
from talktoharnesses.django.api.schemas import (
    ApprovalRuleBody,
)
from talktoharnesses.django.auth import (
    authenticate_bearer_sync,
    issue_token_sync,
    owner_id_for_user,
)
from talktoharnesses.django.models import ConversationAggregate, TurnRecord
from talktoharnesses.django.persistence import DjangoPersistence
from talktoharnesses.django.sandbox_policies import DjangoSandboxPolicyStore
from talktoharnesses.domain import (
    ApprovalRuleDecision,
    ApprovalRuleInput,
    ExactArgvMatcher,
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessKind,
    HarnessModelInfo,
    PrincipalGlobalRuleScope,
)


def _now() -> datetime:
    return datetime(2026, 8, 8, 16, 0, 0, tzinfo=UTC)


def test_approval_rule_body_uses_strict_discriminated_unions() -> None:
    valid = ApprovalRuleBody.model_validate(
        {
            "decision": "allow",
            "scope": {"kind": "principal_global"},
            "matcher": {"kind": "exact_argv", "argv": ["ls"]},
        }
    )
    assert valid.matcher.kind == "exact_argv"
    with pytest.raises(ValidationError):
        ApprovalRuleBody.model_validate(
            {
                "decision": "allow",
                "scope": {"kind": "future_scope"},
                "matcher": {"kind": "exact_argv", "argv": ["ls"]},
            }
        )
    with pytest.raises(ValidationError):
        ApprovalRuleBody.model_validate(
            {
                "decision": "allow",
                "scope": {"kind": "principal_global", "unexpected": True},
                "matcher": {"kind": "exact_argv", "argv": ["ls"]},
            }
        )
    with pytest.raises(ValidationError):
        ApprovalRuleBody.model_validate(
            {
                "decision": "allow",
                "scope": {"kind": "principal_global"},
                "matcher": {"kind": "exact_argv", "argv": ["ls"]},
                "extra": True,
            }
        )

    domain = ApprovalRuleInput(
        decision=ApprovalRuleDecision.ALLOW,
        scope=PrincipalGlobalRuleScope(),
        matcher=ExactArgvMatcher(argv=("ls",)),
    )
    wire = domain.model_dump(mode="json")
    body = ApprovalRuleBody.model_validate(wire)
    assert body.model_dump(mode="json") == wire
    assert body.decision == ApprovalRuleDecision.ALLOW


def test_openapi_describes_cursor_model_selector_on_existing_fields() -> None:
    openapi = cast(dict[str, Any], api.get_openapi_schema(path_prefix="/api/v1"))
    schemas = cast(dict[str, Any], openapi["components"])["schemas"]
    configuration_model = cast(dict[str, Any], schemas["HarnessConfigurationBody"])["properties"][
        "model"
    ]
    turn_model = cast(dict[str, Any], schemas["SubmitTurnBody"])["properties"]["model"]

    for field in (configuration_model, turn_model):
        assert "model[key=value,...]" in field["description"]
        assert "composer-2.5[fast=false]" in field["description"]
    assert "session baseline" in configuration_model["description"]
    assert "one-turn" in turn_model["description"]
    yolo_field = cast(dict[str, Any], schemas["HarnessConfigurationBody"])["properties"]["yolo"]
    assert yolo_field["default"] is False
    assert "provider-native mechanisms" in yolo_field["description"]


@pytest.fixture
def user(db: Any) -> Any:
    User: Any = get_user_model()
    return User.objects.create_user(username="api-user", password="x")


@pytest.fixture
def auth_header(user: Any) -> str:
    token = issue_token_sync(user)
    return f"Bearer {token.token}"


@pytest.fixture
def conversation_id(service: TalkToHarnessesService, auth_header: str) -> UUID:
    """A conversation the ``auth_header`` user owns on an idle Grok harness."""
    owner = owner_id_for_user(authenticate_bearer_sync(auth_header))

    async def setup() -> UUID:
        h = await service.create_harness(
            owner,
            name="h",
            configuration=HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp"),
        )
        snap = await service.create_conversation(owner, h.id)
        return snap.detail.conversation.id

    return asyncio.run(setup())


def _post_json(client: Client, path: str, payload: dict[str, Any], **headers: str) -> Any:
    post: Any = client.post
    return post(
        path,
        data=json.dumps(payload),
        content_type="application/json",
        **headers,
    )


@pytest.mark.django_db(transaction=True)
def test_health_and_ready_public(service: TalkToHarnessesService) -> None:
    client = Client()
    health = client.get("/api/v1/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    ready = client.get("/api/v1/ready")
    # Without a fresh harness probe the process is not ready.
    assert ready.status_code == 503
    body = ready.json()
    assert body == {"ready": False, "reason": "not_ready"}


@pytest.mark.django_db(transaction=True)
def test_ready_true_with_worker_and_fresh_probe(service: TalkToHarnessesService) -> None:
    service._readiness.notify_success(_now())  # type: ignore[attr-defined]

    client = Client()
    ready = client.get("/api/v1/ready")
    assert ready.status_code == 200
    assert ready.json() == {"ready": True, "reason": "ready"}


@pytest.mark.django_db(transaction=True)
def test_harnesses_require_auth(service: TalkToHarnessesService) -> None:
    client = Client()
    res = client.get("/api/v1/harnesses")
    assert res.status_code == 401
    assert res["WWW-Authenticate"] == "Bearer"
    assert res.json()["code"] == "authentication_failed"


@pytest.mark.django_db(transaction=True)
def test_create_harness_and_conversation(service: TalkToHarnessesService, auth_header: str) -> None:
    client = Client()
    create = _post_json(
        client,
        "/api/v1/harnesses",
        {
            "name": "local-grok",
            "configuration": {
                "kind": "grok",
                "working_directory": "/tmp/ws",
            },
        },
        HTTP_AUTHORIZATION=auth_header,
    )
    assert create.status_code == 201, create.content
    harness_id = create.json()["id"]

    fetched = client.get(
        f"/api/v1/harnesses/{harness_id}",
        HTTP_AUTHORIZATION=auth_header,
    )
    assert fetched.status_code == 200
    assert fetched.json()["id"] == harness_id

    conv = _post_json(
        client,
        "/api/v1/conversations",
        {"harness_id": harness_id, "title": "Chat"},
        HTTP_AUTHORIZATION=auth_header,
    )
    assert conv.status_code == 201, conv.content
    snap = conv.json()
    assert snap["detail"]["conversation"]["title_manual"] == "Chat"

    listed = client.get("/api/v1/conversations", HTTP_AUTHORIZATION=auth_header)
    assert listed.status_code == 200
    assert len(listed.json()["items"]) == 1
    assert fetched.json()["configuration"]["yolo"] is False
    assert "executable_path" not in fetched.json()["configuration"]


@pytest.mark.django_db(transaction=True)
def test_list_conversations_filters_by_ids(
    service: TalkToHarnessesService, auth_header: str
) -> None:
    owner = owner_id_for_user(authenticate_bearer_sync(auth_header))

    async def setup() -> list[UUID]:
        h = await service.create_harness(
            owner,
            name="h",
            configuration=HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp"),
        )
        ids = []
        for title in ("one", "two", "three"):
            snap = await service.create_conversation(owner, h.id, title=title)
            ids.append(snap.detail.conversation.id)
        return ids

    one, two, three = asyncio.run(setup())
    client = Client()
    listed = client.get(
        "/api/v1/conversations",
        {"ids": [str(one), str(three), str(uuid4())], "limit": 1},
        HTTP_AUTHORIZATION=auth_header,
    )
    assert listed.status_code == 200, listed.content
    first = listed.json()
    assert len(first["items"]) == 1
    assert first["next_cursor"] is not None
    rest = client.get(
        "/api/v1/conversations",
        {"ids": [str(one), str(three)], "cursor": first["next_cursor"]},
        HTTP_AUTHORIZATION=auth_header,
    )
    assert rest.json()["next_cursor"] is None
    # The pages hold the named conversations, each once, and no other.
    paged = [UUID(item["id"]) for item in first["items"] + rest.json()["items"]]
    assert sorted(paged) == sorted([one, three])
    assert two not in paged

    too_many = client.get(
        "/api/v1/conversations",
        {"ids": [str(uuid4()) for _ in range(201)]},
        HTTP_AUTHORIZATION=auth_header,
    )
    assert too_many.status_code == 422
    assert too_many.json()["code"] == "invalid_state"


@pytest.mark.django_db(transaction=True)
def test_turns_query_and_conversation_usage_routes(
    service: TalkToHarnessesService, auth_header: str, user: Any, conversation_id: UUID
) -> None:
    owner = owner_id_for_user(user)
    asyncio.run(
        service.submit_turn(owner, conversation_id, prompt="Hello there", idempotency_key="q1")
    )
    version = ConversationAggregate.objects.get(conversation_id=conversation_id).version
    client = Client()

    assert _post_json(client, "/api/v1/turns/query", {"conversation_ids": []}).status_code == 401
    queried = _post_json(
        client,
        "/api/v1/turns/query",
        {
            "conversation_ids": [str(conversation_id), str(uuid4())],
            "statuses": ["queued"],
            "harness_kinds": ["grok"],
            "text": "hello",
            "limit": 10,
        },
        HTTP_AUTHORIZATION=auth_header,
    )
    assert queried.status_code == 200, queried.content
    body = queried.json()
    assert body["has_more"] is False
    [item] = body["items"]
    assert (item["conversation_id"], item["status"]) == (str(conversation_id), "queued")
    assert (item["prompt"], item["tool_calls"], item["usage"]) == ("Hello there", 0, None)
    assert item["harness_kind"] == "grok"
    # A read: the conversation is left as it was.
    assert ConversationAggregate.objects.get(conversation_id=conversation_id).version == version

    invalid_bodies: tuple[dict[str, Any], ...] = (
        {"conversation_ids": []},
        {"conversation_ids": [str(conversation_id)], "before_id": str(uuid4())},
        {"conversation_ids": [str(conversation_id)], "unknown": 1},
    )
    for invalid in invalid_bodies:
        refused = _post_json(client, "/api/v1/turns/query", invalid, HTTP_AUTHORIZATION=auth_header)
        assert refused.status_code == 422, refused.content
    for refused_body in (
        {"conversation_ids": [str(conversation_id)], "limit": 201},
        {"conversation_ids": [str(uuid4()) for _ in range(1001)]},
    ):
        too_long = _post_json(
            client, "/api/v1/turns/query", refused_body, HTTP_AUTHORIZATION=auth_header
        )
        assert too_long.status_code == 422
        assert too_long.json()["code"] == "invalid_state"

    assert client.get("/api/v1/conversations/usage", {"ids": [str(uuid4())]}).status_code == 401
    usage = client.get(
        "/api/v1/conversations/usage",
        {"ids": [str(conversation_id), str(uuid4())]},
        HTTP_AUTHORIZATION=auth_header,
    )
    # Not taken for ``/conversations/{conversation_id}``.
    assert usage.status_code == 200, usage.content
    [totals] = usage.json()
    assert totals["conversation_id"] == str(conversation_id)
    assert (totals["turns"], totals["costs"]) == (1, [])
    assert totals["tokens"] == {
        "input_tokens": None,
        "output_tokens": None,
        "total_tokens": None,
        "cached_input_tokens": None,
    }
    too_many = client.get(
        "/api/v1/conversations/usage",
        {"ids": [str(uuid4()) for _ in range(201)]},
        HTTP_AUTHORIZATION=auth_header,
    )
    assert too_many.status_code == 422
    assert too_many.json()["code"] == "invalid_state"
    missing = client.get("/api/v1/conversations/usage", HTTP_AUTHORIZATION=auth_header)
    assert missing.status_code == 422


_MCP_SERVERS = [
    {
        "name": "memory",
        "url": "http://127.0.0.1:8001/mcp/projects/7/memory",
        "headers": [{"name": "Authorization", "value": "Bearer tok"}],
    }
]


@pytest.mark.parametrize(
    ("configuration", "field", "expected"),
    [
        pytest.param({"kind": "grok", "yolo": True}, "yolo", True, id="yolo"),
        pytest.param(
            {"kind": "grok", "service_tier": "priority"},
            "service_tier",
            "priority",
            id="service-tier",
        ),
        pytest.param(
            {"kind": "claude", "mcp_servers": _MCP_SERVERS},
            "mcp_servers",
            _MCP_SERVERS,
            id="mcp-servers",
        ),
        pytest.param({"kind": "claude"}, "isolation_key", None, id="unset-isolation-key"),
    ],
)
def test_create_harness_configuration_round_trip(
    service: TalkToHarnessesService,
    auth_header: str,
    configuration: dict[str, Any],
    field: str,
    expected: Any,
) -> None:
    del service
    client = Client()
    create = _post_json(
        client,
        "/api/v1/harnesses",
        {
            "name": "round-trip",
            "configuration": {"working_directory": "/tmp/ws", **configuration},
        },
        HTTP_AUTHORIZATION=auth_header,
    )
    assert create.status_code == 201, create.content
    created = create.json()["configuration"][field]
    fetched = client.get(f"/api/v1/harnesses/{create.json()['id']}", HTTP_AUTHORIZATION=auth_header)
    assert fetched.status_code == 200
    stored = fetched.json()["configuration"][field]
    for value in (created, stored):
        assert value == expected
        assert type(value) is type(expected)


@pytest.mark.parametrize(
    "configuration",
    [
        pytest.param(
            {"kind": "grok", "executable_path": "/usr/bin/grok"},
            id="executable-path",
        ),
        pytest.param(
            {"kind": "claude", "mcp_servers": [{"name": "memory", "url": "stdio://not-allowed"}]},
            id="non-http-mcp-server",
        ),
        # Without a sandbox policy every harness of a kind shares one sandbox,
        # so no isolation key can be honoured.
        pytest.param({"kind": "claude", "isolation_key": "person-1"}, id="isolation-key"),
        pytest.param({"kind": "claude", "isolation_key": "has space"}, id="isolation-key-space"),
        pytest.param({"kind": "claude", "isolation_key": ""}, id="isolation-key-empty"),
    ],
)
def test_create_harness_rejects_an_invalid_configuration(
    service: TalkToHarnessesService, auth_header: str, configuration: dict[str, Any]
) -> None:
    del service
    response = _post_json(
        Client(),
        "/api/v1/harnesses",
        {"name": "invalid", "configuration": {"working_directory": "/tmp/ws", **configuration}},
        HTTP_AUTHORIZATION=auth_header,
    )
    assert response.status_code == 422, response.content
    assert response.json()["code"] != "internal_error"


def test_create_harness_keeps_an_isolation_key_with_a_sandbox_policy(
    service: TalkToHarnessesService, auth_header: str, tmp_path: Path
) -> None:
    from tth_types.sandbox import SandboxPolicy, SaveSandboxPolicy

    from talktoharnesses.django.sandbox_policies import DjangoSandboxPolicyStore

    service._sandbox_policies = DjangoSandboxPolicyStore()  # type: ignore[attr-defined]
    client = Client()
    put: Any = client.put
    saved = put(
        f"/api/v1/sandbox-policies/{uuid4()}",
        data=SaveSandboxPolicy(
            policy=SandboxPolicy(project_root=str(tmp_path)), expected_revision=0
        ).model_dump_json(),
        content_type="application/json",
        HTTP_AUTHORIZATION=auth_header,
    )
    assert saved.status_code == 200, saved.content
    create = _post_json(
        client,
        "/api/v1/harnesses",
        {
            "name": "keyed-claude",
            "configuration": {
                "kind": "claude",
                "working_directory": str(tmp_path),
                "sandbox_policy": saved.json()["ref"],
                "isolation_key": "person-1",
            },
        },
        HTTP_AUTHORIZATION=auth_header,
    )
    assert create.status_code == 201, create.content
    assert create.json()["configuration"]["isolation_key"] == "person-1"
    fetched = client.get(f"/api/v1/harnesses/{create.json()['id']}", HTTP_AUTHORIZATION=auth_header)
    assert fetched.json()["configuration"]["isolation_key"] == "person-1"


@pytest.mark.django_db(transaction=True)
def test_harness_models_returns_persisted_probe_models(
    service: TalkToHarnessesService, auth_header: str
) -> None:
    user = authenticate_bearer_sync(auth_header)
    owner = owner_id_for_user(user)

    async def setup() -> UUID:
        harness = await service.create_harness(
            owner,
            name="models",
            configuration=HarnessConfiguration(kind=HarnessKind.CODEX, working_directory="/tmp"),
        )
        await DjangoPersistence().save_harness_probe(
            harness.id,
            owner,
            HarnessCapabilities(
                kind=HarnessKind.CODEX,
                version="0.144.4",
                models=(HarnessModelInfo(id="gpt-5.6-sol", label="GPT-5.6-Sol"),),
            ),
            probed_at=_now(),
        )
        return harness.id

    harness_id = asyncio.run(setup())
    response = Client().get(
        f"/api/v1/harnesses/{harness_id}/models",
        HTTP_AUTHORIZATION=auth_header,
    )

    assert response.status_code == 200
    assert response.json() == [
        {
            "id": "gpt-5.6-sol",
            "label": "GPT-5.6-Sol",
            "efforts": None,
            "service_tiers": None,
            "default_service_tier": None,
            "provider": None,
        }
    ]


@pytest.mark.django_db(transaction=True)
def test_delete_idle_harness(service: TalkToHarnessesService, auth_header: str) -> None:
    client = Client()
    created = _post_json(
        client,
        "/api/v1/harnesses",
        {
            "name": "temporary",
            "configuration": {"kind": "grok", "working_directory": "/tmp/ws"},
        },
        HTTP_AUTHORIZATION=auth_header,
    )
    harness_id = created.json()["id"]

    deleted = client.delete(
        f"/api/v1/harnesses/{harness_id}",
        HTTP_AUTHORIZATION=auth_header,
    )
    assert deleted.status_code == 204
    missing = client.get(
        f"/api/v1/harnesses/{harness_id}",
        HTTP_AUTHORIZATION=auth_header,
    )
    assert missing.status_code == 404


@pytest.mark.django_db(transaction=True)
def test_delete_harness_with_active_turn_returns_conflict(
    service: TalkToHarnessesService, auth_header: str
) -> None:
    client = Client()
    created = _post_json(
        client,
        "/api/v1/harnesses",
        {
            "name": "active",
            "configuration": {"kind": "grok", "working_directory": "/tmp/ws"},
        },
        HTTP_AUTHORIZATION=auth_header,
    )
    harness_id = created.json()["id"]
    conversation = _post_json(
        client,
        "/api/v1/conversations",
        {"harness_id": harness_id},
        HTTP_AUTHORIZATION=auth_header,
    ).json()
    conversation_id = conversation["detail"]["conversation"]["id"]
    submitted = _post_json(
        client,
        f"/api/v1/conversations/{conversation_id}/turns",
        {"prompt": "keep running"},
        HTTP_AUTHORIZATION=auth_header,
        HTTP_IDEMPOTENCY_KEY="active-delete",
    )
    assert submitted.status_code == 202
    ConversationAggregate.objects.filter(conversation_id=conversation_id).update(status="running")

    deleted = client.delete(
        f"/api/v1/harnesses/{harness_id}",
        HTTP_AUTHORIZATION=auth_header,
    )

    assert deleted.status_code == 409
    assert deleted.json()["code"] == "harness_in_use"


@pytest.mark.django_db(transaction=True)
def test_submit_turn_requires_idempotency_key(auth_header: str, conversation_id: UUID) -> None:
    client = Client()
    cid = conversation_id
    missing = _post_json(
        client,
        f"/api/v1/conversations/{cid}/turns",
        {"prompt": "hi"},
        HTTP_AUTHORIZATION=auth_header,
    )
    assert missing.status_code == 422

    ok = client.post(
        f"/api/v1/conversations/{cid}/turns",
        data=json.dumps({"prompt": "hi"}),
        content_type="application/json",
        HTTP_AUTHORIZATION=auth_header,
        HTTP_IDEMPOTENCY_KEY="k1",
    )
    assert ok.status_code == 202, ok.content
    body = ok.json()
    assert body["command"]["idempotency_key"] == "k1"


@pytest.mark.django_db(transaction=True)
def test_submit_turn_is_refused_while_worker_is_not_ready(
    service: TalkToHarnessesService, auth_header: str, conversation_id: UUID
) -> None:
    client = Client()
    cid = conversation_id
    service.coordinator._lease_healthy = False  # type: ignore[attr-defined]

    refused = client.post(
        f"/api/v1/conversations/{cid}/turns",
        data=json.dumps({"prompt": "hi"}),
        content_type="application/json",
        HTTP_AUTHORIZATION=auth_header,
        HTTP_IDEMPOTENCY_KEY="k1",
    )
    assert refused.status_code == 503, refused.content
    assert refused["Retry-After"] == "10"
    assert refused.json()["code"] == "worker_unavailable"


@pytest.mark.django_db(transaction=True)
def test_switch_harness_accepts_command(service: TalkToHarnessesService, auth_header: str) -> None:
    client = Client()
    user = authenticate_bearer_sync(auth_header)
    owner = owner_id_for_user(user)

    async def setup() -> tuple[UUID, UUID]:
        source = await service.create_harness(
            owner,
            name="a",
            configuration=HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp"),
        )
        target = await service.create_harness(
            owner,
            name="b",
            configuration=HarnessConfiguration(kind=HarnessKind.CODEX, working_directory="/tmp"),
        )
        await DjangoPersistence().save_harness_probe(
            target.id,
            owner,
            HarnessCapabilities(kind=HarnessKind.CODEX, version="1.0.0"),
            probed_at=_now(),
        )
        snap = await service.create_conversation(owner, source.id)
        return snap.detail.conversation.id, target.id

    cid, target_id = asyncio.run(setup())

    missing = _post_json(
        client,
        f"/api/v1/conversations/{cid}/switch",
        {"harness_id": str(target_id)},
        HTTP_AUTHORIZATION=auth_header,
    )
    assert missing.status_code == 422

    ok = client.post(
        f"/api/v1/conversations/{cid}/switch",
        data=json.dumps({"harness_id": str(target_id)}),
        content_type="application/json",
        HTTP_AUTHORIZATION=auth_header,
        HTTP_IDEMPOTENCY_KEY="switch-1",
    )
    assert ok.status_code == 202, ok.content
    body = ok.json()
    assert body["kind"] == "switch_harness"
    assert body["status"] == "accepted"


@pytest.mark.django_db(transaction=True)
def test_refresh_sandbox_policy_route(
    service: TalkToHarnessesService, auth_header: str, tmp_path: Path
) -> None:
    client = Client()
    owner = owner_id_for_user(authenticate_bearer_sync(auth_header))
    service._sandbox_policies = DjangoSandboxPolicyStore()  # type: ignore[attr-defined]

    async def setup() -> tuple[UUID, UUID]:
        first = await service.save_sandbox_policy(
            owner,
            uuid4(),
            SaveSandboxPolicy(
                policy=SandboxPolicy(project_root=str(tmp_path)), expected_revision=0
            ),
        )
        harness = await service.create_harness(
            owner,
            name="h",
            configuration=HarnessConfiguration(
                kind=HarnessKind.GROK, working_directory=str(tmp_path), sandbox_policy=first.ref
            ),
        )
        snap = await service.create_conversation(owner, harness.id)
        return snap.detail.conversation.id, first.ref.id

    cid, policy_id = asyncio.run(setup())
    path = f"/api/v1/conversations/{cid}/sandbox-policy/refresh"

    current = client.post(path, HTTP_AUTHORIZATION=auth_header, HTTP_IDEMPOTENCY_KEY="r-1")
    assert current.status_code == 204, current.content

    asyncio.run(
        service.save_sandbox_policy(
            owner,
            policy_id,
            SaveSandboxPolicy(
                policy=SandboxPolicy(project_root=str(tmp_path), read_only_roots=(str(tmp_path),)),
                expected_revision=1,
            ),
        )
    )
    accepted = client.post(path, HTTP_AUTHORIZATION=auth_header, HTTP_IDEMPOTENCY_KEY="r-2")
    assert accepted.status_code == 202, accepted.content
    assert accepted.json()["kind"] == "switch_harness"
    assert accepted.json()["status"] == "accepted"


@pytest.mark.django_db(transaction=True)
def test_token_rotate_and_revoke(service: TalkToHarnessesService, user: Any) -> None:
    client = Client()
    token = issue_token_sync(user)
    header = f"Bearer {token.token}"
    rotated = client.post("/api/v1/auth/token/rotate", HTTP_AUTHORIZATION=header)
    assert rotated.status_code == 200, rotated.content
    new_token = rotated.json()["token"]
    stale = client.get("/api/v1/harnesses", HTTP_AUTHORIZATION=header)
    assert stale.status_code == 401
    ok = client.get("/api/v1/harnesses", HTTP_AUTHORIZATION=f"Bearer {new_token}")
    assert ok.status_code == 200
    revoked = client.post("/api/v1/auth/token/revoke", HTTP_AUTHORIZATION=f"Bearer {new_token}")
    assert revoked.status_code == 204


@pytest.mark.django_db(transaction=True)
def test_sse_headers_and_sync_frame(auth_header: str, conversation_id: UUID) -> None:
    client = Client()
    cid = conversation_id
    missing = client.get(
        f"/api/v1/conversations/{UUID(int=0)}/events",
        HTTP_AUTHORIZATION=auth_header,
    )
    assert missing.status_code == 404
    # StreamingHttpResponse with async iterator may not fully stream in Django
    # test client; still assert headers and that the route is authenticated.
    res = client.get(
        f"/api/v1/conversations/{cid}/events",
        HTTP_AUTHORIZATION=auth_header,
    )
    assert res.status_code == 200
    assert res["Content-Type"].startswith("text/event-stream")
    assert res["Cache-Control"] == "no-cache"
    assert res["X-Accel-Buffering"] == "no"


@pytest.mark.django_db(transaction=True)
def test_close_runtime_route(
    service: TalkToHarnessesService, auth_header: str, user: Any, conversation_id: UUID
) -> None:
    client = Client()
    owner = owner_id_for_user(user)
    path = f"/api/v1/conversations/{conversation_id}/runtime/close"

    assert client.post(path).status_code == 401

    # Without a live runtime the close is an idempotent no-op.
    ok = client.post(path, HTTP_AUTHORIZATION=auth_header)
    assert ok.status_code == 204, ok.content
    assert client.post(path, HTTP_AUTHORIZATION=auth_header).status_code == 204
    released = client.post(path + "?release_sandbox=true", HTTP_AUTHORIZATION=auth_header)
    assert released.status_code == 204, released.content
    invalid = client.post(path + "?release_sandbox=maybe", HTTP_AUTHORIZATION=auth_header)
    assert invalid.status_code == 422, invalid.content

    # A queued turn counts as busy: the runtime is about to be needed.
    asyncio.run(service.submit_turn(owner, conversation_id, prompt="go", idempotency_key="s1"))
    busy = client.post(path, HTTP_AUTHORIZATION=auth_header)
    assert busy.status_code == 409, busy.content
    assert busy.json()["code"] == "conversation_busy"


@pytest.mark.django_db(transaction=True)
def test_credentials_route(service: TalkToHarnessesService, auth_header: str) -> None:
    client = Client()
    path = "/api/v1/credentials"

    assert client.get(path).status_code == 401
    # Without a sandbox layer no credential is resolved for any kind.
    empty = client.get(path, HTTP_AUTHORIZATION=auth_header)
    assert (empty.status_code, empty.json()) == (200, [])

    statuses = (
        CredentialStatus(
            kind=HarnessKind.CODEX,
            state="authenticated",
            source="host_login",
            login_file=".codex/auth.json",
            api_key_variables=("OPENAI_API_KEY",),
        ),
        CredentialStatus(
            kind=HarnessKind.OPENCODE,
            state="unauthenticated",
            required=False,
            reason="credential_missing",
            message="no opencode credentials on the TalkToHarnesses host",
            login_file=".local/share/opencode/auth.json",
        ),
    )

    async def read() -> tuple[CredentialStatus, ...]:
        return statuses

    service._credentials = read
    listed = client.get(path, HTTP_AUTHORIZATION=auth_header)
    assert listed.status_code == 200, listed.content
    assert listed.json() == [status.model_dump(mode="json") for status in statuses]


@pytest.mark.django_db(transaction=True)
def test_turn_model_calls_route(
    service: TalkToHarnessesService, auth_header: str, user: Any, conversation_id: UUID
) -> None:
    owner = owner_id_for_user(user)
    asyncio.run(service.submit_turn(owner, conversation_id, prompt="Hi", idempotency_key="m1"))
    turn = TurnRecord.objects.get(conversation_id=conversation_id)
    path = f"/api/v1/conversations/{conversation_id}/turns/{turn.turn_id}/model-calls"
    client = Client()

    assert client.get(path).status_code == 401
    running = client.get(path, HTTP_AUTHORIZATION=auth_header)
    assert running.status_code == 200, running.content
    assert running.json()["status"] == "unavailable"

    text = "You are a coding agent."
    digest = section_digest(PromptSectionKind.INSTRUCTIONS, None, text)
    TurnRecord.objects.filter(turn_id=turn.turn_id).update(status="completed")
    DjangoPersistence()._record_turn_model_calls(
        conversation_id,
        turn.turn_id,
        TurnModelCallsReport(
            status=TurnModelCallsStatus.RECORDED,
            capture=TurnModelCallsCapture(
                turn_id=turn.turn_id,
                calls=(
                    ModelCall(
                        index=0,
                        input=(digest,),
                        usage=ModelCallUsage(input_tokens=10, cached_input_tokens=4),
                    ),
                ),
                sections=(
                    PromptSection(
                        digest=digest,
                        kind=PromptSectionKind.INSTRUCTIONS,
                        title="Base instructions",
                        text=text,
                    ),
                ),
            ),
        ),
        now=_now(),
    )
    recorded = client.get(path, HTTP_AUTHORIZATION=auth_header)
    assert recorded.status_code == 200, recorded.content
    body = TurnModelCalls.model_validate_json(recorded.content)
    assert body.status is TurnModelCallsStatus.RECORDED
    assert body.capture is not None
    assert body.capture.calls[0].usage == ModelCallUsage(input_tokens=10, cached_input_tokens=4)
    assert [(s.characters, s.first_turn_id, s.first_call_index) for s in body.capture.sections] == [
        (len(text), turn.turn_id, 0)
    ]
    assert "text" not in recorded.json()["capture"]["sections"][0]

    texts = client.get(f"{path}/0/sections", HTTP_AUTHORIZATION=auth_header)
    assert texts.status_code == 200, texts.content
    assert [s.text for s in ModelCallSections.model_validate_json(texts.content).sections] == [text]

    unknown_turn = f"/api/v1/conversations/{conversation_id}/turns/{uuid4()}/model-calls"
    unknown_conversation = f"/api/v1/conversations/{uuid4()}/turns/{turn.turn_id}/model-calls"
    for missing in (
        unknown_turn,
        unknown_conversation,
        f"{unknown_turn}/0/sections",
        f"{path}/1/sections",
    ):
        response = client.get(missing, HTTP_AUTHORIZATION=auth_header)
        assert response.status_code == 404
        assert response.json()["code"] == "not_found"


class _RecordingLogins:
    """Stands in for the sign-in layer and records what the routes ask of it."""

    def __init__(self, flow: LoginFlow) -> None:
        self.flow = flow
        self.calls: list[tuple[Any, ...]] = []

    def _known(self, login_id: UUID) -> LoginFlow:
        if login_id != self.flow.id:
            raise DomainError(ErrorCode.NOT_FOUND, "no such sign-in")
        return self.flow

    async def begin(self, kind: HarnessKind, request: StartLogin) -> LoginFlow:
        self.calls.append(("begin", kind, request))
        return self.flow

    def get(self, kind: HarnessKind, login_id: UUID) -> LoginFlow:
        return self._known(login_id)

    def list(self, kind: HarnessKind) -> tuple[LoginFlow, ...]:
        return (self.flow,)

    async def answer(self, kind: HarnessKind, login_id: UUID, answer: LoginAnswer) -> LoginFlow:
        self.calls.append(("answer", kind, login_id, answer))
        return self._known(login_id)

    async def cancel(self, kind: HarnessKind, login_id: UUID) -> LoginFlow:
        self.calls.append(("cancel", kind, login_id))
        return self._known(login_id)

    def output(self, kind: HarnessKind, login_id: UUID, after: int = 0) -> LoginOutput:
        self._known(login_id)
        return LoginOutput(offset=after, end=after + 3, data="YWJj")

    async def events(
        self, kind: HarnessKind, login_id: UUID, after: int = 0, *, keepalive: float = 15.0
    ) -> AsyncIterator[LoginFlow | LoginOutput | None]:
        yield self.flow
        yield None
        yield self.output(kind, login_id, after)

    async def sign_out(self, kind: HarnessKind) -> bool:
        self.calls.append(("sign_out", kind))
        return True


@pytest.mark.django_db(transaction=True)
def test_provider_sign_in_routes(
    service: TalkToHarnessesService, auth_header: str, user: Any
) -> None:
    client = Client()
    base = "/api/v1/credentials/codex"
    flow = LoginFlow(
        id=uuid4(),
        kind=HarnessKind.CODEX,
        state="waiting",
        interaction=DeviceCodeInteraction(url="https://auth.example.test/device", code="ABCD-1234"),
        started_at=_now(),
        expires_at=_now() + timedelta(minutes=15),
    )
    wire = flow.model_dump(mode="json")
    one = f"{base}/logins/{flow.id}"
    logins = _RecordingLogins(flow)
    service._provider_logins = logins

    def call(method: str, path: str, body: dict[str, Any] | None = None, **headers: str) -> Any:
        if body is not None:
            return _post_json(client, path, body, **headers)
        send: Any = getattr(client, method)
        return send(path, **headers)

    routes: list[tuple[str, str, dict[str, Any] | None]] = [
        ("post", f"{base}/logins", {}),
        ("get", f"{base}/logins", None),
        ("get", one, None),
        ("post", f"{one}/respond", {"input": "x"}),
        ("post", f"{one}/cancel", None),
        ("get", f"{one}/output", None),
        ("get", f"{one}/events", None),
        ("delete", base, None),
    ]
    # Signing a kind in or out, and reading a sign-in's codes, is not every user's.
    for method, path, body in routes:
        assert call(method, path, body).status_code == 401, path
        denied = call(method, path, body, HTTP_AUTHORIZATION=auth_header)
        assert denied.status_code == 403, (path, denied.content)
        assert denied.json() == {"code": "permission_denied", "message": "permission denied"}
    assert logins.calls == []

    user.user_permissions.add(Permission.objects.get(codename="manage_provider_logins"))
    headers = {"HTTP_AUTHORIZATION": auth_header}

    started = call(
        "post", f"{base}/logins", {"terminal": True, "columns": 100, "rows": 30}, **headers
    )
    assert (started.status_code, started.json()) == (201, wire)
    assert logins.calls[-1] == (
        "begin",
        HarnessKind.CODEX,
        StartLogin(terminal=True, columns=100, rows=30),
    )
    listed = call("get", f"{base}/logins", **headers)
    assert (listed.status_code, listed.json()) == (200, [wire])
    got = call("get", one, **headers)
    assert (got.status_code, got.json()) == (200, wire)
    assert call("get", f"{base}/logins/{uuid4()}", **headers).status_code == 404
    assert call("get", "/api/v1/credentials/nonesuch/logins", **headers).status_code == 422

    answered = call("post", f"{one}/respond", {"fields": {"code": "abc"}}, **headers)
    assert (answered.status_code, answered.json()) == (200, wire)
    assert logins.calls[-1] == (
        "answer",
        HarnessKind.CODEX,
        flow.id,
        LoginAnswer(fields={"code": "abc"}),
    )
    both = call("post", f"{one}/respond", {"fields": {"code": "abc"}, "input": "x"}, **headers)
    assert both.status_code == 422

    cancelled = call("post", f"{one}/cancel", **headers)
    assert (cancelled.status_code, logins.calls[-1]) == (
        200,
        ("cancel", HarnessKind.CODEX, flow.id),
    )
    output = call("get", f"{one}/output?after=4", **headers)
    assert (output.status_code, output.json()) == (200, {"offset": 4, "end": 7, "data": "YWJj"})

    events = call("get", f"{one}/events?after=4", **headers)
    assert (events.status_code, events["Content-Type"]) == (200, "text/event-stream")

    async def read() -> bytes:
        return b"".join([chunk async for chunk in events.streaming_content])

    stream = asyncio.run(read()).decode()
    assert stream == (
        f"event: state\ndata: {flow.model_dump_json()}\n\n"
        ": keepalive\n\n"
        'event: output\ndata: {"offset":4,"end":7,"data":"YWJj"}\n\n'
    )
    assert call("get", f"{base}/logins/{uuid4()}/events", **headers).status_code == 404

    signed_out = call("delete", base, **headers)
    assert (signed_out.status_code, logins.calls[-1]) == (204, ("sign_out", HarnessKind.CODEX))

    # A host that runs no sign-ins says so instead of failing.
    service._provider_logins = None
    unavailable = call("post", f"{base}/logins", {}, **headers)
    assert (unavailable.status_code, unavailable.json()["code"]) == (422, "invalid_state")
