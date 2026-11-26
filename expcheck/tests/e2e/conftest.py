"""The live suite needs a Flagsmith that answers and a token for it; without them every test is skipped."""

import os

import pytest
import requests

from expcheck.bootstrap import read_token
from expcheck.safety import is_local_host
from tests.e2e.helpers import SERVER


@pytest.fixture(scope="session", autouse=True)
def live_flagsmith():
    if not os.environ.get("EXPCHECK_TOKEN") and is_local_host(SERVER) and (saved := read_token()):  # what `expcheck bootstrap` saved
        os.environ["EXPCHECK_TOKEN"] = saved
    if not os.environ.get("EXPCHECK_TOKEN"):
        pytest.skip("EXPCHECK_TOKEN is not set (and `expcheck bootstrap` has saved none): the live tests need the token of a local Flagsmith")
    try:
        up = requests.get(SERVER + "/health", timeout=5).status_code == 200
    except requests.RequestException:
        up = False
    if not up:
        pytest.skip(f"no Flagsmith answers at {SERVER} (set EXPCHECK_SERVER, or start the compose stack)")
