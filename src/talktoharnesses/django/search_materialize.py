"""Search-document and derived-title projection helpers for the Django store."""

from __future__ import annotations

from typing import Any

from django.db import models
from django.db.models.functions import Concat

from talktoharnesses.application.search_documents import build_search_document_from_parts
from talktoharnesses.application.titles import derive_title_from_user_message
from talktoharnesses.django._orm import upsert_row
from talktoharnesses.django.models import (
    ConversationAggregate,
    MessageRecord,
    SearchDocument,
    ToolRecord,
)
from talktoharnesses.domain.enums import MessageRole
from talktoharnesses.domain.transitions import ConversationState


def recompute_derived_title(state: ConversationState) -> ConversationState:
    """Refresh ``title_derived`` from the earliest retained user message.

    A conversation that began with copied turns (an import's or a fork's,
    ``TurnRecord.copied``) is titled by the first prompt it received itself,
    and by its earliest copied one until then: a fork starts under its
    source's title and takes its own with its first turn.

    Writes the derived value back into aggregate JSON and copies
    ``display_title`` to the shell column so list, detail, search, and SSE
    observe one title. Native and manual titles are never rewritten.
    """
    cid = state.conversation.id
    earliest = (
        MessageRecord.objects.filter(conversation_id=cid, role=MessageRole.USER.value)
        .order_by("turn__copied", "turn__order_index", "order_index", "message_id")
        .values_list("text", flat=True)
        .first()
    )
    derived = derive_title_from_user_message(earliest) if earliest is not None else None
    if derived == state.conversation.title_derived:
        return state
    conversation = state.conversation.model_copy(update={"title_derived": derived})
    updated = state.model_copy(update={"conversation": conversation})
    ConversationAggregate.objects.filter(conversation_id=cid).update(
        title=conversation.display_title,
        state=updated.model_dump(mode="json"),
    )
    return updated


def write_empty_search_document(state: ConversationState) -> None:
    """Create the initial SearchDocument for a brand-new conversation without
    scanning empty MessageRecord/ToolRecord tables."""
    fields = build_search_document_from_parts(title=state.conversation.display_title)
    upsert_row(
        SearchDocument,
        "conversation_id",
        state.conversation.id,
        {
            "owner_id": state.conversation.owner_id,
            "normalized_text": fields.normalized_text,
            "search_title": fields.search_title,
            "search_body": fields.search_body,
            "snippet_text": fields.snippet_text,
            "updated_at": state.conversation.updated_at,
        },
    )


def refresh_search_document_title_only(state: ConversationState) -> None:
    """Update only the title portion of SearchDocument without re-reading all
    messages and tools of the conversation."""
    cid = state.conversation.id
    title_fields = build_search_document_from_parts(title=state.conversation.display_title)
    new_title = title_fields.search_title
    if new_title:
        normalized_expr: Any = models.Case(
            models.When(
                search_body="",
                then=models.Value(new_title),
            ),
            default=Concat(
                models.Value(f"{new_title} "),
                models.F("search_body"),
                output_field=models.TextField(),
            ),
            output_field=models.TextField(),
        )
    else:
        normalized_expr = models.F("search_body")
    updated = SearchDocument.objects.filter(conversation_id=cid).update(
        owner_id=state.conversation.owner_id,
        search_title=new_title,
        normalized_text=normalized_expr,
        updated_at=state.conversation.updated_at,
    )
    if not updated:
        refresh_search_document(state)


def refresh_search_document(state: ConversationState) -> None:
    """Rebuild portable search fields from retained projection rows + title."""
    cid = state.conversation.id
    message_texts = list(
        MessageRecord.objects.filter(conversation_id=cid).values_list("text", flat=True)
    )
    # Only the searchable columns: ``full_output`` is unbounded and unused here.
    tools = list(
        ToolRecord.objects.filter(conversation_id=cid).values_list(
            "tool_name", "arguments", "paths", "output_tail"
        )
    )
    fields = build_search_document_from_parts(
        title=state.conversation.display_title,
        message_texts=message_texts,
        tool_names=[name for name, _, _, _ in tools],
        tool_arguments=[dict(arguments) for _, arguments, _, _ in tools],
        tool_paths=[str(p) for _, _, paths, _ in tools for p in (paths or [])],
        tool_output_tails=[tail for _, _, _, tail in tools if tail],
    )
    upsert_row(
        SearchDocument,
        "conversation_id",
        cid,
        {
            "owner_id": state.conversation.owner_id,
            "normalized_text": fields.normalized_text,
            "search_title": fields.search_title,
            "search_body": fields.search_body,
            "snippet_text": fields.snippet_text,
            "updated_at": state.conversation.updated_at,
        },
    )
