"""What Relay can see of who runs a command: an agent, or a person at a
terminal.

Three things are looked at, the same on Linux and macOS: the variables
agent tools set in the shells they open, the programs above this one, and
whether there is a terminal. None of it proves a person. It says what was
seen, and Relay records only that. Someone who sets out to look like the
owner (a detached program with a terminal of its own, keys typed into the
owner's terminal, the dashboard's own key) is not seen; docs/security.md
says so.

When Relay cannot look, an owner-only action is refused, not allowed.

This module is standard library only.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

import audit_ledger

DASHBOARD = "dashboard"

# The programs of agent tools, by the file name each runs as.
AGENT_PROGRAMS = {
    "claude": "Claude Code", "codex": "Codex", "gemini": "Gemini CLI", "agy": "Antigravity",
    "grok": "Grok", "cursor-agent": "Cursor", "opencode": "opencode", "aider": "Aider",
    "goose": "Goose", "copilot": "GitHub Copilot CLI", "amp": "Amp", "crush": "Crush",
}
# The folder a tool is installed in, for one that runs under another name.
AGENT_FOLDERS = {
    "/@anthropic-ai/claude-code/": "Claude Code", "/claude/versions/": "Claude Code",
    "/@openai/codex/": "Codex", "/@google/gemini-cli/": "Gemini CLI", "/cursor-agent/": "Cursor",
}
# A tool installed as a script shows the program that runs it first.
SCRIPT_RUNNERS = ("node", "bun", "deno", "python", "ruby")
RELAY_ROLE = "a role Relay started"
# Relay's own commands that a person starts and that start others.
LAUNCHERS = ("hub", "demo")
MOST_PARENTS = 100
LOOK_SECONDS = 5


@dataclass(frozen=True)
class Seen:
    """What was seen when a command ran. `agent` names the agent tool, and
    `how` says where it was seen."""
    agent: str | None = None
    how: str | None = None
    terminal: bool = False
    via: str | None = None
    cannot_tell: str | None = None

    def as_record(self) -> dict:
        """For the ledger: what was seen, never who it was."""
        return {"agent": self.agent, "seen_by": self.how, "terminal": self.terminal, "via": self.via,
                "cannot_tell": self.cannot_tell}


def nothing_like_an_agent(record) -> bool:
    """True for a record (as_record) of a session an owner-only action is
    allowed from: no agent seen, and a terminal or the owner's dashboard."""
    return (isinstance(record, dict) and record.get("agent") is None and not record.get("cannot_tell")
            and (record.get("terminal") is True or record.get("via") == DASHBOARD))


def in_words(record) -> str:
    """The session a record holds, for a person to read."""
    if not isinstance(record, dict):
        return "session not recorded"
    if record.get("agent"):
        return f"run by {record['agent']}"
    if record.get("cannot_tell"):
        return "Relay could not tell what ran it"
    where = "from the dashboard" if record.get("via") == DASHBOARD else (
        "from a terminal" if record.get("terminal") else "with no terminal")
    return f"{where}, no agent seen"


def look() -> Seen:
    """What can be seen of this process's session now."""
    named = audit_ledger.agent_session()
    via = DASHBOARD if os.environ.get("RELAY_VIA") == DASHBOARD else None
    terminal = has_terminal()
    if named:
        return Seen(agent=named, how="environment", terminal=terminal, via=via)
    try:
        above = programs_above(os.getppid())
    except CannotLook as problem:
        return Seen(terminal=terminal, cannot_tell=str(problem))
    from_dashboard = False
    for arguments in above:
        if is_the_dashboard(arguments):
            from_dashboard = True
            continue
        agent = agent_in(arguments)
        if agent:
            return Seen(agent=agent, how="parent program", terminal=terminal, via=via)
    return Seen(terminal=terminal, via=DASHBOARD if via and from_dashboard else None)


def refusal(seen: Seen, action: str) -> str | None:
    """Why `action`, which only the owner may do, is refused in this
    session, or None when it is allowed."""
    if seen.agent:
        return (f"Only the owner can {action}, and this looks like an agent's session ({seen.agent}). "
                f"Run it yourself in a terminal, or use your dashboard.")
    if seen.cannot_tell:
        return (f"Only the owner can {action}, and Relay could not tell what is running this "
                f"({seen.cannot_tell}), so it refuses.")
    if not nothing_like_an_agent(seen.as_record()):
        return (f"Only the owner can {action}, and there is no terminal here. Run it in a terminal "
                f"(over SSH: a login, or 'ssh -t'), or use your dashboard.")
    return None


def has_terminal() -> bool:
    """True when this process has a controlling terminal, wherever its
    input and output go."""
    try:
        descriptor = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    except OSError:
        return False
    os.close(descriptor)
    return True


# ---------------------------------------------------------------------------
# The programs above this one
# ---------------------------------------------------------------------------

class CannotLook(Exception):
    """The system did not say which programs are above this one."""


def programs_above(pid: int) -> list[list[str]]:
    """The arguments of `pid` and of every program above it, nearest first.
    It ends at the first process of the system, or at one that belongs to
    another user and is hidden from this one."""
    read = _from_proc if Path("/proc/self/stat").exists() else _from_ps()
    found = []
    seen = set()
    while pid > 0 and pid not in seen and len(found) < MOST_PARENTS:
        seen.add(pid)
        entry = read(pid)
        if entry is None:
            if pid == 1 or _is_another_users(pid):
                break
            raise CannotLook(f"process {pid} above this one could not be read")
        parent, arguments = entry
        found.append(arguments)
        pid = parent
    return found


def _is_another_users(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return False


def _from_proc(pid: int) -> tuple[int, list[str]] | None:
    """(its parent, its arguments) from /proc."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(errors="replace")
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        # The program's name is in brackets and may hold spaces and brackets.
        parent = int(stat[stat.rindex(")") + 1:].split()[1])
    except (OSError, ValueError, IndexError):
        return None
    arguments = [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
    return parent, arguments or [stat[stat.index("(") + 1:stat.rindex(")")]]


def _from_ps():
    """A reader over one listing of every process, from `ps`."""
    try:
        listed = subprocess.run(["ps", "-A", "-ww", "-o", "pid=,ppid=,args="], capture_output=True, text=True,
                                errors="replace", timeout=LOOK_SECONDS, env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.TimeoutExpired) as problem:
        raise CannotLook(f"ps did not answer: {type(problem).__name__}") from problem
    table = {}
    for line in listed.stdout.splitlines():
        parts = line.split(None, 2)
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            table[int(parts[0])] = (int(parts[1]), parts[2].split() if len(parts) > 2 else [])
    if listed.returncode or not table:
        raise CannotLook("ps listed no processes")
    return table.get


def _file_name(argument: str) -> str:
    # A login shell's name starts with a dash.
    return argument.rsplit("/", 1)[-1].lstrip("-")


def _runs_relay(arguments: list[str]) -> int | None:
    """Where in the arguments relay.py is, when this is Python running it."""
    if not arguments or not _file_name(arguments[0]).lower().startswith("python"):
        return None
    return next((index for index, argument in enumerate(arguments[1:6], 1)
                 if _file_name(argument) == "relay.py"), None)


def is_the_dashboard(arguments: list[str]) -> bool:
    place = _runs_relay(arguments)
    return place is not None and arguments[place + 1:place + 2] == [DASHBOARD]


def agent_in(arguments: list[str]) -> str | None:
    """The agent tool a program is, or None. Only the program is read, and
    the script it runs, so an editor open on a file that names a tool is
    not one."""
    if not arguments:
        return None
    place = _runs_relay(arguments)
    if place is not None:
        return None if arguments[place + 1:place + 2] and arguments[place + 1] in LAUNCHERS else RELAY_ROLE
    runs_a_script = _file_name(arguments[0]).lower().startswith(SCRIPT_RUNNERS)
    for argument in arguments[:4] if runs_a_script else arguments[:1]:
        tool = AGENT_PROGRAMS.get(_file_name(argument).lower().removesuffix(".js"))
        folder = next((name for part, name in AGENT_FOLDERS.items() if part in argument), None)
        if tool or folder:
            return tool or folder
    return None
