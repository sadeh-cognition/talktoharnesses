"""The model a session's turns run on across per-turn model overrides.

Every provider that takes a per-turn model keeps it for the session's later
turns, so a turn that names no model has to switch the session back to its
own model, the baseline. Codex, Grok, Muse Code and Prime Agent all track
the baseline and the model the session runs on now the same way here, and
refuse an override they could not undo instead of leaving it in place.
"""

from __future__ import annotations

from tth_types.enums import ErrorCode
from tth_types.errors import DomainError


class TurnModels:
    """A session's baseline model and the model it runs on now."""

    def __init__(self, harness: str) -> None:
        self._harness = harness
        self.baseline: str | None = None
        self.active: str | None = None

    def opened(self, *, configured: str | None, reported: str | None) -> None:
        """A started or resumed session runs on what it reports, which is how the
        provider resolved the configured model; that is also its baseline.

        The configured model cannot be the baseline of a resumed session: it may
        be an alias the provider reports under another name, and switching to it
        would fail or change the model on every turn. An override the previous
        runtime left in place therefore becomes the baseline; adapters switch
        back before they close (``restore``) so a runtime that ends cleanly
        leaves none.
        """
        self.baseline = reported or configured
        self.active = self.baseline

    def settled(self, model: str) -> None:
        """The session now runs on ``model`` as its own model: an adapter switched a
        resumed session to the configured model, or a session that reported no
        model when it opened has reported one since."""
        self.baseline = model
        self.active = model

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

    def restore(self) -> str | None:
        """The baseline to switch back to while an override is active, else None."""
        if self.baseline is None or self.active == self.baseline:
            return None
        return self.baseline
