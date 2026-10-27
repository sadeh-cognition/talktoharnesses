"""The model a session's turns run on across per-turn model overrides.

Every provider that takes a per-turn model keeps it for the session's later
turns, so a turn that names no model has to switch the session back to its
own model, the baseline. Codex, Grok, Muse Code and Prime Agent all track
the baseline and the model the session runs on now the same way here, and
refuse an override they could not undo instead of leaving it in place.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from tth_types.enums import ErrorCode
from tth_types.errors import DomainError

logger = logging.getLogger(__name__)


class TurnModels:
    """A session's baseline model and the model it runs on now."""

    def __init__(self, harness: str) -> None:
        self._harness = harness
        self.baseline: str | None = None
        self.active: str | None = None
        self._configured: str | None = None
        # Whether the provider named the baseline, rather than it being the
        # configured model taken in place of one the session did not report.
        self._reported = False

    def opened(
        self, *, configured: str | None, reported: str | None, recorded: str | None = None
    ) -> None:
        """A started or resumed session runs on what it reports, which is how the
        provider resolved the configured model.

        The baseline is the one the proxy recorded when the session last started
        or resumed (``ResumeSessionRequest.session_model``): an override the
        previous runtime left in place is what a resumed session reports, so the
        next turn that names no model switches back from it. With none recorded
        (a start, or a binding recorded before the proxy kept the baseline) the
        baseline is the reported model, else the configured one. The configured
        model comes last because it may be an alias the provider reports under
        another name, and switching to it would fail or change the model on
        every turn; it is therefore never recorded (``session_model``).
        """
        self._configured = configured
        if recorded:
            self.baseline = recorded
            self.active = reported
            self._reported = True
            return
        self.baseline = reported or configured
        self.active = self.baseline
        self._reported = reported is not None

    @property
    def session_model(self) -> str | None:
        """The baseline for the proxy to record (``HarnessSession.session_model``),
        when the provider named it: a resume switches back to what is recorded."""
        return self.baseline if self._reported else None

    def settled(self, model: str, *, reported: bool = True) -> None:
        """The session now runs on ``model`` as its own model: a session that
        reported no model when it opened has reported one since, or an adapter
        switched a resumed session to the configured model (``reported=False``:
        an alias, so it is not recorded)."""
        self.baseline = model
        self.active = model
        self._reported = reported

    async def switch_back(self, set_model: Callable[[str], Awaitable[None]]) -> None:
        """Switch a resumed session back to its recorded baseline from an override
        the previous runtime left in place.

        ``set_model`` switches the session and calls ``applied``; it raises
        PROVIDER_INCOMPATIBLE when the provider refuses the model. A refused
        baseline (one the provider retired since, say) would fail every turn
        that names no model, so the session keeps the model it reports as its
        own instead, and the resume records that one.
        """
        model = self.target(None)
        if model is None:
            return
        try:
            await set_model(model)
        except DomainError as exc:
            if exc.code is not ErrorCode.PROVIDER_INCOMPATIBLE:
                raise
            reported = self.active
            logger.warning(
                "%s refused the recorded session model %s; keeping %s",
                self._harness,
                model,
                reported or self._configured,
            )
            self.baseline = reported or self._configured
            self.active = self.baseline
            self._reported = reported is not None

    def target(self, requested: str | None) -> str | None:
        """The model to switch to before a turn, or None to keep the active one."""
        # An empty model names none, as it did before overrides were tracked.
        target = requested or self.baseline
        if target is None or target == self.active:
            return None
        if self.baseline is None:
            raise DomainError(
                ErrorCode.PROVIDER_INCOMPATIBLE,
                f"{self._harness} did not report the session's model, so a turn model "
                "override could not be undone",
                details={"model": target},
            )
        return target

    def applied(self, model: str) -> None:
        self.active = model

    def restore(self, recorded: str | None) -> str | None:
        """The baseline to switch back to before the session closes, else None.

        A resume switches back to the baseline the proxy recorded
        (``recorded``, the session's ``session_model``) itself. One it never
        recorded (the configured model of a session that reported none, or a
        baseline settled on since the session opened) has to be restored here,
        or a resume would take an override left in place for the session's own
        model.
        """
        if self.baseline is None or self.baseline == recorded or self.active == self.baseline:
            return None
        return self.baseline
