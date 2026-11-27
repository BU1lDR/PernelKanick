"""`expcheck bootstrap`: give a fresh local Flagsmith a user and keep that user's token in `.expcheck.env`.

The stock stack lets anyone register, and the registration answer carries the token, so this is one REST call:
no login, no docker, no dashboard. `run` and `inspect` read the file when EXPCHECK_TOKEN is not set.
The file also holds the user's email and password, so the organisation that `run --keep` leaves behind
can be opened in the dashboard. Neither the token nor the password is ever printed.
"""

from __future__ import annotations

import os
from typing import Callable, Sequence, TextIO

from expcheck.api import AdapterMismatch, Registration
from expcheck.safety import SafetyError, check_write_target

TOKEN_FILE = ".expcheck.env"
KEY = "EXPCHECK_TOKEN"
HINT = "If this instance does not allow self-registration, sign up in its dashboard, copy the token from Account Settings > API Keys and export it as EXPCHECK_TOKEN."


def read_token(path: str = TOKEN_FILE) -> str | None:
    """The token in a KEY=VALUE file, or None when the file is missing or holds none."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:  # a PowerShell `>` file is UTF-16: unreadable is "no token", not a crash
            lines = f.read().splitlines()
    except OSError:
        return None
    for line in lines:
        name, _, value = line.partition("=")
        if name.strip() == KEY and value.strip():
            return value.strip()
    return None


def write_token(token: str, path: str = TOKEN_FILE, email: str = "", password: str = "") -> None:
    """Replace the file with the token (and the dashboard login, when both are given), readable by the owner only. LF line ends, so a shell can `source` it."""
    lines = [f"{KEY}={token}"] + ([f"EXPCHECK_EMAIL={email}", f"EXPCHECK_PASSWORD={password}"] if email and password else [])
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")


def bootstrap(
    server: str,
    allow_remote: Sequence[str],
    api_factory: Callable[..., object],
    register: Callable[..., Registration],
    out: TextIO,
    err: TextIO,
    path: str = TOKEN_FILE,
) -> int:
    """0 when the file holds a working token (new or kept), 2 when it could not be made. Nothing is sent to a host the write guard refuses."""
    try:
        check_write_target(server, allow_remote)
        saved = read_token(path)
        if saved and api_factory(server, saved, read_only=True).probe()[0] == 200:
            print(f"already bootstrapped: {path} holds a token that {server} accepts. Nothing changed.", file=out)
            return 0
        user = register(server, allow_remote)
    except SafetyError as exc:
        print(f"refused: {exc}", file=err)
        return 2
    except AdapterMismatch as exc:
        print(f"could not bootstrap: {exc}", file=err)
        print("Check --server and that the instance is up (docker compose up -d --wait)." if exc.status is None else HINT, file=err)
        return 2
    try:
        write_token(user.token, path, user.email, user.password)
    except OSError as exc:
        print(f"could not write {path}: {exc}", file=err)
        return 2
    print(
        f"bootstrapped: a new user on {server} owns the token now in {path}; the token is never printed. run and inspect read it when EXPCHECK_TOKEN is not set (local servers only).\n"
        f"To look at an organisation that `run --keep` leaves behind, sign in to the dashboard at {server} with the email and password in the same file.",
        file=out,
    )
    return 0
