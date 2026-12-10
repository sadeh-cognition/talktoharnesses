"""Synchronous Django read/projection store for the Phase 5 facade surface.

``DjangoPersistence`` runs these functions on its DB thread via ``@_db_thread``.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from typing import Any, TypeVar, cast
from uuid import UUID

from django.db import connection, models, transaction
from django.db.models.functions import StrIndex, Substr

from talktoharnesses.application.cursors import (
    clamp_page_limit,
    decode_search_cursor,
    encode_cursor,
    encode_search_cursor,
)
from talktoharnesses.application.search_query import (
    BODY_PHRASE_CAP,
    BODY_PHRASE_POINTS,
    BODY_TERM_CAP,
    BODY_TERM_POINTS,
    TITLE_CLAUSE_POINTS,
    TITLE_TERM_CAP,
    TITLE_TERM_POINTS,
    SearchQuery,
    build_snippet,
    escape_fts5_token,
    parse_search_query,
)
from talktoharnesses.application.usage_totals import TOKEN_FIELDS, summarize_usage_parts
from talktoharnesses.domain.enums import (
    InteractionStatus,
    TurnStatus,
)
from talktoharnesses.domain.models import (
    ActivityProjection,
    CommandProjection,
    ConversationDetail,
    ConversationSearchHit,
    ConversationShell,
    ConversationSnapshot,
    InteractionProjection,
    MessageProjection,
    Page,
    PlanProjection,
    ToolProjection,
    TurnProjection,
)
from talktoharnesses.domain.transitions import ConversationState
from talktoharnesses.domain.turn_summaries import (
    TURN_SUMMARY_PROMPT_CHARS,
    ConversationUsage,
    TurnSummaries,
    TurnSummaryQuery,
)

from .models import (
    ActivityRecord,
    ConversationAggregate,
    InteractionRecord,
    MessageRecord,
    PlanRecord,
    SearchDocument,
    ToolRecord,
    TurnRecord,
    UsageRecordRow,
)
from .projections import (
    activity_from_row,
    apply_asc_datetime_cursor,
    apply_desc_datetime_cursor,
    apply_desc_int_cursor,
    interaction_from_row,
    message_from_row,
    not_found,
    plan_from_row,
    shell_from_row,
    tool_from_row,
    turn_from_row,
    turn_summary_from_row,
)

_SNAPSHOT_READ_ATTEMPTS = 3

_SHELL_COLUMNS = (
    "conversation_id",
    "title",
    "status",
    "harness_kind",
    "model",
    "mode",
    "has_pending_interactions",
    "pinned_at",
    "archived_at",
    "snoozed_until",
    "updated_at",
    "latest_activity_at",
)

_SNAPSHOT_COLUMNS = (
    "conversation_id",
    "version",
    "next_event_sequence",
    "state",
)

_INTERACTION_PROJECTION_COLUMNS = (
    "interaction_id",
    "turn_id",
    "kind",
    "status",
    "request",
    "draft",
    "created_at",
)

_MESSAGE_COLUMNS = (
    "message_id",
    "turn_id",
    "role",
    "text",
    "sequence",
    "interrupted",
    "created_at",
    "order_index",
)

_TOOL_COLUMNS = (
    "tool_id",
    "turn_id",
    "tool_name",
    "arguments",
    "outcome",
    "exit_status",
    "paths",
    "output_tail",
    "order_index",
)

_PLAN_COLUMNS = (
    "plan_id",
    "turn_id",
    "items",
    "order_index",
)

_RowT = TypeVar("_RowT", bound=models.Model)
_ProjT = TypeVar("_ProjT")


def _load_state(value: object) -> ConversationState:
    return ConversationState.model_validate(value, strict=False)


def _require_owned_conversation(conversation_id: UUID, owner_id: str) -> None:
    if not conversation_exists(conversation_id, owner_id):
        raise not_found("conversation")


def _page_owned_rows(
    qs: models.QuerySet[_RowT],
    *,
    conversation_id: UUID,
    owner_id: str,
    limit: int,
    to_projection: Callable[[_RowT], _ProjT],
    cursor_for: Callable[[_RowT], str],
) -> Page[_ProjT]:
    """Slice an already-filtered owned-conversation queryset into one cursor page.

    Verifies conversation ownership only when the joined queryset returned no
    rows, so non-empty pages run in a single SQL query.
    """
    page_size = clamp_page_limit(limit)
    rows = list(qs[: page_size + 1])
    if not rows:
        _require_owned_conversation(conversation_id, owner_id)
    items = rows[:page_size]
    next_cursor = cursor_for(items[-1]) if len(rows) > page_size and items else None
    return Page(items=tuple(to_projection(row) for row in items), next_cursor=next_cursor)


def _sql_occurrences(column: str, value: str, params: list[Any]) -> str:
    """Compile the shared complete-token occurrence definition."""
    target = f" {value} "
    params.extend((target, target))
    padded = f"(' ' || COALESCE({column}, '') || ' ')"
    return f"((LENGTH({padded}) - LENGTH(REPLACE({padded}, %s, ''))) / LENGTH(%s))"


def _sql_rank(query: SearchQuery, params: list[Any]) -> str:
    """Compile the fixed public rank formula from its shared constants."""
    cap = "LEAST" if connection.vendor == "postgresql" else "MIN"
    terms: list[str] = []
    for clause in query.positive:
        title_clause = _sql_occurrences("d.search_title", clause.normalized, params)
        terms.append(f"CASE WHEN {title_clause} > 0 THEN {TITLE_CLAUSE_POINTS} ELSE 0 END")
        for token in clause.tokens:
            title_term = _sql_occurrences("d.search_title", token, params)
            terms.append(f"{TITLE_TERM_POINTS} * {cap}({TITLE_TERM_CAP}, {title_term})")
            body_term = _sql_occurrences("d.search_body", token, params)
            terms.append(f"{BODY_TERM_POINTS} * {cap}({BODY_TERM_CAP}, {body_term})")
        if clause.is_phrase:
            body_phrase = _sql_occurrences("d.search_body", clause.normalized, params)
            terms.append(f"{BODY_PHRASE_POINTS} * {cap}({BODY_PHRASE_CAP}, {body_phrase})")
    return " + ".join(terms)


def conversation_exists(conversation_id: UUID, owner_id: str) -> bool:
    return ConversationAggregate.objects.filter(
        conversation_id=conversation_id,
        owner_id=owner_id,
        deleted_at__isnull=True,
    ).exists()


def list_conversations(
    owner_id: str,
    cursor: str | None = None,
    limit: int = 50,
    include_archived: bool = True,
    ids: Collection[UUID] | None = None,
) -> Page[ConversationShell]:
    page_size = clamp_page_limit(limit)
    # Only the 12 shell columns ``shell_from_row`` reads.
    qs = ConversationAggregate.objects.only(*_SHELL_COLUMNS).filter(
        owner_id=owner_id,
        deleted_at__isnull=True,
    )
    if not include_archived:
        qs = qs.filter(archived_at__isnull=True)
    if ids is not None:
        qs = qs.filter(conversation_id__in=list(ids))
    qs = qs.order_by("-updated_at", "-conversation_id")
    qs = apply_desc_datetime_cursor(qs, cursor, "updated_at", "conversation_id")
    rows = list(qs[: page_size + 1])
    items = rows[:page_size]
    next_cursor = None
    if len(rows) > page_size and items:
        last = items[-1]
        next_cursor = encode_cursor(sort=last.updated_at.isoformat(), id=last.conversation_id)
    return Page(items=tuple(shell_from_row(r) for r in items), next_cursor=next_cursor)


def search_conversations(
    owner_id: str,
    query: str,
    cursor: str | None = None,
    limit: int = 50,
) -> Page[ConversationSearchHit]:
    page_size = clamp_page_limit(limit)
    parsed = parse_search_query(query)
    cursor_values = (
        decode_search_cursor(cursor, digest=parsed.digest) if cursor is not None else None
    )

    score_params: list[Any] = []
    score_sql = _sql_rank(parsed, score_params)
    joins = ""
    predicates = [
        "c.owner_id = %s",
        "d.owner_id = %s",
        "c.deleted_at IS NULL",
    ]
    predicate_params: list[Any] = [owner_id, owner_id]
    if connection.vendor == "postgresql":
        for clause in parsed.positive:
            function = (
                "phraseto_tsquery"
                if clause.is_phrase or len(clause.tokens) > 1
                else "plainto_tsquery"
            )
            predicates.append(f"d.search_vector @@ {function}('simple', %s)")
            predicate_params.append(clause.normalized)
    else:
        joins = " JOIN talktoharnesses_search_document_fts f ON f.rowid = d.rowid"
        fts_terms: list[str] = []
        for clause in parsed.positive:
            if clause.is_phrase or len(clause.tokens) > 1:
                fts_terms.append(escape_fts5_token(clause.normalized))
            else:
                fts_terms.extend(escape_fts5_token(token) for token in clause.tokens)
        predicates.append("talktoharnesses_search_document_fts MATCH %s")
        predicate_params.append(" AND ".join(fts_terms))

    filters = parsed.filters
    if filters.pinned is True:
        predicates.append("c.pinned_at IS NOT NULL")
    if filters.archived is True:
        predicates.append("c.archived_at IS NOT NULL")
    if filters.has_interaction is True:
        predicates.append("c.has_pending_interactions = %s")
        predicate_params.append(True)
    if filters.harness is not None:
        predicates.append("c.harness_kind = %s")
        predicate_params.append(filters.harness.value)
    if filters.before is not None:
        predicates.append("c.updated_at < %s")
        predicate_params.append(filters.before)
    if filters.after is not None:
        predicates.append("c.updated_at >= %s")
        predicate_params.append(filters.after)
    for clause in parsed.exclusions:
        exclusion = _sql_occurrences("d.normalized_text", clause.normalized, predicate_params)
        predicates.append(f"{exclusion} = 0")

    inner_sql = (
        "SELECT c.conversation_id, c.updated_at, "
        f"{score_sql} AS search_rank "
        "FROM talktoharnesses_search_document d "
        "JOIN talktoharnesses_conversation c "
        f"ON c.conversation_id = d.conversation_id{joins} "
        f"WHERE {' AND '.join(predicates)}"
    )
    params = score_params + predicate_params
    outer_predicate = ""
    if cursor_values is not None:
        cursor_rank, cursor_updated, cursor_id = cursor_values
        database_cursor_updated = connection.ops.adapt_datetimefield_value(cursor_updated)
        database_cursor_id: Any = cursor_id if connection.vendor == "postgresql" else cursor_id.hex
        outer_predicate = (
            "WHERE (search_rank < %s "
            "OR (search_rank = %s AND updated_at < %s) "
            "OR (search_rank = %s AND updated_at = %s AND conversation_id < %s)) "
        )
        params.extend(
            (
                cursor_rank,
                cursor_rank,
                database_cursor_updated,
                cursor_rank,
                database_cursor_updated,
                database_cursor_id,
            )
        )
    sql = (
        "SELECT conversation_id, search_rank "
        f"FROM ({inner_sql}) ranked {outer_predicate}"
        "ORDER BY search_rank DESC, updated_at DESC, conversation_id DESC "
        "LIMIT %s"
    )
    params.append(page_size + 1)
    with connection.cursor() as db_cursor:
        db_cursor.execute(sql, params)
        ranked_ids = [(UUID(str(row[0])), int(row[1])) for row in db_cursor.fetchall()]
    if not ranked_ids:
        return Page(items=(), next_cursor=None)

    selected = ranked_ids[:page_size]
    selected_ids = [conversation_id for conversation_id, _score in selected]
    # Fetch shell columns and snippet text in one joined query; state and
    # indexed search text stay in the database.
    rows = {
        row.conversation_id: row
        for row in ConversationAggregate.objects.select_related("search")
        .filter(conversation_id__in=selected_ids)
        .only(*_SHELL_COLUMNS, "search__snippet_text")
    }
    page_rows = [(score, rows[conversation_id]) for conversation_id, score in selected]
    next_cursor = None
    if len(ranked_ids) > page_size and page_rows:
        last_score, last_row = page_rows[-1]
        next_cursor = encode_search_cursor(
            rank=last_score,
            updated_at=last_row.updated_at.isoformat(),
            id=last_row.conversation_id,
            digest=parsed.digest,
        )

    hits: list[ConversationSearchHit] = []
    for _score, row in page_rows:
        search_doc = cast(SearchDocument, row.search)
        hits.append(
            ConversationSearchHit(
                conversation=shell_from_row(row),
                snippet=build_snippet(parsed, search_doc.snippet_text),
            )
        )
    return Page(items=tuple(hits), next_cursor=next_cursor)


def get_conversation_snapshot(
    conversation_id: UUID,
    owner_id: str,
    include_deleted: bool = False,
) -> ConversationSnapshot:
    """Read a consistent snapshot without taking the aggregate write lock."""
    query = ConversationAggregate.objects.filter(
        conversation_id=conversation_id,
        owner_id=owner_id,
    )
    if not include_deleted:
        query = query.filter(deleted_at__isnull=True)
    narrow = query.only(*_SNAPSHOT_COLUMNS)
    for _ in range(_SNAPSHOT_READ_ATTEMPTS):
        row = narrow.first()
        if row is None:
            raise not_found("conversation")
        snapshot = _build_conversation_snapshot(row)
        current = query.values_list("version", "next_event_sequence").first()
        if current == (row.version, row.next_event_sequence):
            return snapshot
    with transaction.atomic():
        row = narrow.select_for_update().first()
        if row is None:
            raise not_found("conversation")
        return _build_conversation_snapshot(row)


def _build_conversation_snapshot(row: ConversationAggregate) -> ConversationSnapshot:
    conversation_id = row.conversation_id
    state = _load_state(row.state)
    high_water = max(0, row.next_event_sequence - 1)

    user_turns = list(
        TurnRecord.objects.filter(
            conversation_id=conversation_id,
            user_message_id__isnull=False,
        ).order_by("-order_index", "-turn_id")[:20]
    )
    # Present newest-first selection in chronological order for the detail payload.
    user_turns.reverse()
    turn_projections = tuple(turn_from_row(t) for t in user_turns)
    turn_ids = [turn.turn_id for turn in user_turns]
    turn_order = {turn.turn_id: turn.order_index for turn in user_turns}
    # Avoid joining TurnRecord solely to sort by turn__order_index: the 20
    # turns' order_index values are already in memory.
    message_rows = list(MessageRecord.objects.filter(turn_id__in=turn_ids).only(*_MESSAGE_COLUMNS))
    message_rows.sort(
        key=lambda m: (
            turn_order[cast(UUID, m.turn_id)],
            m.order_index,
            m.created_at,
            m.message_id,
        )
    )
    messages = tuple(message_from_row(message) for message in message_rows)
    tool_rows = list(ToolRecord.objects.filter(turn_id__in=turn_ids).only(*_TOOL_COLUMNS))
    tool_rows.sort(
        key=lambda t: (
            turn_order[cast(UUID, t.turn_id)],
            t.order_index,
            t.tool_id,
        )
    )
    tools = tuple(tool_from_row(tool) for tool in tool_rows)
    plans = tuple(
        plan_from_row(plan)
        for plan in PlanRecord.objects.filter(turn_id__in=turn_ids)
        .only(*_PLAN_COLUMNS)
        .order_by("order_index", "plan_id")
    )
    activity = tuple(
        activity_from_row(item)
        for item in ActivityRecord.objects.filter(
            conversation_id=conversation_id,
            parent_turn_id__in=turn_ids,
        ).order_by("created_at", "activity_id")
    )

    pending_rows = (
        InteractionRecord.objects.filter(
            conversation_id=conversation_id,
            status__in=(InteractionStatus.PENDING.value, InteractionStatus.DRAFT.value),
        )
        .only(*_INTERACTION_PROJECTION_COLUMNS)
        .order_by("created_at", "interaction_id")
    )
    pending = tuple(interaction_from_row(r) for r in pending_rows)

    active_command = None
    if state.active_turn is not None and state.active_turn.command_id is not None:
        cmd = state.commands.get(state.active_turn.command_id)
        if cmd is not None:
            active_command = CommandProjection.from_command(cmd)
    elif state.queued_turn is not None and state.queued_turn.command_id is not None:
        cmd = state.commands.get(state.queued_turn.command_id)
        if cmd is not None:
            active_command = CommandProjection.from_command(cmd)

    detail = ConversationDetail(
        conversation=state.conversation,
        **ConversationDetail.binding_projection(state.binding),
        turns=turn_projections,
        messages=messages,
        tools=tools,
        plans=plans,
        activity=activity,
        pending_interactions=pending,
        active_command=active_command,
    )
    return ConversationSnapshot(sequence=high_water, detail=detail)


def get_high_water_sequence(
    conversation_id: UUID,
    owner_id: str,
    include_deleted: bool = False,
) -> int:
    query = ConversationAggregate.objects.filter(
        conversation_id=conversation_id,
        owner_id=owner_id,
    )
    if not include_deleted:
        query = query.filter(deleted_at__isnull=True)
    # One column, not the row with its state blob: streams read this on
    # every wakeup.
    next_sequence = query.values_list("next_event_sequence", flat=True).first()
    if next_sequence is None:
        raise not_found("conversation")
    return max(0, next_sequence - 1)


def get_turn(
    conversation_id: UUID,
    owner_id: str,
    turn_id: UUID,
) -> TurnProjection:
    row = TurnRecord.objects.filter(
        conversation_id=conversation_id,
        turn_id=turn_id,
        conversation__owner_id=owner_id,
        conversation__deleted_at__isnull=True,
    ).first()
    if row is None:
        _require_owned_conversation(conversation_id, owner_id)
        raise not_found("turn")
    return turn_from_row(row)


def owned_turn_status(conversation_id: UUID, owner_id: str, turn_id: UUID) -> TurnStatus:
    # Ownership and the turn in one query; when it finds nothing, the
    # ownership check alone says which of the two is missing.
    status = (
        TurnRecord.objects.filter(
            conversation_id=conversation_id,
            turn_id=turn_id,
            conversation__owner_id=owner_id,
            conversation__deleted_at__isnull=True,
        )
        .values_list("status", flat=True)
        .first()
    )
    if status is None:
        _require_owned_conversation(conversation_id, owner_id)
        raise not_found("turn")
    return TurnStatus(status)


def page_turns(
    conversation_id: UUID,
    owner_id: str,
    cursor: str | None = None,
    limit: int = 50,
) -> Page[TurnProjection]:
    qs = TurnRecord.objects.filter(
        conversation_id=conversation_id,
        conversation__owner_id=owner_id,
        conversation__deleted_at__isnull=True,
    ).order_by("-order_index", "-turn_id")
    qs = apply_desc_int_cursor(qs, cursor, "order_index", "turn_id")
    return _page_owned_rows(
        qs,
        conversation_id=conversation_id,
        owner_id=owner_id,
        limit=limit,
        to_projection=turn_from_row,
        cursor_for=lambda row: encode_cursor(sort=str(row.order_index), id=row.turn_id),
    )


def query_turn_summaries(owner_id: str, query: TurnSummaryQuery) -> TurnSummaries:
    page_size = clamp_page_limit(query.limit)
    qs = TurnRecord.objects.filter(
        conversation_id__in=list(query.conversation_ids),
        conversation__owner_id=owner_id,
        conversation__deleted_at__isnull=True,
        # The turns the conversations ran: one an import or a fork copied
        # is their history, and no run of theirs.
        copied=False,
    )
    if query.before is not None:
        keyset = models.Q(created_at__lt=query.before)
        if query.before_id is not None:
            keyset |= models.Q(created_at=query.before, turn_id__lt=query.before_id)
        qs = qs.filter(keyset)
    if query.since is not None:
        qs = qs.filter(created_at__gte=query.since)
    if query.statuses is not None:
        qs = qs.filter(status__in=[status.value for status in query.statuses])
    if query.harness_kinds is not None:
        qs = qs.filter(conversation__harness_kind__in=[k.value for k in query.harness_kinds])
    if query.text:
        messages = MessageRecord.objects.filter(message_id=models.OuterRef("user_message_id"))
        if query.text_before:
            messages = messages.annotate(
                marker_at=StrIndex("text", models.Value(query.text_before))
            ).annotate(
                searched=models.Case(
                    models.When(
                        marker_at__gt=0,
                        then=Substr("text", 1, models.F("marker_at") - 1),
                    ),
                    default=models.F("text"),
                    output_field=models.TextField(),
                )
            )
            messages = messages.filter(searched__icontains=query.text)
        else:
            messages = messages.filter(text__icontains=query.text)
        qs = qs.filter(models.Exists(messages))
    rows = list(
        qs.select_related("usagerecordrow")
        .only(
            "turn_id",
            "conversation_id",
            "status",
            "user_message_id",
            "created_at",
            "started_at",
            "completed_at",
            "usagerecordrow__turn_id",
            "usagerecordrow__input_tokens",
            "usagerecordrow__output_tokens",
            "usagerecordrow__total_tokens",
            "usagerecordrow__cached_input_tokens",
            "usagerecordrow__cost",
            "usagerecordrow__currency",
        )
        .annotate(
            summary_title=models.F("conversation__title"),
            summary_harness_kind=models.F("conversation__harness_kind"),
            summary_model=models.F("conversation__model"),
        )
        .order_by("-created_at", "-turn_id")[: page_size + 1]
    )
    page = rows[:page_size]
    turn_ids = [row.turn_id for row in page]
    tool_counts: dict[UUID, int] = {
        turn_id: count
        for turn_id, count in ToolRecord.objects.filter(turn_id__in=turn_ids)
        .values("turn_id")
        .annotate(count=models.Count("tool_id"))
        .values_list("turn_id", "count")
    }
    message_ids = [row.user_message_id for row in page if row.user_message_id is not None]
    prompts: dict[UUID, str] = {
        message_id: prompt
        for message_id, prompt in MessageRecord.objects.filter(message_id__in=message_ids)
        .annotate(prompt=Substr("text", 1, TURN_SUMMARY_PROMPT_CHARS))
        .values_list("message_id", "prompt")
    }
    return TurnSummaries(
        items=tuple(
            turn_summary_from_row(
                row,
                prompt=prompts.get(row.user_message_id, "")
                if row.user_message_id is not None
                else "",
                tool_calls=tool_counts.get(row.turn_id, 0),
            )
            for row in page
        ),
        has_more=len(rows) > page_size,
    )


def conversation_usage(
    owner_id: str,
    conversation_ids: Collection[UUID],
) -> tuple[ConversationUsage, ...]:
    owned = list(
        ConversationAggregate.objects.filter(
            owner_id=owner_id,
            deleted_at__isnull=True,
            conversation_id__in=list(conversation_ids),
        )
        .order_by("conversation_id")
        .values_list("conversation_id", flat=True)
    )
    if not owned:
        return ()
    turn_totals = {
        row["conversation_id"]: row
        # Its own turns: the ones an import or a fork copied are not counted.
        for row in TurnRecord.objects.filter(conversation_id__in=owned, copied=False)
        .values("conversation_id")
        .annotate(
            turns=models.Count("turn_id"),
            first_turn_at=models.Min("created_at"),
        )
    }
    # Aggregate uncosted rows (cost IS NULL) in SQL; pass costed rows as light
    # tuples to ``summarize_usage_parts`` so exact Decimal addition and
    # currency ordering stay in ``application.usage_totals``.
    uncosted_sums: dict[UUID, dict[str, int | None]] = {
        row["conversation_id"]: {field: row[field] for field in TOKEN_FIELDS}
        for row in UsageRecordRow.objects.filter(conversation_id__in=owned, cost__isnull=True)
        .values("conversation_id")
        .annotate(**{field: models.Sum(field) for field in TOKEN_FIELDS})
    }
    costed_by_conv: dict[UUID, list[tuple[str | None, str | None, tuple[int | None, ...]]]] = {}
    for row in UsageRecordRow.objects.filter(
        conversation_id__in=owned, cost__isnull=False
    ).values_list("conversation_id", "currency", "cost", *TOKEN_FIELDS):
        cid = cast(UUID, row[0])
        costed_by_conv.setdefault(cid, []).append(
            (
                cast(str | None, row[1]),
                cast(str | None, row[2]),
                cast(tuple[int | None, ...], row[3:]),
            )
        )
    return tuple(
        summarize_usage_parts(
            conversation_id,
            turns=int(turn_totals.get(conversation_id, {}).get("turns", 0)),
            first_turn_at=turn_totals.get(conversation_id, {}).get("first_turn_at"),
            uncosted_sums=uncosted_sums.get(conversation_id),
            costed_rows=costed_by_conv.get(conversation_id, ()),
        )
        for conversation_id in owned
    )


def page_messages(
    conversation_id: UUID,
    owner_id: str,
    cursor: str | None = None,
    limit: int = 50,
) -> Page[MessageProjection]:
    qs = (
        MessageRecord.objects.filter(
            conversation_id=conversation_id,
            conversation__owner_id=owner_id,
            conversation__deleted_at__isnull=True,
        )
        .only(*_MESSAGE_COLUMNS)
        .order_by("-order_index", "-message_id")
    )
    qs = apply_desc_int_cursor(qs, cursor, "order_index", "message_id")
    return _page_owned_rows(
        qs,
        conversation_id=conversation_id,
        owner_id=owner_id,
        limit=limit,
        to_projection=message_from_row,
        cursor_for=lambda row: encode_cursor(sort=str(row.order_index), id=row.message_id),
    )


def page_tools(
    conversation_id: UUID,
    owner_id: str,
    cursor: str | None = None,
    limit: int = 50,
) -> Page[ToolProjection]:
    qs = (
        ToolRecord.objects.filter(
            conversation_id=conversation_id,
            conversation__owner_id=owner_id,
            conversation__deleted_at__isnull=True,
        )
        .only(*_TOOL_COLUMNS)
        .order_by("-order_index", "-tool_id")
    )
    qs = apply_desc_int_cursor(qs, cursor, "order_index", "tool_id")
    return _page_owned_rows(
        qs,
        conversation_id=conversation_id,
        owner_id=owner_id,
        limit=limit,
        to_projection=tool_from_row,
        cursor_for=lambda row: encode_cursor(sort=str(row.order_index), id=row.tool_id),
    )


def page_plans(
    conversation_id: UUID,
    owner_id: str,
    cursor: str | None = None,
    limit: int = 50,
) -> Page[PlanProjection]:
    qs = (
        PlanRecord.objects.filter(
            conversation_id=conversation_id,
            conversation__owner_id=owner_id,
            conversation__deleted_at__isnull=True,
        )
        .only(*_PLAN_COLUMNS)
        .order_by("-order_index", "-plan_id")
    )
    qs = apply_desc_int_cursor(qs, cursor, "order_index", "plan_id")
    return _page_owned_rows(
        qs,
        conversation_id=conversation_id,
        owner_id=owner_id,
        limit=limit,
        to_projection=plan_from_row,
        cursor_for=lambda row: encode_cursor(sort=str(row.order_index), id=row.plan_id),
    )


def page_activity(
    conversation_id: UUID,
    owner_id: str,
    cursor: str | None = None,
    limit: int = 50,
) -> Page[ActivityProjection]:
    qs = ActivityRecord.objects.filter(
        conversation_id=conversation_id,
        conversation__owner_id=owner_id,
        conversation__deleted_at__isnull=True,
    ).order_by("-created_at", "-activity_id")
    qs = apply_desc_datetime_cursor(qs, cursor, "created_at", "activity_id")
    return _page_owned_rows(
        qs,
        conversation_id=conversation_id,
        owner_id=owner_id,
        limit=limit,
        to_projection=activity_from_row,
        cursor_for=lambda row: encode_cursor(sort=row.created_at.isoformat(), id=row.activity_id),
    )


def page_pending_interactions(
    conversation_id: UUID,
    owner_id: str,
    cursor: str | None = None,
    limit: int = 50,
) -> Page[InteractionProjection]:
    qs = (
        InteractionRecord.objects.filter(
            conversation_id=conversation_id,
            conversation__owner_id=owner_id,
            conversation__deleted_at__isnull=True,
            status__in=(InteractionStatus.PENDING.value, InteractionStatus.DRAFT.value),
        )
        .only(*_INTERACTION_PROJECTION_COLUMNS)
        .order_by("created_at", "interaction_id")
    )
    qs = apply_asc_datetime_cursor(qs, cursor, "created_at", "interaction_id")
    return _page_owned_rows(
        qs,
        conversation_id=conversation_id,
        owner_id=owner_id,
        limit=limit,
        to_projection=interaction_from_row,
        cursor_for=lambda row: encode_cursor(
            sort=row.created_at.isoformat(), id=row.interaction_id
        ),
    )
