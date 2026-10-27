from __future__ import annotations

import asyncio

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
    assert models.target(None) == "model-1"
    models.applied("model-1")
    assert models.target(None) is None


def test_the_configured_model_is_the_baseline_only_when_none_is_reported() -> None:
    models = TurnModels("demo")
    models.opened(configured="model-1", reported=None)
    assert models.target(None) is None
    assert models.target("model-2") == "model-2"
    models.applied("model-2")
    assert models.target(None) == "model-1"


def test_an_alias_the_session_reports_resolved_is_not_switched_to() -> None:
    # A resume finds the session on how the provider resolved the configured alias.
    models = TurnModels("demo")
    models.opened(configured="sonnet", reported="anthropic/sonnet")
    assert models.target(None) is None


def test_an_empty_model_names_none() -> None:
    models = TurnModels("demo")
    models.opened(configured=None, reported="model-1")
    assert models.target("") is None


def test_an_override_with_no_known_model_is_refused() -> None:
    models = TurnModels("demo")
    models.opened(configured=None, reported=None)
    assert models.target(None) is None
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


def test_a_session_that_reports_its_model_late_takes_overrides() -> None:
    models = TurnModels("demo")
    models.opened(configured=None, reported=None)
    models.settled("model-1")
    assert models.target("model-2") == "model-2"
    models.applied("model-2")
    assert models.target(None) == "model-1"


def test_a_resume_switches_back_from_an_override_to_the_recorded_baseline() -> None:
    # The previous runtime ended with an override in place, which the session reports.
    models = TurnModels("demo")
    models.opened(configured="alias", reported="override", recorded="model-1")
    assert models.target(None) == "model-1"
    models.applied("model-1")
    assert models.target(None) is None


def test_a_resume_that_reports_no_model_switches_to_the_recorded_baseline() -> None:
    models = TurnModels("demo")
    models.opened(configured=None, reported=None, recorded="model-1")
    assert models.target(None) == "model-1"
    assert models.target("model-2") == "model-2"


def test_a_resume_on_its_recorded_baseline_switches_nothing() -> None:
    models = TurnModels("demo")
    models.opened(configured="alias", reported="model-1", recorded="model-1")
    assert models.target(None) is None


def test_only_a_model_the_provider_named_is_recorded() -> None:
    models = TurnModels("demo")
    models.opened(configured="alias", reported="model-1")
    assert models.session_model == "model-1"
    # The configured model may be an alias the session cannot be switched to.
    models.opened(configured="alias", reported=None)
    assert models.session_model is None
    models.settled("model-2")
    assert models.session_model == "model-2"
    models.opened(configured="alias", reported=None, recorded="model-1")
    assert models.session_model == "model-1"


def test_a_resume_with_no_recorded_model_keeps_the_configured_alias() -> None:
    # Neither open reported a model, so nothing was recorded to switch back to.
    models = TurnModels("demo")
    models.opened(configured="alias", reported=None, recorded=None)
    assert models.target(None) is None


def test_a_configured_alias_the_session_settled_on_is_not_recorded() -> None:
    models = TurnModels("demo")
    models.opened(configured="alias", reported="leftover")
    models.settled("alias", reported=False)
    assert models.session_model is None
    assert models.target(None) is None


def test_a_resume_switches_back_to_the_recorded_baseline() -> None:
    models = TurnModels("demo")
    models.opened(configured="alias", reported="override", recorded="model-1")
    switched: list[str] = []

    async def set_model(model: str) -> None:
        switched.append(model)
        models.applied(model)

    asyncio.run(models.switch_back(set_model))
    assert switched == ["model-1"]
    assert models.session_model == "model-1"
    assert models.target(None) is None


async def _refuse(model: str) -> None:
    raise DomainError(ErrorCode.PROVIDER_INCOMPATIBLE, f"refused {model}")


def test_a_refused_baseline_gives_way_to_the_reported_model() -> None:
    # A model the provider retired since it was recorded would fail every turn.
    models = TurnModels("demo")
    models.opened(configured="alias", reported="model-2", recorded="retired")
    asyncio.run(models.switch_back(_refuse))
    assert models.session_model == "model-2"
    assert models.target(None) is None


def test_a_refused_baseline_with_no_reported_model_falls_back_unrecorded() -> None:
    models = TurnModels("demo")
    models.opened(configured="alias", reported=None, recorded="retired")
    asyncio.run(models.switch_back(_refuse))
    assert models.baseline == "alias"
    assert models.session_model is None
    assert models.target(None) is None


def test_only_a_refusal_gives_up_the_recorded_baseline() -> None:
    models = TurnModels("demo")
    models.opened(configured=None, reported="override", recorded="model-1")

    async def lost(model: str) -> None:
        raise DomainError(ErrorCode.PROTOCOL_ERROR, "connection closed")

    with pytest.raises(DomainError, match="connection closed"):
        asyncio.run(models.switch_back(lost))
    assert models.baseline == "model-1"


def test_close_restores_only_a_baseline_the_proxy_did_not_record() -> None:
    models = TurnModels("demo")
    models.opened(configured="model-1", reported=None)
    models.applied("model-2")
    assert models.restore(models.session_model) == "model-1"
    models.applied("model-1")
    assert models.restore(models.session_model) is None

    models.opened(configured="alias", reported="model-1")
    models.applied("model-2")
    # A resume switches back to the recorded baseline itself.
    assert models.restore(models.session_model) is None
    # One settled on since the session opened never reached the proxy.
    models.settled("model-3")
    models.applied("model-2")
    assert models.restore("model-1") == "model-3"
