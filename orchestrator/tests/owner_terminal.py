"""Run a command the way the owner does: in a terminal of its own, with no
agent above it, whatever the test suite itself runs under.

The command is detached (a second fork, so its parent is the system's
first process), leads a session of its own and gets a new pseudo-terminal
as its controlling terminal. What an owner's shell has, and no more.
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

AGENT_VARIABLES = ("RELAY_", "CLAUDE", "CODEX", "GEMINI", "CURSOR")

_DETACHED = '''
import json, os, pty, subprocess, sys
asked = json.load(open(sys.argv[1]))
if os.fork():
    os._exit(0)
os.setsid()
if os.fork():
    os._exit(0)
pid, terminal = pty.fork() if asked["terminal"] else (os.fork(), None)
if pid == 0:
    os.chdir(asked["cwd"])
    if not asked["terminal"]:
        null = os.open(os.devnull, os.O_RDWR)
        for number in (0, 1, 2):
            os.dup2(null, number)
    done = subprocess.run(asked["command"], env=asked["env"], stdin=subprocess.DEVNULL,
                          stdout=open(asked["out"], "wb"), stderr=subprocess.STDOUT)
    with open(asked["out"] + ".code", "w") as said:
        said.write(str(done.returncode))
    os._exit(0)
if terminal is not None:
    try:
        while os.read(terminal, 1024):
            pass
    except OSError:
        pass
os.waitpid(pid, 0)
with open(asked["pipe"], "w") as pipe:
    pipe.write("done")
'''


_STARTED_BY_NOBODY = '''
import os, sys
out, command = sys.argv[1], sys.argv[2:]
pid = os.fork()
if pid:
    print(pid)
    os._exit(0)
os.setsid()
for number, name in ((0, os.devnull), (1, out), (2, out + ".errors")):
    os.dup2(os.open(name, os.O_RDWR | os.O_CREAT, 0o600), number)
os.execv(command[0], command)
'''


def start_as_the_owner(command: list, *, cwd: Path, env: dict, out: Path) -> int:
    """Start `command` with nothing above it but the system, as a program
    the owner started and left open. Its output goes to `out`. Returns its
    process id; the caller ends it."""
    started = subprocess.run([sys.executable, "-c", _STARTED_BY_NOBODY, str(out), *map(str, command)],
                             cwd=cwd, env=env, capture_output=True, text=True, check=True)
    return int(started.stdout)


def owners_environment(environment: dict | None = None) -> dict:
    """The environment with nothing an agent's tool sets."""
    return {name: value for name, value in (environment or os.environ).items()
            if not name.startswith(AGENT_VARIABLES)}


def as_the_owner(command: list, *, cwd: Path, env: dict, terminal: bool = True) -> subprocess.CompletedProcess:
    """`command` in a terminal of the owner's (or, with `terminal=False`,
    detached with none, as a scheduled job is), with exactly `env`. Its
    output and exit code, when it has ended."""
    with tempfile.TemporaryDirectory(prefix="owner-") as folder:
        asked, out, pipe = Path(folder) / "asked.json", Path(folder) / "out", Path(folder) / "pipe"
        os.mkfifo(pipe)
        asked.write_text(json.dumps({"command": [str(part) for part in command], "cwd": str(cwd), "env": env,
                                     "out": str(out), "pipe": str(pipe), "terminal": terminal}))
        subprocess.run([sys.executable, "-c", _DETACHED, str(asked)], check=True)
        with open(pipe) as ended:
            ended.read()
        return subprocess.CompletedProcess(command, int(Path(f"{out}.code").read_text()),
                                           out.read_text(errors="replace"), "")
