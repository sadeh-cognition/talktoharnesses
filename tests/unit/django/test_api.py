"""Django-Ninja API surface smoke tests."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from pydantic import ValidationError
from tests.worker_fixtures import mark_worker_ready
from tth_types.sandbox import SandboxPolicy, SaveSandboxPolicy

from talktoharnesses.application.broker import InProcessCommittedEventBroker
from talktoharnesses.application.service import TalkToHarnessesService
from talktoharnesses.django import asgi as asgi_mod
from talktoharnesses.django.api import api
from talktoharnesses.django.api.schemas import (
    ApprovalRuleBody,
)
from talktoharnesses.django.asgi import reset_service_for_tests
from talktoharnesses.django.auth import (
    authenticate_bearer_sync,
    issue_token_sync,
    owner_id_for_user,
)
from talktoharnesses.django.models import ConversationAggregate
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
from talktoharnesses.providers.registry import AdapterRegistry
from talktoharnesses.runtime.manager import RuntimeManager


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
def service(db: Any) -> Any:
    reset_service_for_tests()
    persistence = DjangoPersistence()
    registry = AdapterRegistry()
    broker = InProcessCommittedEventBroker(poll_interval=10.0, keepalive_interval=30.0)
    runtime = RuntimeManager(persistence, registry, clock=_now)
    svc = TalkToHarnessesService(persistence, registry, broker, _now, runtime)
    svc._started = True  # type: ignore[attr-defined]
    svc._worker_id = "test"  # type: ignore[attr-defined]
    mark_worker_ready(svc)
    asgi_mod._service = svc  # type: ignore[attr-defined]
    yield svc
    reset_service_for_tests()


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
def test_create_harness_rejects_executable_path(
    service: TalkToHarnessesService, auth_header: str
) -> None:
    del service
    client = Client()
    create = _post_json(
        client,
        "/api/v1/harnesses",
        {
            "name": "local-grok",
            "configuration": {
                "kind": "grok",
                "working_directory": "/tmp/ws",
                "executable_path": "/usr/bin/grok",
            },
        },
        HTTP_AUTHORIZATION=auth_header,
    )
    assert create.status_code == 422


@pytest.mark.django_db(transaction=True)
def test_create_harness_yolo_round_trip(service: TalkToHarnessesService, auth_header: str) -> None:
    del service
    client = Client()
    create = _post_json(
        client,
        "/api/v1/harnesses",
        {
            "name": "yolo-grok",
            "configuration": {
                "kind": "grok",
                "working_directory": "/tmp/ws",
                "yolo": True,
            },
        },
        HTTP_AUTHORIZATION=auth_header,
    )
    assert create.status_code == 201, create.content
    body = create.json()
    assert body["configuration"]["yolo"] is True
    fetched = client.get(
        f"/api/v1/harnesses/{body['id']}",
        HTTP_AUTHORIZATION=auth_header,
    )
    assert fetched.status_code == 200
    assert fetched.json()["configuration"]["yolo"] is True


def test_create_harness_service_tier_round_trip(
    service: TalkToHarnessesService, auth_header: str
) -> None:
    del service
    client = Client()
    create = _post_json(
        client,
        "/api/v1/harnesses",
        {
            "name": "fast-grok",
            "configuration": {
                "kind": "grok",
                "working_directory": "/tmp/ws",
                "service_tier": "priority",
            },
        },
        HTTP_AUTHORIZATION=auth_header,
    )
    assert create.status_code == 201, create.content
    body = create.json()
    assert body["configuration"]["service_tier"] == "priority"
    fetched = client.get(f"/api/v1/harnesses/{body['id']}", HTTP_AUTHORIZATION=auth_header)
    assert fetched.status_code == 200
    assert fetched.json()["configuration"]["service_tier"] == "priority"


def test_create_harness_mcp_servers_round_trip(
    service: TalkToHarnessesService, auth_header: str
) -> None:
    del service
    client = Client()
    servers = [
        {
            "name": "memory",
            "url": "http://127.0.0.1:8001/mcp/projects/7/memory",
            "headers": [{"name": "Authorization", "value": "Bearer tok"}],
        }
    ]
    create = _post_json(
        client,
        "/api/v1/harnesses",
        {
            "name": "mcp-claude",
            "configuration": {
                "kind": "claude",
                "working_directory": "/tmp/ws",
                "mcp_servers": servers,
            },
        },
        HTTP_AUTHORIZATION=auth_header,
    )
    assert create.status_code == 201, create.content
    body = create.json()
    assert body["configuration"]["mcp_servers"] == servers
    fetched = client.get(
        f"/api/v1/harnesses/{body['id']}",
        HTTP_AUTHORIZATION=auth_header,
    )
    assert fetched.status_code == 200
    assert fetched.json()["configuration"]["mcp_servers"] == servers


def test_create_harness_rejects_non_http_mcp_server(
    service: TalkToHarnessesService, auth_header: str
) -> None:
    del service
    response = _post_json(
        Client(),
        "/api/v1/harnesses",
        {
            "name": "bad-mcp",
            "configuration": {
                "kind": "claude",
                "working_directory": "/tmp/ws",
                "mcp_servers": [{"name": "memory", "url": "stdio://not-allowed"}],
            },
        },
        HTTP_AUTHORIZATION=auth_header,
    )
    assert response.status_code == 422, response.content


@pytest.mark.parametrize("isolation_key", ["person-1", "has space", ""])
def test_create_harness_rejects_an_isolation_key_it_cannot_honour(
    service: TalkToHarnessesService, auth_header: str, isolation_key: str
) -> None:
    # Without a sandbox policy every harness of a kind shares one sandbox.
    del service
    response = _post_json(
        Client(),
        "/api/v1/harnesses",
        {
            "name": "keyed-claude",
            "configuration": {
                "kind": "claude",
                "working_directory": "/tmp/ws",
                "isolation_key": isolation_key,
            },
        },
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


def test_harness_configuration_names_an_unset_isolation_key(
    service: TalkToHarnessesService, auth_header: str
) -> None:
    del service
    client = Client()
    create = _post_json(
        client,
        "/api/v1/harnesses",
        {"name": "plain", "configuration": {"kind": "claude", "working_directory": "/tmp/ws"}},
        HTTP_AUTHORIZATION=auth_header,
    )
    assert create.status_code == 201, create.content
    fetched = client.get(f"/api/v1/harnesses/{create.json()['id']}", HTTP_AUTHORIZATION=auth_header)
    assert fetched.json()["configuration"]["isolation_key"] is None


@pytest.mark.django_db(transaction=True)
def test_harness_models_returns_persisted_probe_models(
    service: TalkToHarnessesService, auth_header: str
) -> None:
    user = authenticate_bearer_sync(auth_header)
    owner = owner_id_for_user(user)

    import asyncio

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
def test_submit_turn_requires_idempotency_key(
    service: TalkToHarnessesService, auth_header: str
) -> None:
    client = Client()
    user = authenticate_bearer_sync(auth_header)
    owner = owner_id_for_user(user)

    import asyncio

    async def setup() -> UUID:
        h = await service.create_harness(
            owner,
            name="h",
            configuration=HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp"),
        )
        snap = await service.create_conversation(owner, h.id)
        return snap.detail.conversation.id

    cid = asyncio.run(setup())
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
    service: TalkToHarnessesService, auth_header: str
) -> None:
    client = Client()
    owner = owner_id_for_user(authenticate_bearer_sync(auth_header))

    import asyncio

    async def setup() -> UUID:
        h = await service.create_harness(
            owner,
            name="h",
            configuration=HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp"),
        )
        snap = await service.create_conversation(owner, h.id)
        return snap.detail.conversation.id

    cid = asyncio.run(setup())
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

    import asyncio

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

    import asyncio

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
def test_sse_headers_and_sync_frame(service: TalkToHarnessesService, auth_header: str) -> None:
    client = Client()
    user = authenticate_bearer_sync(auth_header)
    owner = owner_id_for_user(user)

    import asyncio

    async def setup() -> UUID:
        h = await service.create_harness(
            owner,
            name="h",
            configuration=HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp"),
        )
        snap = await service.create_conversation(owner, h.id)
        return snap.detail.conversation.id

    cid = asyncio.run(setup())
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
def test_close_runtime_route(service: TalkToHarnessesService, auth_header: str, user: Any) -> None:
    client = Client()
    owner = owner_id_for_user(user)

    async def setup() -> UUID:
        config = HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp/ws")
        h = await service.create_harness(owner, name="h", configuration=config)
        snap = await service.create_conversation(owner, h.id)
        return snap.detail.conversation.id

    import asyncio

    cid = asyncio.run(setup())
    path = f"/api/v1/conversations/{cid}/runtime/close"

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
    asyncio.run(service.submit_turn(owner, cid, prompt="go", idempotency_key="s1"))
    busy = client.post(path, HTTP_AUTHORIZATION=auth_header)
    assert busy.status_code == 409, busy.content
    assert busy.json()["code"] == "conversation_busy"
