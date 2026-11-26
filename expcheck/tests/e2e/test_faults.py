"""The live suite: a clean run passes every hop, and each planted fault is named at the right hop.

Needs the stock compose stack (EXPCHECK_SERVER, default http://localhost:8000) and EXPCHECK_TOKEN.
F8 stops the task processor, so it also needs EXPCHECK_COMPOSE_FILE: the compose file that runs the instance.
Run: python -m pytest -m e2e -q
"""

from __future__ import annotations

import pytest

from expcheck.diagnose import DEPENDS_ON, HOPS
from expcheck.faults import FAULTS
from tests.e2e.helpers import COMPOSE_FILE, expcheck_organisations, run_cli

pytestmark = pytest.mark.e2e
ARGS = ("--n", "200", "--timeout", "60")  # 100 identities per arm clears the platform's floors with room to spare


def _upstream(hop: int) -> set[int]:
    """Every hop that `hop` depends on, directly or not."""
    seen: set[int] = set()
    todo = list(DEPENDS_ON.get(hop, ()))
    while todo:
        h = todo.pop()
        if h not in seen:
            seen.add(h)
            todo += DEPENDS_ON.get(h, ())
    return seen


def test_clean_run_passes_all_hops():
    code, report, err = run_cli(*ARGS)
    assert [r["status"] for r in report["results"]] == ["PASS"] * len(HOPS), report["results"]
    assert code == 0, err


@pytest.mark.parametrize("fid", list(FAULTS))
def test_fault_is_caught(fid):
    fault = FAULTS[fid]
    if fault.needs_compose and not COMPOSE_FILE:
        pytest.skip(f"{fid} stops the task processor: set EXPCHECK_COMPOSE_FILE to the compose file that runs the instance")
    code, report, err = run_cli("--inject", fid, *ARGS)
    hops = {r["hop"]: r for r in report["results"]}
    assert (hops[fault.hop]["status"], hops[fault.hop]["cause"]) == ("FAIL", fault.cause), hops[fault.hop]
    assert code == 1, err
    for hop in sorted(_upstream(fault.hop)):
        assert hops[hop]["status"] == "PASS", hops[hop]  # everything the failing hop stands on held
    for hop in DEPENDS_ON:
        if fault.hop in _upstream(hop):
            assert hops[hop]["status"] == "SKIP", hops[hop]  # nothing downstream is judged on a broken base
    assert "did not come back" not in err, err  # F8 started the task processor again


def test_cleanup_leaves_no_expcheck_organisation():
    before = expcheck_organisations()
    run_cli("--n", "20", "--timeout", "30")
    assert expcheck_organisations() <= before
