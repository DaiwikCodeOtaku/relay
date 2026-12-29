"""The code of Relay's own past releases, taken from this repository's
tags, so that a test runs what a rollback would really run."""

import os
import subprocess
import sys
import tarfile
from pathlib import Path

from tests.install_fixtures import REPO

RELEASES = ("v0.1.0", "v0.2.0", "v0.3.0", "v0.4.0")
# Versions whose `override` moves an aborted task on.
REOPEN_A_CLOSED_TASK = ("v0.1.0", "v0.2.0")


def unpack(tag: str, folder: Path) -> Path:
    """The release's files in `folder`, with the interpreter an installed
    version has. Without the tag this fails, and says what is needed."""
    folder.mkdir(parents=True)
    archive = folder.with_suffix(".tar")
    made = subprocess.run(["git", "archive", "--output", str(archive), tag], cwd=REPO,
                          capture_output=True, text=True)
    assert made.returncode == 0, f"this needs the repository's tags (git fetch --tags): {made.stderr}"
    with tarfile.open(archive) as files:
        files.extractall(folder, filter="data")
    archive.unlink()
    python = folder / "orchestrator" / ".venv" / "bin" / "python3"
    if not python.exists():
        python.parent.mkdir(parents=True)
        python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        python.chmod(0o755)
    return folder


def run(folder: Path, home: Path, *arguments: str) -> subprocess.CompletedProcess:
    """A command of that release over this Relay home, with no real agent to start."""
    tools = home.parent / "no-agents"
    tools.mkdir(exist_ok=True)
    env = {name: value for name, value in os.environ.items() if not name.startswith(("RELAY_", "CLAUDE", "CODEX"))}
    env.update(RELAY_HOME=str(home), HOME=str(home.parent), PATH=f"{tools}:/usr/bin:/bin",
               PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run([sys.executable, str(folder / "orchestrator" / "relay.py"), *arguments],
                          cwd=home, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120)
