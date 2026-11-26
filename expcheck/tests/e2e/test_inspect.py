"""The live inspect suite: `run --keep` leaves a real experiment behind, `inspect` reads it with GET calls only and names the fault.

Needs the stock compose stack (EXPCHECK_SERVER, default http://localhost:8000) and EXPCHECK_TOKEN. Every case deletes its organisation.
Run: python -m pytest -m e2e -q tests/e2e/test_inspect.py
"""

from __future__ import annotations

import pytest

from tests.e2e.helpers import delete_organisation, expcheck_organisations, inspect_cli, kept_environment, run_cli

pytestmark = pytest.mark.e2e
ARGS = ("--n", "200", "--timeout", "60", "--keep")  # 100 identities per arm clears the platform's floors with room to spare


@pytest.mark.parametrize(
    ("fault", "rules"),
    [(None, set()), ("F1", {"R3"}), ("F5", {"R4"}), ("F7", {"R9"})],
    ids=["clean", "F1-event-name", "F5-identity", "F7-option-key"],
)
def test_inspect_names_the_fault_on_the_kept_experiment(fault, rules):
    before = expcheck_organisations()
    run_cli(*(("--inject", fault) if fault else ()), *ARGS)
    (name,) = expcheck_organisations() - before
    org_id, env_key = kept_environment(name)
    try:
        code, report, err = inspect_cli(env_key)
    finally:
        delete_organisation(org_id)
    assert {f["rule"] for f in report["findings"] if f["severity"] == "error"} == rules, report["findings"]
    assert code == (1 if rules else 0), err
    assert not [f for f in report["findings"] if f["severity"] == "warn"], report["findings"]  # a planted fault is never a warning
    assert report["refresh"] == {}  # without --refresh inspect asks the platform for nothing
