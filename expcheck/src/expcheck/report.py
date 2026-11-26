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
from expcheck.compose import restore_hint
from expcheck.diagnose import HOPS, HopResult
from expcheck.doctor import Finding, Snapshot, data_as_of, fmt_time
from expcheck.faults import FAULTS, SelfTest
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


def _hop_dict(r: HopResult) -> dict:
    return {"hop": r.hop, "name": r.name, "status": r.status, "detail": r.detail, "cause": r.cause, "fix": r.fix, "docs_items": list(r.docs_items)}


def render_json(report: Report) -> str:
    passed, failed, skipped = _counts(report.results)
    data = {
        "version": JSON_VERSION,
        "server": report.server,
        "flagsmith_version": report.server_version,
        "scenario": report.scenario,
        "results": [_hop_dict(r) for r in report.results],
        "summary": {"passed": passed, "failed": failed, "skipped": skipped},
        "exit_code": exit_code(report.results, report.allow_skip),
        "duration_s": round(report.duration_s, 1),
        "rest_calls": report.rest_calls,
        "events_sent": report.events_sent,
    }
    return json.dumps(_scrub(data, report.secrets), indent=2)


# ---- the self-test ---------------------------------------------------------------------------------


def selftest_exit_code(st: SelfTest, allow_skip: bool = False) -> int:
    """1 when a fault was missed or the control failed, 2 when something could not be judged or restored, else 0."""
    if st.aborted:
        return 1 if any(r.status == "FAIL" for r in st.control) else 2
    statuses = [o.status for o in st.outcomes.values()]
    if "MISSED" in statuses:
        return 1  # a miss is the finding: nothing else outranks it
    if "ERROR" in statuses or st.restore_error:
        return 2
    return 2 if "SKIP" in statuses and not (allow_skip or st.allow_skip) else 0


def _selftest_counts(st: SelfTest) -> dict[str, int]:
    statuses = [o.status for o in st.outcomes.values()]
    return {"caught": statuses.count("caught"), "missed": statuses.count("MISSED"), "errors": statuses.count("ERROR"), "skipped": statuses.count("SKIP")}


def render_selftest(st: SelfTest) -> str:
    say = lambda text: redact(text, st.secrets)  # noqa: E731
    s = st.scenario
    lines = [
        f"server {say(st.server)}   flagsmith {say(_version(st.server_version))}",
        f"self-test   N={s['n']}   control {s['control_rate'] * 100:g}% / treatment {s['treatment_rate'] * 100:g}%",
    ]
    passed, failed, skipped = _counts(st.control)
    verdict = "FAIL" if failed else "SKIP" if skipped else "PASS"
    lines.append(f" control  {verdict}  {passed}/{len(st.control)} hops passed")
    for r in st.control:
        if r.status != "PASS":
            lines += _hop_lines(r, say)
    for fid, o in st.outcomes.items():
        f = FAULTS[fid]
        lines.append(f" {fid:<3} {o.status:<6} hop {f.hop} {HOPS[f.hop - 1]:<{NAME_WIDTH}}  {f.cause}")
        for text in (f.title, o.note):
            lines += ["      " + part for part in textwrap.wrap(say(text), WRAP - 6, break_long_words=False, break_on_hyphens=False)]
    if st.aborted:
        lines += _wrap(f"aborted: {say(st.aborted)}")
    if st.restore_error:
        lines += [say(line) for line in restore_hint(st.restore_error, st.compose_file)]
    lines += [say(w) for w in st.warnings]
    c = _selftest_counts(st)
    if st.aborted:
        said = "aborted"
    else:
        said = ", ".join([f"caught {c['caught']}/{len(FAULTS)}"] + [f"{word} {c[key]}" for word, key in (("missed", "missed"), ("errors", "errors"), ("skipped", "skipped")) if c[key]])
    lines.append(f"result: {said}   {st.duration_s:.0f} s   exit {selftest_exit_code(st)}")
    return "\n".join(lines).encode("ascii", "replace").decode("ascii")


def render_selftest_json(st: SelfTest) -> str:
    data = {
        "version": JSON_VERSION,
        "server": st.server,
        "flagsmith_version": st.server_version,
        "scenario": st.scenario,
        "control": [_hop_dict(r) for r in st.control],
        "faults": [
            {
                "id": fid,
                "title": FAULTS[fid].title,
                "status": o.status,
                "hop": FAULTS[fid].hop,
                "cause": FAULTS[fid].cause,
                "note": o.note,
                "results": [_hop_dict(r) for r in o.results],
            }
            for fid, o in st.outcomes.items()
        ],
        "summary": _selftest_counts(st),
        "exit_code": selftest_exit_code(st),
        "aborted": st.aborted,
        "restore_error": st.restore_error,
        "warnings": list(st.warnings),
        "rest_calls": st.rest_calls,
        "events_sent": st.events_sent,
        "duration_s": round(st.duration_s, 1),
    }
    return json.dumps(_scrub(data, st.secrets), indent=2)


# ---- inspect ---------------------------------------------------------------------------------------


def inspect_exit_code(findings: Sequence[Finding]) -> int:
    """1 when any rule found an error; warnings and notes leave it at 0."""
    return 1 if any(f.severity == "error" for f in findings) else 0


def _inspect_counts(findings: Sequence[Finding]) -> dict[str, int]:
    severities = [f.severity for f in findings]
    return {"errors": severities.count("error"), "warnings": severities.count("warn"), "info": severities.count("info")}


def _finding_lines(f: Finding, say) -> list[str]:
    head = f" {f.severity.upper():<5} {f.rule}  "
    body = _wrap(say(f.evidence)) + _wrap(say(f.fix))
    docs = _docs_line(f.docs_items)
    if docs:
        body.append(docs)
    return [head + body[0]] + [" " * len(head) + line for line in body[1:]]


def render_inspect(snap: Snapshot, findings: Sequence[Finding], server: str, server_version: str | None, secrets: Sequence[str] = ()) -> str:
    say = lambda text: redact(text, secrets)  # noqa: E731
    e, c, as_of = snap.experiment, snap.connection, data_as_of(snap)
    warehouse = [f"warehouse {c.status if c else 'none'}"]
    if snap.events is not None:
        warehouse.append(f"events {snap.events.total}")
    warehouse.append(f"exposed {'unknown' if snap.exposed is None else snap.exposed}")
    if as_of:
        warehouse.append(f"data as of {fmt_time(as_of)}")
    lines = [
        f"server {say(server)}   flagsmith {say(_version(server_version))}",
        f"experiment {e.id} {say(e.name)}   {e.status}" + (f" since {fmt_time(e.started_at)}" if e.started_at else ""),
        "   ".join(warehouse),
    ]
    for f in findings:
        lines += _finding_lines(f, say)
    if not findings:
        lines.append(" no findings (rules R1 to R9 checked)")
    n = _inspect_counts(findings)
    lines.append(f"result: errors {n['errors']}, warnings {n['warnings']}, notes {n['info']}   exit {inspect_exit_code(findings)}")
    return "\n".join(lines).encode("ascii", "replace").decode("ascii")


def render_inspect_json(snap: Snapshot, findings: Sequence[Finding], server: str, server_version: str | None, secrets: Sequence[str] = ()) -> str:
    e, c = snap.experiment, snap.connection
    iso = lambda moment: moment.isoformat() if moment else None  # noqa: E731
    data = {
        "version": JSON_VERSION,
        "server": server,
        "flagsmith_version": server_version,
        "experiment": {"id": e.id, "name": e.name, "status": e.status, "started_at": iso(e.started_at), "exposed": snap.exposed, "data_as_of": iso(data_as_of(snap))},
        "warehouse": {"status": c.status if c else None, "events": snap.events.total if snap.events is not None else None},
        "findings": [{"rule": f.rule, "severity": f.severity, "evidence": f.evidence, "fix": f.fix, "docs_items": list(f.docs_items)} for f in findings],
        "summary": _inspect_counts(findings),
        "refresh": dict(snap.refresh),
        "exit_code": inspect_exit_code(findings),
    }  # fmt: skip
    return json.dumps(_scrub(data, secrets), indent=2)
