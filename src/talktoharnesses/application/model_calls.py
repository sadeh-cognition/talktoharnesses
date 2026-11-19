"""What a harness sent its model on each model call of a turn, kept by TalkToHarnesses.

When a turn ends, the worker running it asks the turn's adapter for the calls
(``tth_types.adapter.read_model_calls``; every split answers, ``not_recorded``
for a harness whose records it does not read) and stores the answer beside
the conversation, never in its event log: a capture holds every section the
harness sent, often a hundred kilobytes, and the event log streams to every
client. Reading the calls is a separate request
(``GET /conversations/{id}/turns/{turn_id}/model-calls``), which serves each
section's length but not its text; one call's texts are read on their own
(``.../model-calls/{index}/sections``).

Nothing here knows a harness: the adapter reads its harness's records, and
this module only keeps and serves what it answered.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Hashable, Iterable, Mapping
from typing import TypeVar
from uuid import UUID

from tth_types.adapter import HarnessSession, read_model_calls
from tth_types.model_calls import (
    ModelCall,
    PromptSectionKind,
    RecordedModelCalls,
    RecordedPromptSection,
    TurnModelCalls,
    TurnModelCallsReport,
    TurnModelCallsStatus,
)

from talktoharnesses.domain.enums import TERMINAL_TURN_STATUSES, TurnStatus

logger = logging.getLogger(__name__)

# How long a turn's adapter may take to answer, a split's own wait for
# records written late included. The capture runs after the turn's terminal
# events are committed and published, so it delays nothing a client sees.
CAPTURE_TIMEOUT_SECONDS = 45.0
# How long closing a runtime waits for reads of its ended turns still asking
# its session; a read still going after that fails with the closed session.
CLOSE_GRACE_SECONDS = 10.0

RUNNING_REASON = "The turn is still running; its model calls are read once it ends."
NOT_CAPTURED_REASON = "The turn's model calls were not read when it ended."
INCOMPLETE_REASON = "Some of the sections the turn's model calls sent are no longer stored."

_CallKey = TypeVar("_CallKey", bound=Hashable)


async def read_turn_model_calls(
    adapter: object,
    session: HarnessSession,
    turn_id: UUID,
    *,
    timeout: float = CAPTURE_TIMEOUT_SECONDS,
) -> TurnModelCallsReport:
    """Ask ``adapter`` for an ended turn's model calls; never raises but on cancellation.

    An adapter that fails, answers what does not validate, or takes longer
    than ``timeout`` is UNAVAILABLE.
    """
    try:
        report = await asyncio.wait_for(read_model_calls(adapter, session, turn_id), timeout)
    except asyncio.CancelledError:
        raise
    except TimeoutError:
        logger.warning("model calls not read in %ss turn=%s", timeout, turn_id)
        return _unavailable_report("The harness's records were not read in time.")
    except Exception:
        logger.warning("model calls could not be read turn=%s", turn_id, exc_info=True)
        return _unavailable_report("The harness's records could not be read.")
    if report.capture is not None and report.capture.turn_id != turn_id:
        logger.warning(
            "model calls answered for turn %s, asked for %s", report.capture.turn_id, turn_id
        )
        return _unavailable_report("The harness answered for another turn.")
    return report


def _unavailable_report(reason: str) -> TurnModelCallsReport:
    return TurnModelCallsReport(status=TurnModelCallsStatus.UNAVAILABLE, reason=reason)


def first_uses(calls: Iterable[tuple[_CallKey, Iterable[str]]]) -> dict[str, _CallKey]:
    """Each digest the calls sent, with the key of the first call that sent it,
    in the order first sent; ``calls`` are (key, input) in call order."""
    first: dict[str, _CallKey] = {}
    for key, digests in calls:
        for digest in digests:
            first.setdefault(digest, key)
    return first


def recorded_answer(
    turn_id: UUID,
    calls: tuple[ModelCall, ...],
    sections: Mapping[str, RecordedPromptSection],
    *,
    unrecorded: tuple[PromptSectionKind, ...],
    reason: str | None,
) -> TurnModelCalls:
    """A recorded turn's stored calls, served with the sections they sent
    (``sections`` may hold more) once each, in the order first sent.

    UNAVAILABLE when a section they name is no longer stored, which only a
    store written outside ``Persistence.record_turn_model_calls`` could cause.
    """
    order = first_uses((call.index, call.input) for call in calls)
    if any(digest not in sections for digest in order):
        logger.warning("turn %s names sections not stored", turn_id)
        return TurnModelCalls(
            turn_id=turn_id, status=TurnModelCallsStatus.UNAVAILABLE, reason=INCOMPLETE_REASON
        )
    return TurnModelCalls(
        turn_id=turn_id,
        status=TurnModelCallsStatus.RECORDED,
        capture=RecordedModelCalls(
            calls=calls,
            sections=tuple(sections[digest] for digest in order),
            unrecorded=unrecorded,
        ),
        reason=reason,
    )


def turn_model_calls(
    turn_id: UUID, turn_status: TurnStatus, stored: TurnModelCalls | None
) -> TurnModelCalls:
    """The served answer for one turn: what was stored for it once it ended.

    A turn still under way, or one whose answer was never stored, is
    UNAVAILABLE.
    """
    if turn_status not in TERMINAL_TURN_STATUSES:
        return TurnModelCalls(
            turn_id=turn_id, status=TurnModelCallsStatus.UNAVAILABLE, reason=RUNNING_REASON
        )
    if stored is None:
        return TurnModelCalls(
            turn_id=turn_id, status=TurnModelCallsStatus.UNAVAILABLE, reason=NOT_CAPTURED_REASON
        )
    return stored
