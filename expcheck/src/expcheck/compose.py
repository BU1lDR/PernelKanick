"""Stop and start the one compose service fault F8 needs: the task processor.

Argument lists only, never a shell, and no service but the task processor, so a typo cannot stop the database.
"""

from __future__ import annotations

import shutil
import subprocess
import time
from typing import Callable

TASK_PROCESSOR = "flagsmith-task-processor"
POLL_S = 1.0


class ControlError(Exception):
    """docker compose could not do what was asked."""


class NotRunning(ControlError):
    """The service was not running, so there was nothing to stop."""


def restore_hint(error: str, compose_file: str | None) -> list[str]:
    """What to tell the user when the task processor did not come back: the one command that fixes it."""
    where = f' -f "{compose_file}"' if compose_file else ""
    return [f"warning: the task processor did not come back ({error}).", f"Start it by hand: docker compose{where} start {TASK_PROCESSOR}"]


class ComposeControl:
    def __init__(
        self,
        compose_file: str,
        *,
        run: Callable = subprocess.run,
        sleep: Callable[[float], None] = time.sleep,
        which: Callable[[str], str | None] = shutil.which,
        start_wait_s: float = 60.0,
        timeout: float = 60.0,
    ) -> None:
        self.compose_file, self._run, self._sleep, self._which = compose_file, run, sleep, which
        self.start_wait_s, self.timeout = start_wait_s, timeout

    def _compose(self, *args: str) -> str:
        docker = self._which("docker")
        if not docker:
            raise ControlError("docker is not on the PATH, so expcheck cannot control the compose stack")
        argv = [docker, "compose", "-f", self.compose_file, *args]  # a path with a space stays one element
        try:
            done = self._run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=self.timeout)
        except subprocess.TimeoutExpired:
            raise ControlError(f"docker compose {args[0]} timed out after {self.timeout:g} s") from None
        except OSError as exc:
            raise ControlError(f"could not run docker ({type(exc).__name__})") from None
        if done.returncode != 0:
            said = (done.stderr or done.stdout or "").strip()[:300]
            raise ControlError(f"docker compose {args[0]} failed: {said or f'exit {done.returncode}'}")
        return done.stdout or ""

    @staticmethod
    def _only_the_task_processor(service: str) -> None:
        if service != TASK_PROCESSOR:
            raise ValueError(f"expcheck controls {TASK_PROCESSOR} and nothing else, not {service!r}")

    def _running(self, service: str) -> bool:
        return bool(self._compose("ps", "--status", "running", "-q", service).strip())

    def stop(self, service: str) -> None:
        self._only_the_task_processor(service)
        if not self._running(service):
            raise NotRunning(f"{service} is not running, so there is nothing to stop. Start the stack first.")
        self._compose("stop", service)

    def start(self, service: str) -> None:
        self._only_the_task_processor(service)
        self._compose("start", service)
        waited = 0.0
        while not self._running(service):
            if waited >= self.start_wait_s:
                raise ControlError(f"{service} did not come back within {self.start_wait_s:g} s")
            self._sleep(POLL_S)
            waited += POLL_S
