from __future__ import annotations

import pytest

from tth_types.enums import ErrorCode
from tth_types.errors import DomainError
from tth_types.turn_model import TurnModels


def test_an_override_is_undone_on_the_next_turn() -> None:
    models = TurnModels("demo")
    # The reported model is how the provider resolved the configured one.
    models.opened(configured="alias", reported="model-1")
    assert models.target(None) is None
    assert models.target("model-2") == "model-2"
    models.applied("model-2")
    assert models.restore() == "model-1"
    assert models.target(None) == "model-1"
    models.applied("model-1")
    assert models.restore() is None


def test_the_configured_model_is_the_baseline_only_when_none_is_reported() -> None:
    models = TurnModels("demo")
    models.opened(configured="model-1", reported=None)
    assert models.target(None) is None
    assert models.target("model-2") == "model-2"
    models.applied("model-2")
    assert models.restore() == "model-1"


def test_an_alias_the_session_reports_resolved_is_not_switched_to() -> None:
    # A resume finds the session on how the provider resolved the configured alias.
    models = TurnModels("demo")
    models.opened(configured="sonnet", reported="anthropic/sonnet")
    assert models.target(None) is None
    assert models.restore() is None


def test_an_empty_model_names_none() -> None:
    models = TurnModels("demo")
    models.opened(configured=None, reported="model-1")
    assert models.target("") is None


def test_an_override_with_no_known_model_is_refused() -> None:
    models = TurnModels("demo")
    models.opened(configured=None, reported=None)
    assert models.target(None) is None
    assert models.restore() is None
    with pytest.raises(DomainError, match="demo did not report") as raised:
        models.target("model-2")
    assert raised.value.code is ErrorCode.PROVIDER_INCOMPATIBLE


def test_a_settled_model_becomes_the_baseline() -> None:
    # A resume reported an override the previous runtime left in place, and the
    # adapter switched the session to the configured model.
    models = TurnModels("demo")
    models.opened(configured="model-1", reported="leftover")
    models.applied("model-1")
    models.settled("model-1")
    assert models.target(None) is None
    assert models.restore() is None


def test_a_session_that_reports_its_model_late_takes_overrides() -> None:
    models = TurnModels("demo")
    models.opened(configured=None, reported=None)
    models.settled("model-1")
    assert models.target("model-2") == "model-2"
    models.applied("model-2")
    assert models.restore() == "model-1"
