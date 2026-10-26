"""The live gates' gateway-denial check, against records the gateway writes."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tests.live.gate import check_gateway_denials
from tests.live.gateway_denials import (
    DENIALS_FILE,
    Denial,
    ExpectedDenial,
    GatewayDenials,
    describe,
    parse_denials,
    unexpected_denials,
)

TRACK = "/aiserver.v1.AnalyticsService/TrackEvents"
TEAM = "/aiserver.v1.DashboardService/GetTeamReposOrEmptyIfNotInTeam"


def _record(host: str, path: str = "", method: str = "") -> str:
    return json.dumps({"reason": "egress_denied", "host": host, "method": method, "path": path})


RECORDS = "".join(
    line + "\n"
    for line in (
        _record("api2.cursor.sh", TRACK, "POST"),
        _record("repo42.cursor.sh"),
        _record("api2.cursor.sh", TEAM, "POST"),
        _record("api2.cursor.sh", TRACK, "POST"),
    )
)
EXPECTED = (
    ExpectedDenial("api2.cursor.sh", "/aiserver.v1.AnalyticsService/*"),
    ExpectedDenial("repo*.cursor.sh"),
)


def test_records_are_parsed_and_a_line_still_being_written_is_left_out() -> None:
    track = Denial("egress_denied", "api2.cursor.sh", TRACK, "POST")
    assert parse_denials(RECORDS + '{"reason": "egr') == [
        track,
        Denial("egress_denied", "repo42.cursor.sh"),
        Denial("egress_denied", "api2.cursor.sh", TEAM, "POST"),
        track,
    ]


def test_only_denials_outside_the_allowlist_are_unexpected() -> None:
    unexpected = unexpected_denials(parse_denials(RECORDS), EXPECTED)
    assert describe(unexpected) == f"egress_denied POST api2.cursor.sh{TEAM}"
    # A method pattern narrows an entry.
    assert unexpected_denials(
        parse_denials(RECORDS)[:1], [ExpectedDenial("api2.cursor.sh", method="GET")]
    )
    # An expected host with another reason is still unexpected.
    port = Denial("port_denied", "repo42.cursor.sh")
    assert unexpected_denials([port, port], EXPECTED) == Counter({port: 2})
    assert describe(Counter({port: 2})) == "port_denied repo42.cursor.sh x2"


def test_every_scope_of_the_proxy_is_read(tmp_path: Path) -> None:
    first, second = tmp_path / ("tth-scope-" + "a" * 24), tmp_path / ("tth-scope-" + "b" * 24)
    first.mkdir()
    second.mkdir()
    (first / DENIALS_FILE).write_text(RECORDS)
    (tmp_path / "not-a-scope").mkdir()
    (tmp_path / "not-a-scope" / DENIALS_FILE).write_text(RECORDS)
    # A scope without denials has no file.
    assert len(GatewayDenials(tmp_path).denials()) == 4


def _live(text: str) -> Any:
    return SimpleNamespace(denials=SimpleNamespace(denials=lambda: parse_denials(text)))


async def test_the_gate_step_names_an_unexpected_denial() -> None:
    with pytest.raises(AssertionError, match=r"DashboardService/GetTeamRepos"):
        await check_gateway_denials(cast(Any, _live(RECORDS)), EXPECTED)
    expected_only = "".join(line + "\n" for line in RECORDS.splitlines()[:2])
    outcome = await check_gateway_denials(cast(Any, _live(expected_only)), EXPECTED)
    assert (outcome.status, outcome.detail) == ("verified", "2 denied, all expected")
