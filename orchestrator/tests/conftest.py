"""Shared test set-up.

No test may keep the real machine awake or read when it last slept: both
would make the suite depend on the laptop it runs on. Tests of awake.py
itself replace these again with what they need.

No test may read or write the real install either. RELAY_HOME is set to a
new temporary folder here, before any test module imports settings (which
reads it once), so `relay.main()` run in-process, and every child process
that inherits the environment, works on that folder.

The ledger upgrade policy settings.configure_ledger() hands db.py is put
back to db's default after each test, so a hold one test set up never
holds another test's upgrade.
"""

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

_TEST_RELAY_HOME = tempfile.mkdtemp(prefix="relay-test-home-")
os.environ["RELAY_HOME"] = _TEST_RELAY_HOME
os.environ["RELAY_KEEP_AWAKE"] = "0"  # the relay commands tests start in processes of their own
atexit.register(shutil.rmtree, _TEST_RELAY_HOME, ignore_errors=True)

# The suite may itself run inside an agent's session. What a command records of that must not depend on it.
for _variable in ("RELAY_SESSION", "CLAUDECODE", "CODEX_THREAD_ID", "CODEX_SANDBOX",
                  "GEMINI_CLI", "CURSOR_AGENT", "RELAY_ROLE", "RELAY_VIA"):
    os.environ.pop(_variable, None)

# No test may start a real role: it would run a paid model, with every permission. These stand first on
# the PATH and only note that they were run, which fails the test (no_real_role).
_NO_ROLES = Path(_TEST_RELAY_HOME) / "no-roles"
_ROLE_STARTED = _NO_ROLES / "started"
_NO_ROLES.mkdir()
for _program in ("claude", "codex", "agy", "grok"):
    (_NO_ROLES / _program).write_text(f"#!/bin/sh\necho \"$0 $1 $2\" >> '{_ROLE_STARTED}'\nexit 97\n")
    (_NO_ROLES / _program).chmod(0o755)
os.environ["PATH"] = f"{_NO_ROLES}{os.pathsep}{os.environ['PATH']}"

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import audit_ledger
import awake
import db
import session_seen


@pytest.fixture(autouse=True)
def no_real_keep_awake(monkeypatch):
    held = []
    monkeypatch.setattr(awake, "hold", lambda task_dir, seconds: held.append((task_dir, seconds)) or False)
    monkeypatch.setattr(awake, "sleeps_between", lambda started, finished: [])
    return held


@pytest.fixture(autouse=True)
def no_real_role():
    """A test that would have started a real role fails."""
    yield
    if _ROLE_STARTED.exists():
        started = _ROLE_STARTED.read_text()
        _ROLE_STARTED.unlink()
        pytest.fail(f"this test started a role for real: {started}")


@pytest.fixture(autouse=True)
def the_owner_runs_it(monkeypatch):
    """Commands called in this process are the owner's, whoever runs the
    suite: what is above the test runner is not what a test is about.
    test_session_seen.py puts the real look back."""
    def look():
        named = audit_ledger.agent_session()  # a test that names one means it
        return session_seen.Seen(agent=named, how="environment" if named else None, terminal=not named)
    monkeypatch.setattr(session_seen, "look", look)


@pytest.fixture(autouse=True)
def no_upgrade_policy_left_behind():
    yield
    db.set_upgrade_policy()
