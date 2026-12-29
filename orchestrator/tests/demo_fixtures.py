"""A Relay home of its own with real repositories, a real ledger and the
demo's scripted roles, driven only through the `relay` command. Tests of
the dashboard and the everyday commands use it, so what they check is what
a person gets."""

import json
import os
import secrets
import signal
import sys
import time
import urllib.error
import urllib.request

import demo
from demo_scenarios import ALL_TASKS
from tests.owner_terminal import as_the_owner, owners_environment, start_as_the_owner

TASKS = {task["id"]: task for task in ALL_TASKS}


class OwnersWorkspace(demo.Workspace):
    """The demo's workspace with the owner at the keyboard: a decision is
    made in a terminal of his own, whatever runs these tests."""

    def relay(self, *arguments: str, may_fail: bool = False, cwd=None) -> str:
        if arguments[0] not in ("abort", "override", "decide"):
            return super().relay(*arguments, may_fail=may_fail, cwd=cwd)
        done = as_the_owner([sys.executable, demo.ORCHESTRATOR / "relay.py", *arguments], cwd=cwd or self.root,
                            env=owners_environment(self.env) | {name: value for name, value in self.env.items()
                                                                if name.startswith("RELAY_")})
        assert may_fail or not done.returncode, done.stdout
        return done.stdout


def workspace(root, *projects: str) -> demo.Workspace:
    made = OwnersWorkspace(root.resolve())
    # As a person at a terminal: the demo names itself as an agent session, and these tests play the owner.
    made.env.pop("RELAY_SESSION")
    made.env["RELAY_ACTOR"] = "Test Owner"
    made.prepare()
    for name in projects:
        made.add_project(name)
    return made


def replace_role(made: demo.Workspace, shell: str) -> None:
    """Put another stand-in in place of Claude Code."""
    (made.root / "bin" / "claude").write_text(f"#!/bin/sh\n{shell}\n")


class Dashboard:
    """`relay dashboard` in a process of its own, started by the owner, and
    a client for it."""

    def __init__(self, made: demo.Workspace, *flags: str):
        out = made.root / f"dashboard-{secrets.token_hex(4)}.out"
        self.process_id = start_as_the_owner(
            [sys.executable, demo.ORCHESTRATOR / "relay.py", "dashboard", "--no-open", "--port", "0", *flags],
            env={**made.env, "PYTHONUNBUFFERED": "1"}, cwd=made.root, out=out)
        said = self._first_line(out)
        self.address = said.split(": ", 1)[1].strip()
        self.origin, _, self.key = self.address.partition("/#key=")

    def _first_line(self, out) -> str:
        until = time.monotonic() + 30
        while "\n" not in (said := out.read_text() if out.exists() else ""):
            assert self._is_running() and time.monotonic() < until, f"the dashboard did not start: {said}"
            time.sleep(0.05)
        return said.splitlines()[0]

    def _is_running(self) -> bool:
        try:
            os.kill(self.process_id, 0)
        except ProcessLookupError:
            return False
        return True

    def __enter__(self):
        return self

    def __exit__(self, *problem):
        os.kill(self.process_id, signal.SIGTERM)
        until = time.monotonic() + 20
        while self._is_running():
            if time.monotonic() > until:
                os.kill(self.process_id, signal.SIGKILL)
                raise AssertionError("the dashboard did not end when asked to")
            time.sleep(0.05)

    def request(self, path: str, body=None, headers: dict | None = None, method: str | None = None):
        """(status, headers, text)"""
        sent = {"X-Relay-Key": self.key, **({"Content-Type": "application/json"} if body is not None else {}),
                **(headers or {})}
        data = None if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
        request = urllib.request.Request(self.origin + path, data=data, method=method,
                                         headers={name: value for name, value in sent.items() if value is not None})
        try:
            with urllib.request.urlopen(request, timeout=60) as answer:
                return answer.status, answer.headers, answer.read().decode()
        except urllib.error.HTTPError as refused:
            return refused.code, refused.headers, refused.read().decode()

    def get(self, path: str) -> dict:
        status, _, text = self.request(path)
        assert status == 200, text
        return json.loads(text)

    def post(self, path: str, body: dict) -> dict:
        status, _, text = self.request(path, body)
        assert status == 200, text
        return json.loads(text)

    def task(self, task_id: str) -> dict:
        return self.get(f"/api/tasks/{task_id}")

    def state(self, task_id: str) -> str:
        return next(task["state"] for task in self.get("/api/overview")["tasks"] if task["id"] == task_id)

    def wait_for(self, task_id: str, *states: str, seconds: float = 40) -> str:
        until = time.monotonic() + seconds
        while (state := self.state(task_id)) not in states:
            assert time.monotonic() < until, f"{task_id} is still {state}"
            time.sleep(0.2)
        return state
