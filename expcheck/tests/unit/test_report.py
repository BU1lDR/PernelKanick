"""Rendering and exit codes: what a person (table) and a script (JSON) see."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from expcheck.api import TESTED_SERVER_VERSION, Metric
from expcheck.diagnose import HOPS, HopResult, evaluate_hops
from expcheck.report import Report, exit_code, render_json, render_table
from tests.unit.helpers import clean_ledger, clean_observation

GOLDEN = Path(__file__).parent / "golden"
SCENARIO = {"name": "known-lift", "n": 400, "control_rate": 0.2, "treatment_rate": 0.35, "inject": []}
SECRET = "tok-SECRET-123"


def hop(number: int, status: str = "PASS", detail: str = "ok", cause=None, fix=None, docs=()) -> HopResult:
    return HopResult(number, HOPS[number - 1], status, detail, cause, fix, tuple(docs))


def report_of(results, **changes) -> Report:
    fields = dict(
        server="http://localhost:8000", server_version=TESTED_SERVER_VERSION, scenario=SCENARIO, results=list(results),
        duration_s=38.2, rest_calls=57, events_sent=511,
    )  # fmt: skip
    return Report(**{**fields, **changes})


def passing() -> list[HopResult]:
    return [hop(n) for n in range(1, 9)]


def golden(name: str) -> str:
    return (GOLDEN / name).read_text(encoding="utf-8")


def test_render_table_matches_golden():
    ledger = clean_ledger()
    clean = report_of(evaluate_hops(ledger, clean_observation(ledger)))
    assert render_table(clean) + "\n" == golden("pass.txt")


def test_render_table_of_the_f1_fault_matches_golden():
    ledger = clean_ledger()
    obs = replace(clean_observation(ledger), metric=Metric(7, "expcheck_ab12cd34_metric", "Calc_Done"))
    results = evaluate_hops(ledger, obs)
    assert [r.status for r in results] == ["PASS"] * 5 + ["FAIL", "PASS", "SKIP", "SKIP"]
    failing = report_of(results, scenario={**SCENARIO, "inject": ["F1"]})
    assert render_table(failing) + "\n" == golden("fail_f1.txt")


def test_render_table_is_ascii():
    clean = report_of([hop(1, detail="café → ok")] + passing()[1:])
    text = render_table(clean)
    assert text.isascii() and "caf? ? ok" in text
    assert render_json(clean).isascii()


def test_a_server_other_than_the_tested_one_is_named_in_the_header():
    assert render_table(report_of(passing())).splitlines()[0] == "server http://localhost:8000   flagsmith 2.295.2"
    other = render_table(report_of(passing(), server_version="2.300.1")).splitlines()[0]
    assert other == f"server http://localhost:8000   flagsmith 2.300.1 (expcheck was tested against {TESTED_SERVER_VERSION})"
    unknown = render_table(report_of(passing(), server_version=None)).splitlines()[0]
    assert unknown == "server http://localhost:8000   flagsmith unknown"


def test_scenario_line_names_equal_rates_and_injected_faults():
    aa = {"name": "a/a", "n": 100, "control_rate": 0.25, "treatment_rate": 0.25, "inject": ["F1", "F3"]}
    line = render_table(report_of(passing(), scenario=aa)).splitlines()[1]
    assert line == "scenario a/a   N=100   control 25% / treatment 25%   inject F1,F3"


def test_result_line_counts_and_exit_codes():
    last = lambda r: render_table(r).splitlines()[-1]  # noqa: E731
    mixed = [hop(1), hop(2, "FAIL", cause="x"), hop(3, "SKIP", "blocked by warehouse")] + [hop(n, "SKIP") for n in range(4, 9)]
    assert last(report_of(mixed)) == "result: FAIL (1/8 passed, 1 failed, 6 skipped)   38 s   exit 1"
    skipped = passing()[:7] + [hop(8, "SKIP")]
    assert last(report_of(skipped)) == "result: SKIP (7/8 passed, 1 skipped)   38 s   exit 2"
    assert last(report_of(skipped, allow_skip=True)) == "result: SKIP (7/8 passed, 1 skipped)   38 s   exit 0"
    assert last(report_of(passing())) == "result: PASS (8/8)   38 s   exit 0"


def test_failure_lines_wrap_under_the_status_column_and_name_the_docs():
    fix = "word " * 40
    failing = hop(6, "FAIL", "the detail " * 12, cause="c", fix=fix.strip(), docs=(2, 4))
    lines = render_table(report_of([failing])).splitlines()[2:-1]
    assert lines[0].startswith(" FAIL metric-name   the detail the detail")
    assert all(line.startswith(" " * 20) for line in lines[1:]) and all(len(line) <= 100 for line in lines)
    assert lines[-1] == " " * 20 + "(docs: run-an-experiment, troubleshooting items 2 and 4)"
    assert sum("word word" in line for line in lines) >= 2  # the fix wrapped over several lines


@pytest.mark.parametrize(
    "docs, said",
    [((), None), ((6,), "item 6"), ((2, 4), "items 2 and 4"), ((1, 2, 3), "items 1, 2 and 3")],
)
def test_docs_line_wording(docs, said):
    text = render_table(report_of([hop(3, "FAIL", "d", cause="c", fix="f", docs=docs)]))
    if said is None:
        assert "(docs:" not in text
    else:
        assert f"(docs: run-an-experiment, troubleshooting {said})" in text


def test_a_passing_detail_is_never_wrapped():
    long = hop(5, detail="x" * 150)
    assert render_table(report_of([long])).splitlines()[2] == " PASS transport     " + "x" * 150


def test_a_passing_detail_stays_on_one_line_even_if_the_server_put_a_newline_in_it():
    text = render_table(report_of([hop(5, detail="first\nsecond\tthird")]))
    assert text.splitlines()[2] == " PASS transport     first second third"


def test_exit_code_rules():
    ok, fail, skip = hop(1), hop(2, "FAIL"), hop(3, "SKIP")
    assert exit_code([ok, ok]) == 0
    assert exit_code([ok, fail]) == 1
    assert exit_code([fail, skip]) == 1
    assert exit_code([ok, skip]) == 2
    assert exit_code([ok, skip], allow_skip=True) == 0
    assert exit_code([fail, skip], allow_skip=True) == 1


def test_json_schema_keys():
    mixed = [hop(1), hop(2, "FAIL", "d", cause="c", fix="f", docs=(1,)), hop(3, "SKIP", "blocked by warehouse")]
    data = json.loads(render_json(report_of(mixed)))
    assert list(data) == [
        "version", "server", "flagsmith_version", "scenario", "results", "summary", "exit_code", "duration_s", "rest_calls", "events_sent",
    ]  # fmt: skip
    assert data["version"] == 1 and data["server"] == "http://localhost:8000" and data["flagsmith_version"] == "2.295.2"
    assert data["scenario"] == SCENARIO
    assert data["summary"] == {"passed": 1, "failed": 1, "skipped": 1} and data["exit_code"] == 1
    assert (data["duration_s"], data["rest_calls"], data["events_sent"]) == (38.2, 57, 511)
    assert [list(r) for r in data["results"]] == [["hop", "name", "status", "detail", "cause", "fix", "docs_items"]] * 3
    assert data["results"][1] == {"hop": 2, "name": "warehouse", "status": "FAIL", "detail": "d", "cause": "c", "fix": "f", "docs_items": [1]}
    assert data["results"][0]["cause"] is None and data["results"][0]["docs_items"] == []


def test_json_exit_code_follows_allow_skip():
    skipped = passing()[:7] + [hop(8, "SKIP")]
    assert json.loads(render_json(report_of(skipped)))["exit_code"] == 2
    assert json.loads(render_json(report_of(skipped, allow_skip=True)))["exit_code"] == 0


def test_json_report_never_contains_token():
    leaky = [hop(1, detail=f"the server said {SECRET} is wrong"), hop(2, "FAIL", f"also {SECRET}", cause="c", fix=f"use {SECRET}", docs=())]
    report = report_of(leaky, secrets=(SECRET,))
    for text in (render_table(report), render_json(report)):
        assert SECRET not in text and "***" in text


def test_the_report_does_not_show_its_secrets_in_repr():
    assert SECRET not in repr(report_of(passing(), secrets=(SECRET,)))
