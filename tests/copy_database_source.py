"""Build a small SQLite TalkToHarnesses database for the copy-command test.

Run as ``python -m tests.copy_database_source <path>`` from the repository root.
It migrates a fresh SQLite file through the normal settings, then writes the
rows the copy must keep: users with a gap in their keys and a deleted user
above the largest key left, an API token, a conversation with its events,
search document and a tool name longer than PostgreSQL's ``varchar(255)`` (as
written before ``limit_tool_name``), a sandbox policy with auto-numbered
revisions dated in the past, and the SQLite supervisor's worker lease. It
prints the keys the test checks as JSON on its last line.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from uuid import uuid4

PAST = datetime(2026, 1, 2, 3, 4, 5, 678901, tzinfo=UTC)
SEARCH_WORD = "pelicanquartz"
LONG_TOOL_NAME = "bash -lc " + "x" * 400


def main(path: str) -> None:
    os.environ["DJANGO_SETTINGS_MODULE"] = "tests.django_settings"
    import tests.django_settings as test_settings

    test_settings.DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": path}}

    import django

    django.setup()

    from django.contrib.auth.models import User
    from django.core.management import call_command
    from tests.phase8_fixtures import NOW, commit_turn, idle_state

    from talktoharnesses.django.models import (
        ApiToken,
        SandboxPolicyRecord,
        SandboxPolicyRevisionRecord,
        ToolRecord,
        WorkerLeaseRecord,
    )
    from talktoharnesses.django.persistence import DjangoPersistence

    call_command("migrate", verbosity=0)
    users = [User.objects.create_user(f"user-{n}", password="x") for n in range(5)]
    users[1].delete()  # A gap a renumbering copy would close.
    deleted_user_pk = users[4].pk
    users[4].delete()  # Its key is above max(pk) and must not be reissued.
    owner = users[0]
    ApiToken.objects.create(
        user=owner,
        jti_digest="ab" * 32,
        issued_at=PAST,
        expires_at=PAST + timedelta(days=30),
    )

    persistence = DjangoPersistence()
    state = idle_state(str(owner.pk), title="Copied conversation")

    async def conversation() -> None:
        saved = await persistence.save_snapshot(state)
        await commit_turn(
            persistence,
            saved,
            prompt="please migrate the database",
            key="copy-1",
            now=NOW,
            assistant_text=f"the {SEARCH_WORD} answer",
            tool=True,
        )

    asyncio.run(conversation())
    tool = ToolRecord.objects.get()
    ToolRecord.objects.filter(pk=tool.pk).update(tool_name=LONG_TOOL_NAME)

    policy = SandboxPolicyRecord.objects.create(
        id=uuid4(), owner_id=str(owner.pk), latest_revision=2
    )
    for revision in (1, 2):
        SandboxPolicyRevisionRecord.objects.create(
            policy=policy, revision=revision, rules={"allow": [revision]}
        )
    SandboxPolicyRevisionRecord.objects.update(created_at=PAST)
    WorkerLeaseRecord.objects.create(
        slot="sqlite-supervisor",
        worker_id="sqlite-worker",
        started_at=PAST,
        heartbeat_at=PAST,
        expires_at=PAST + timedelta(seconds=30),
    )
    print(
        json.dumps(
            {
                "owner_id": str(owner.pk),
                "user_pks": sorted(User.objects.values_list("pk", flat=True)),
                "deleted_user_pk": deleted_user_pk,
                "tool_id": str(tool.pk),
                "conversation_id": str(state.conversation.id),
                "policy_id": str(policy.id),
                "revision_pks": sorted(
                    SandboxPolicyRevisionRecord.objects.values_list("pk", flat=True)
                ),
            }
        )
    )


if __name__ == "__main__":
    main(sys.argv[1])
