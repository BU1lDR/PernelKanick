"""Render a finished run: a table for people, JSON for scripts, and the exit code.

Secrets are removed from every string before it is wrapped or dumped. The table is plain ASCII.
"""

from __future__ import annotations

import json
import re
import textwrap
from dataclasses import dataclass, field
from typing import Any, Sequence

from expcheck.api import TESTED_SERVER_VERSION
from expcheck.diagnose import HopResult
from expcheck.safety import redact

JSON_VERSION = 1
NAME_WIDTH = 12
INDENT = " " * (len(" PASS ") + NAME_WIDTH + 2)  # continuation lines sit under the detail column
WRAP = 80


@dataclass(frozen=True)
class Report:
    server: str
    server_version: str | None
    scenario: dict
    results: list[HopResult]
    duration_s: float
    rest_calls: int
    events_sent: int
    secrets: tuple[str, ...] = field(default=(), repr=False)
    allow_skip: bool = False


def exit_code(results: Sequence[HopResult], allow_skip: bool = False) -> int:
    """1 when any hop failed, 2 when a hop could not be judged (unless allowed), else 0."""
    statuses = {r.status for r in results}
    if "FAIL" in statuses:
        return 1
    return 2 if "SKIP" in statuses and not allow_skip else 0


def _counts(results: Sequence[HopResult]) -> tuple[int, int, int]:
    statuses = [r.status for r in results]
    return statuses.count("PASS"), statuses.count("FAIL"), statuses.count("SKIP")


def _docs_line(items: Sequence[int]) -> str | None:
    if not items:
        return None
    numbers = [str(i) for i in items]
    which = numbers[0] if len(numbers) == 1 else ", ".join(numbers[:-1]) + " and " + numbers[-1]
    return f"(docs: run-an-experiment, troubleshooting item{'s' if len(numbers) > 1 else ''} {which})"


def _version(version: str | None) -> str:
    if version is None:
        return "unknown"
    return version if version == TESTED_SERVER_VERSION else f"{version} (expcheck was tested against {TESTED_SERVER_VERSION})"


def _wrap(text: str) -> list[str]:
    return textwrap.wrap(text, WRAP, break_long_words=False, break_on_hyphens=False)


def _hop_lines(r: HopResult, say) -> list[str]:
    head = f" {r.status} {r.name:<{NAME_WIDTH}}  "
    if r.status == "PASS":
        return [head + re.sub(r"\s", " ", say(r.detail))]  # a passing line stays one line, however long
    body = _wrap(say(r.detail)) or [""]
    if r.fix:
        body += _wrap(say(r.fix))
    docs = _docs_line(r.docs_items)
    if docs:
        body.append(docs)
    return [head + body[0]] + [INDENT + line for line in body[1:]]


def render_table(report: Report) -> str:
    say = lambda text: redact(text, report.secrets)  # noqa: E731
    scenario = report.scenario
    lines = [
        f"server {say(report.server)}   flagsmith {say(_version(report.server_version))}",
        f"scenario {scenario['name']}   N={scenario['n']}   control {scenario['control_rate'] * 100:g}% / treatment {scenario['treatment_rate'] * 100:g}%"
        + (f"   inject {','.join(scenario['inject'])}" if scenario["inject"] else ""),
    ]
    for r in report.results:
        lines += _hop_lines(r, say)
    passed, failed, skipped = _counts(report.results)
    if failed or skipped:
        said = [f"{passed}/{len(report.results)} passed"] + [f"{n} {word}" for n, word in ((failed, "failed"), (skipped, "skipped")) if n]
    else:
        said = [f"{passed}/{len(report.results)}"]
    verdict = "FAIL" if failed else "SKIP" if skipped else "PASS"
    code = exit_code(report.results, report.allow_skip)
    lines.append(f"result: {verdict} ({', '.join(said)})   {report.duration_s:.0f} s   exit {code}")
    return "\n".join(lines).encode("ascii", "replace").decode("ascii")


def _scrub(value: Any, secrets: Sequence[str]) -> Any:
    if isinstance(value, str):
        return redact(value, secrets)
    if isinstance(value, dict):
        return {k: _scrub(v, secrets) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub(v, secrets) for v in value]
    return value


def render_json(report: Report) -> str:
    passed, failed, skipped = _counts(report.results)
    data = {
        "version": JSON_VERSION,
        "server": report.server,
        "flagsmith_version": report.server_version,
        "scenario": report.scenario,
        "results": [
            {"hop": r.hop, "name": r.name, "status": r.status, "detail": r.detail, "cause": r.cause, "fix": r.fix, "docs_items": list(r.docs_items)}
            for r in report.results
        ],
        "summary": {"passed": passed, "failed": failed, "skipped": skipped},
        "exit_code": exit_code(report.results, report.allow_skip),
        "duration_s": round(report.duration_s, 1),
        "rest_calls": report.rest_calls,
        "events_sent": report.events_sent,
    }
    return json.dumps(_scrub(data, report.secrets), indent=2)
