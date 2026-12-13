"""HTTP approval-rule and interaction-audit surface (Phase 6 WP4)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from asgiref.sync import async_to_sync
from django.test import Client
from tests.http_service import create_two_users, install_service, json_request

from talktoharnesses.application.service import TalkToHarnessesService
from talktoharnesses.django.auth import issue_token_sync, owner_id_for_user
from talktoharnesses.domain import (
    ApprovalDecision,
    InteractionKind,
    request_interaction,
    start_turn,
    submit_turn,
)
from talktoharnesses.domain.models import (
    ApprovalRequestPayload,
    CanonicalQuestion,
    CommandApprovalAction,
    PendingInteraction,
    StructuredQuestionPayload,
)
from talktoharnesses.providers.registry import AdapterRegistry


def _now() -> datetime:
    return datetime(2026, 8, 8, 16, 30, 0, tzinfo=UTC)


@pytest.fixture
def service(db: Any) -> Iterator[TalkToHarnessesService]:
    # The approval routes need no ready worker, and the service clock matches
    # the interactions these tests seed at _now().
    yield from install_service(AdapterRegistry(), clock=_now, worker_id="test")


@pytest.fixture
def two_users(db: Any) -> tuple[Any, Any]:
    return create_two_users("rule")


def _auth(user: Any) -> str:
    return f"Bearer {issue_token_sync(user).token}"


def _create_harness(client: Client, header: str) -> str:
    harness = json_request(
        client,
        "post",
        "/api/v1/harnesses",
        {"name": "h", "configuration": {"kind": "grok", "working_directory": "/tmp/ws"}},
        HTTP_AUTHORIZATION=header,
    )
    assert harness.status_code == 201, harness.content
    return str(harness.json()["id"])


def _create_conversation(client: Client, header: str, harness_id: str) -> UUID:
    conv = json_request(
        client,
        "post",
        "/api/v1/conversations",
        {"harness_id": harness_id},
        HTTP_AUTHORIZATION=header,
    )
    assert conv.status_code == 201, conv.content
    return UUID(conv.json()["detail"]["conversation"]["id"])


def _seed_interaction(
    service: TalkToHarnessesService,
    cid: UUID,
    owner: str,
    key: str,
    request: ApprovalRequestPayload | StructuredQuestionPayload,
) -> PendingInteraction:
    """Start a turn on ``cid`` that waits on one open interaction."""

    async def seed() -> PendingInteraction:
        state = await service._persistence.get_snapshot(cid, owner)
        queued = submit_turn(state, prompt=key, idempotency_key=key, now=_now())
        running = start_turn(queued.state, now=_now())
        assert running.state.active_turn is not None
        interaction = PendingInteraction(
            conversation_id=cid,
            turn_id=running.state.active_turn.id,
            kind=(
                InteractionKind.APPROVAL
                if isinstance(request, ApprovalRequestPayload)
                else InteractionKind.STRUCTURED_QUESTION
            ),
            request=request,
            created_at=_now(),
        )
        requested = request_interaction(running.state, interaction, now=_now())
        await service._persistence.commit_facade_mutation(
            cid,
            owner,
            state.conversation.version,
            requested.state,
            (*queued.events, *running.events, *requested.events),
        )
        return interaction

    return async_to_sync(seed)()


_RULE_BODY = {
    "decision": "allow",
    "scope": {"kind": "principal_global"},
    "matcher": {"kind": "exact_argv", "argv": ["ls", "-la"]},
}


@pytest.mark.django_db
def test_approval_rule_crud_and_cursors(service: TalkToHarnessesService, two_users: Any) -> None:
    user_a, _user_b = two_users
    header = _auth(user_a)
    client = Client()

    created = json_request(
        client, "post", "/api/v1/approval-rules", _RULE_BODY, HTTP_AUTHORIZATION=header
    )
    assert created.status_code == 201, created.content
    rule_id = created.json()["id"]
    assert created.json()["decision"] == "allow"
    assert created.json()["matcher"]["argv"] == ["ls", "-la"]

    got = client.get(f"/api/v1/approval-rules/{rule_id}", HTTP_AUTHORIZATION=header)
    assert got.status_code == 200
    assert got.json()["id"] == rule_id

    listed = client.get("/api/v1/approval-rules", HTTP_AUTHORIZATION=header)
    assert listed.status_code == 200
    assert len(listed.json()["items"]) == 1

    replaced = json_request(
        client,
        "put",
        f"/api/v1/approval-rules/{rule_id}",
        {
            "decision": "deny",
            "scope": {"kind": "principal_global"},
            "matcher": {"kind": "exact_argv", "argv": ["rm"]},
        },
        HTTP_AUTHORIZATION=header,
    )
    assert replaced.status_code == 200, replaced.content
    assert replaced.json()["decision"] == "deny"

    deleted = client.delete(f"/api/v1/approval-rules/{rule_id}", HTTP_AUTHORIZATION=header)
    assert deleted.status_code == 204
    missing = client.get(f"/api/v1/approval-rules/{rule_id}", HTTP_AUTHORIZATION=header)
    assert missing.status_code == 404


@pytest.mark.django_db
def test_rule_and_audit_cross_owner_are_404(
    service: TalkToHarnessesService, two_users: Any
) -> None:
    user_a, user_b = two_users
    header_a = _auth(user_a)
    header_b = _auth(user_b)
    client = Client()

    created = json_request(
        client, "post", "/api/v1/approval-rules", _RULE_BODY, HTTP_AUTHORIZATION=header_a
    )
    assert created.status_code == 201
    rule_id = created.json()["id"]

    assert (
        client.get(f"/api/v1/approval-rules/{rule_id}", HTTP_AUTHORIZATION=header_b).status_code
        == 404
    )
    assert (
        client.delete(f"/api/v1/approval-rules/{rule_id}", HTTP_AUTHORIZATION=header_b).status_code
        == 404
    )
    # Unknown id same as cross-owner.
    assert (
        client.get(f"/api/v1/approval-rules/{uuid4()}", HTTP_AUTHORIZATION=header_a).status_code
        == 404
    )
    assert (
        client.get(f"/api/v1/interaction-audits/{uuid4()}", HTTP_AUTHORIZATION=header_a).status_code
        == 404
    )


@pytest.mark.django_db
def test_conversation_scope_missing_or_foreign_returns_404(
    service: TalkToHarnessesService, two_users: Any
) -> None:
    user_a, user_b = two_users
    header_a = _auth(user_a)
    header_b = _auth(user_b)
    client = Client()

    foreign_cid = _create_conversation(client, header_b, _create_harness(client, header_b))
    created = json_request(
        client, "post", "/api/v1/approval-rules", _RULE_BODY, HTTP_AUTHORIZATION=header_a
    )
    assert created.status_code == 201, created.content
    rule_id = created.json()["id"]

    for scope_cid in (uuid4(), foreign_cid):
        body = {
            **_RULE_BODY,
            "scope": {"kind": "conversation", "conversation_id": str(scope_cid)},
        }
        post_resp = json_request(
            client, "post", "/api/v1/approval-rules", body, HTTP_AUTHORIZATION=header_a
        )
        assert post_resp.status_code == 404, post_resp.content
        assert post_resp.json() == {"code": "not_found", "message": "not found"}

        put_resp = json_request(
            client, "put", f"/api/v1/approval-rules/{rule_id}", body, HTTP_AUTHORIZATION=header_a
        )
        assert put_resp.status_code == 404, put_resp.content
        assert put_resp.json() == {"code": "not_found", "message": "not found"}


@pytest.mark.django_db
def test_resolve_create_and_allow_and_audit_list(
    service: TalkToHarnessesService, two_users: Any
) -> None:
    user_a, user_b = two_users
    header_a = _auth(user_a)
    header_b = _auth(user_b)
    client = Client()
    cid = _create_conversation(client, header_a, _create_harness(client, header_a))
    interaction = _seed_interaction(
        service,
        cid,
        owner_id_for_user(user_a),
        "k1",
        ApprovalRequestPayload(
            action=CommandApprovalAction(argv=("ls", "-la")),
            available_decisions=(ApprovalDecision.ALLOW_ONCE, ApprovalDecision.DENY),
        ),
    )

    resolve = json_request(
        client,
        "post",
        f"/api/v1/conversations/{cid}/interactions/{interaction.id}/resolve",
        {
            "decision": "allow_once",
            "create_rule": {
                "decision": "allow",
                "scope": {"kind": "principal_global"},
                "matcher": {"kind": "exact_argv", "argv": ["ls", "-la"]},
            },
        },
        HTTP_AUTHORIZATION=header_a,
    )
    assert resolve.status_code == 202, resolve.content
    cmd = resolve.json()
    assert cmd["kind"] == "answer_interaction"

    again = json_request(
        client,
        "post",
        f"/api/v1/conversations/{cid}/interactions/{interaction.id}/resolve",
        {"decision": "deny"},
        HTTP_AUTHORIZATION=header_a,
    )
    assert again.status_code == 202
    assert again.json()["id"] == cmd["id"]

    audits = client.get("/api/v1/interaction-audits", HTTP_AUTHORIZATION=header_a)
    assert audits.status_code == 200
    items = audits.json()["items"]
    assert len(items) >= 1
    audit_id = items[0]["id"]
    one = client.get(f"/api/v1/interaction-audits/{audit_id}", HTTP_AUTHORIZATION=header_a)
    assert one.status_code == 200
    cross = client.get(
        f"/api/v1/interaction-audits/{audit_id}",
        HTTP_AUTHORIZATION=header_b,
    )
    assert cross.status_code == 404
    body = one.json()
    assert "provider_correlation" not in body


@pytest.mark.django_db
def test_rule_validation_422(service: TalkToHarnessesService, two_users: Any) -> None:
    user_a, _ = two_users
    header = _auth(user_a)
    client = Client()
    bad = json_request(
        client,
        "post",
        "/api/v1/approval-rules",
        {
            "decision": "allow",
            "scope": {"kind": "not_a_scope"},
            "matcher": {"kind": "exact_argv", "argv": ["x"]},
        },
        HTTP_AUTHORIZATION=header,
    )
    assert bad.status_code == 422


@pytest.mark.django_db
def test_draft_update_and_all_decisions_and_structured_question(
    service: TalkToHarnessesService, two_users: Any
) -> None:
    user_a, _ = two_users
    header = _auth(user_a)
    client = Client()
    owner = owner_id_for_user(user_a)
    harness_id = _create_harness(client, header)
    approval = ApprovalRequestPayload(available_decisions=tuple(ApprovalDecision))

    # Draft then resolve.
    cid = _create_conversation(client, header, harness_id)
    interaction = _seed_interaction(service, cid, owner, "draft-1", approval)
    draft = json_request(
        client,
        "patch",
        f"/api/v1/conversations/{cid}/interactions/{interaction.id}/draft",
        {"draft": {"note": "maybe"}},
        HTTP_AUTHORIZATION=header,
    )
    assert draft.status_code == 200, draft.content
    assert draft.json()["draft"] == {"note": "maybe"}
    assert "provider_correlation" not in draft.json()
    resp = json_request(
        client,
        "post",
        f"/api/v1/conversations/{cid}/interactions/{interaction.id}/resolve",
        {"decision": "allow_session"},
        HTTP_AUTHORIZATION=header,
    )
    assert resp.status_code == 202, resp.content

    for decision in ("allow_once", "deny", "cancel"):
        cid = _create_conversation(client, header, harness_id)
        inter = _seed_interaction(service, cid, owner, f"k-{decision}", approval)
        resp = json_request(
            client,
            "post",
            f"/api/v1/conversations/{cid}/interactions/{inter.id}/resolve",
            {"decision": decision},
            HTTP_AUTHORIZATION=header,
        )
        assert resp.status_code == 202, (decision, resp.content)
        assert resp.json()["kind"] == "answer_interaction"

    # Structured question.
    cid = _create_conversation(client, header, harness_id)
    q = _seed_interaction(
        service,
        cid,
        owner,
        "q1",
        StructuredQuestionPayload(questions=(CanonicalQuestion(id="q1", question="ok?"),)),
    )
    resolved = json_request(
        client,
        "post",
        f"/api/v1/conversations/{cid}/interactions/{q.id}/resolve",
        {"answers": {"q1": "yes"}},
        HTTP_AUTHORIZATION=header,
    )
    assert resolved.status_code == 202, resolved.content
