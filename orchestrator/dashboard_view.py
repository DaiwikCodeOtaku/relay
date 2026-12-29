"""What the dashboard shows, as plain documents.

Every fact here comes from the read API (read_api), the ledger's events, a
report in the task's folder, or git in the task's checkout. Nothing is kept
between two looks except parsed briefs, so the page can never say something
`relay status --json` does not.

Three kinds of statement are kept apart all the way to the page:

- `role`: what an agent wrote. A claim.
- `relay`: what Relay itself ran or saw: a test run, a process, a commit.
- `decision`: what someone chose, with where the command was run from. It
  never says a person was verified, because Relay cannot verify one.

All text is untrusted and leaves here as strings. The page sets it as text,
never as markup.
"""

import json
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import agents
import audit_ledger
import base_trust
import board_view
import db
import doctor
import evidence
import gate_card
import install_layout
import live_stream
import markdown_blocks
import providers
import read_api
import registry
import release_record
import report_reader
import risk_hint
import run_state
import running
import session_seen
import settings
import worktrees_view
from printable import printable
from routing import GATE_APPROVAL_OUTDATED, GATE_RETRY_LIMIT
from read_api import GATE_CLOSED, GATE_READY, GATE_WAITING_ON_OWNER
from version import VERSION

# A task's state, as the page names it. One per task.
NEEDS_YOU = "needs_you"      # waits for a decision
RUNNING = "running"          # a live relay process works on it
HANDED_OUT = "handed_out"    # given to a role Relay cannot see; under two hours ago
REPORT_IN = "report_in"      # the report is there; Relay has not acted on it yet
STOPPED = "stopped"          # the role ended, or its checkout is gone, and no report came
QUIET = "quiet"              # handed out over two hours ago and nothing since
DONE = "done"
ABANDONED = "abandoned"
NOT_VERIFIED = "not_verified"  # the owner closed it without proof
UNKNOWN_CLOSE = "done_unknown"  # closed with no proof on record

MOST_ACTIVITY = 300
MOST_PATCH_BYTES = 200_000
MOST_GIT_BYTES = MOST_PATCH_BYTES * 4
MOST_FILES = 500
GIT_SECONDS = 10
BRIEF_READ = 65_536

_briefs: dict[str, tuple] = {}  # task id -> (stamp of brief.md, parsed brief)


# ---------------------------------------------------------------------------
# Small readers
# ---------------------------------------------------------------------------

def _age_seconds(timestamp) -> float | None:
    parsed = install_layout.parse_utc(timestamp)
    return None if parsed is None else (datetime.now(timezone.utc) - parsed).total_seconds()


def brief_of(task_id: str) -> dict:
    """The brief's title, goal and acceptance criteria. Missing parts are
    None or empty: a brief is free text and may hold none of them."""
    path = settings.TASKS_DIR / task_id / "brief.md"
    try:
        info = os.lstat(path)
    except OSError:
        return {"title": None, "goal": [], "criteria": []}
    stamp = (info.st_mtime_ns, info.st_size)
    if task_id in _briefs and _briefs[task_id][0] == stamp:
        return _briefs[task_id][1]
    text, _ = run_state.read_task_file(settings.TASKS_DIR / task_id, "brief.md")
    parsed = _parse_brief((text or "")[:BRIEF_READ])
    _briefs[task_id] = (stamp, parsed)
    return parsed


def _parse_brief(text: str) -> dict:
    lines = text.splitlines()
    title = next((line[2:].strip() for line in lines if line.startswith("# ")), None)
    if title:
        title = re.sub(r"^(Task )?Brief:\s*", "", title, flags=re.IGNORECASE) or None

    def section(*names: str) -> str:
        taken, inside = [], False
        for line in lines:
            if line.startswith("## "):
                inside = line[3:].strip().lower().rstrip(":") in names
            elif inside:
                taken.append(line)
        return "\n".join(taken).strip()
    criteria = [re.sub(r"^\s*(?:[-*]|\d+[.)])\s+(?:\[[ xX]\]\s*)?", "", line).strip()
                for line in section("acceptance criteria", "acceptance", "criteria", "done when").splitlines()
                if re.match(r"\s*(?:[-*]|\d+[.)])\s+", line)]
    return {"title": printable(title, 200) if title else None,
            "goal": markdown_blocks.to_blocks(section("goal", "outcome", "objective", "what")),
            "criteria": criteria}


def open_checkouts() -> dict[str, str]:
    rows = settings.get_db_connection().execute(
        "SELECT task_id, worktree_path FROM tasks WHERE status IN ('in_progress', 'blocked')")
    return {row[0]: row[1] for row in rows if row[1]}


def _live() -> dict[str, running.Process]:
    return {process.task: process for process in running.alive_processes(settings.RELAY_HOME) if process.task}


# ---------------------------------------------------------------------------
# A task's state, and what is wrong with it
# ---------------------------------------------------------------------------

def _state(row: dict, live: dict, ended: dict, checkout_gone: bool) -> tuple[str, dict | None]:
    """(state, problem). `problem` says in words why the task is not moving
    and the command that helps; None when nothing is wrong."""
    task_id, gate = row["task_id"], row["gate_state"]
    if row["status"] == release_record.CLOSED_UNVERIFIED:
        return NOT_VERIFIED, None
    if row["status"] == "abandoned":
        return ABANDONED, None
    if gate == GATE_CLOSED or row["status"] == "completed":
        return (DONE if row.get("verified") else UNKNOWN_CLOSE), None
    gone = {"text": "Its checkout folder is gone, so no role can work on it.",
            "fix": f"relay resume {task_id}", "why": "resume prints how to put the checkout back; "
            "abort ends the task"} if checkout_gone else None
    if gate == GATE_WAITING_ON_OWNER:
        return NEEDS_YOU, gone
    if task_id in live:
        return RUNNING, gone
    if gone:
        return STOPPED, gone
    if gate == GATE_READY:
        return REPORT_IN, {"text": "The report is in, and Relay has not been told to go on.",
                           "fix": f"relay run {task_id}", "why": "reads the report and carries on"}
    latest = row["latest_step"] or {}
    role = board_view.role_title(latest.get("phase") or row["current_phase"])
    end = ended.get((task_id, latest.get("step")))
    if end:
        how = "was stopped before it finished" if end["stopped"] else "ended without leaving a report"
        return STOPPED, {"text": f"The {role} {how}.", "fix": f"relay run {task_id}",
                         "why": "hands the same step to the same role again"}
    age = _age_seconds(latest.get("started"))
    if age is not None and age <= running.ACTIVE_STEP_WINDOW.total_seconds():
        return HANDED_OUT, None
    return QUIET, {"text": f"The {role} was handed this step over two hours ago. There is no report, and "
                           f"Relay started no process for it that is still running.",
                   "fix": f"relay run {task_id}", "why": "hands the same step to the same role again"}


def _latest(updated: str, end: dict | None) -> str:
    """When something last happened: a role that ended changes the task's page, not its row."""
    return max(str(updated), str(end["at"])) if end else updated


def _row(task: dict, live: dict, ended: dict, checkouts: dict, config: dict | None = None) -> dict:
    task_id, latest = task["task_id"], task["latest_step"] or {}
    checkout = checkouts.get(task_id)
    state, problem = _state(task, live, ended, bool(checkout) and not Path(checkout).is_dir())
    process = live.get(task_id)
    hung, _ = live_stream.hung_info(task_id, process, config) if state == RUNNING else (False, None)
    return {"id": task_id, "title": brief_of(task_id)["title"], "project": task["repo"], "state": state,
            "line": board_view.row_line(task, datetime.now()) if state in (NEEDS_YOU, DONE, UNKNOWN_CLOSE, NOT_VERIFIED, ABANDONED) else None,
            "phase": latest.get("phase") or task["current_phase"], "step": latest.get("step"),
            "verdict": latest.get("verdict"), "started": latest.get("started"),
            "running_since": process.started_at if process else None,
            "hung": hung,
            "created": task["created"], "updated": _latest(task["updated"], ended.get((task_id, latest.get("step")))),
            "gate_kind": task["gate_kind"],
            "problem": problem}


def overview(config: dict) -> dict:
    """Every project and every task, each task with its one state."""
    live, ended, checkouts = _live(), read_api.ended_roles(config), open_checkouts()
    rows = [_row(task, live, ended, checkouts, config) for task in read_api.list_payload(config)["tasks"]]
    tracks = _tracks()
    for row in rows:
        row["track"] = tracks.get(row["id"], [])
        if row["state"] == NEEDS_YOU:
            row["asks"], row["says"] = _asks(row, config)
    try:
        registered = registry.projects()
    except registry.RegistryError:
        registered = {}
    known = {alias: {"alias": alias, "path": _home_as_tilde(folder), "registered": True, "exists": folder.is_dir()}
             for alias, folder in registered.items()}
    for row in rows:
        known.setdefault(row["project"], {"alias": row["project"], "path": None, "registered": False, "exists": None})
    return {"projects": [known[alias] for alias in sorted(known, key=str)], "tasks": rows, "version": VERSION,
            "unasked": any(agents.launch_settings(phase, config).permission_mode == "bypassPermissions"
                           for phase in settings.PIPELINE_ORDER),
            "demo": bool(os.environ.get("RELAY_DEMO")), "agent_session": audit_ledger.agent_session()}


_WENT_WRONG = frozenset({"changes_requested", "fail", "findings", "blocked", "not-ready", "deploy-failed", "rolled-back"})


def _tracks() -> dict[str, list]:
    """Each task's steps in the order they ran, as [phase, how it went]:
    ok, bad (the role asked for changes, or Relay's test run failed), or
    open (no verdict yet)."""
    conn = settings.get_db_connection()
    failed = set()
    for row in conn.execute("SELECT task_id, step, payload FROM events WHERE event_type = ?", (db.EVENT_TEST_RUN,)):
        # The outcome alone is wanted, and a payload can be large.
        if re.search(r'"outcome": *"failed"', row[2] or ""):
            failed.add((row[0], row[1]))
        else:
            failed.discard((row[0], row[1]))
    tracks = {}
    for row in conn.execute("SELECT task_id, step, phase, verdict FROM steps ORDER BY task_id, step"):
        went = ("open" if row[3] is None else
                "bad" if row[3] in _WENT_WRONG or (row[0], row[1]) in failed else "ok")
        tracks.setdefault(row[0], []).append([row[2], went])
    return tracks


_asked_before: dict[str, tuple] = {}  # task id -> (what the line was made from, the line)


def _asks(row: dict, config: dict) -> tuple[str, dict | None]:
    """What a waiting task asks of the owner, and what the role that
    stopped it says, each in one line."""
    task_id = row["id"]
    try:
        folder = os.stat(settings.TASKS_DIR / task_id).st_mtime_ns
    except OSError:
        folder = None
    made_from = (row["updated"], row["step"], row["verdict"], row["gate_kind"], folder)
    if task_id in _asked_before and _asked_before[task_id][0] == made_from:
        return _asked_before[task_id][1]
    status = read_api.status_payload(task_id, config)
    view = board_view.gate_view(status, datetime.now())
    line = (printable(_asked(status), 300), _claim(status, view))
    _asked_before[task_id] = (made_from, line)
    return line


def _claim(status: dict, view: dict) -> dict | None:
    """The role's own summary of its report, with who says it."""
    latest = status["latest_step"] or {}
    if status["gate"]["kind"] in (GATE_RETRY_LIMIT, read_api.GATE_TIME_LIMIT) or not latest:
        return None  # Relay stopped it: that report is not the news
    read = board_view._Reports(status["task"]["task_id"]).get(latest["artifact"]) if latest.get("artifact") else None
    summary = read and read["report"] and read["report"]["summary_line"]
    return {"who": board_view.role_title(latest["phase"]), "words": printable(summary, 300)} if summary else None


def _asked(status: dict) -> str:
    """What the owner is asked, in one line: the Arbiter's question where it
    gave one, else Relay's own words."""
    gate, latest = status["gate"], status["latest_step"] or {}
    question = (gate.get("arbiter") or {}).get("question")
    if question:
        return question
    role = board_view.role_title(gate["next_phase"] or latest.get("phase"))
    if gate["kind"] == GATE_RETRY_LIMIT:
        run = next((run for run in reversed(status["test_runs"]) if run["step"] == latest.get("step")), None)
        still = " The tests still fail." if run and run["outcome"] == "failed" else ""
        times = status["retries"].get(gate["next_phase"], 0)
        return f"The {role} was sent back {times} {'time' if times == 1 else 'times'} in a row and Relay stopped.{still}"
    if gate["kind"] == read_api.GATE_TIME_LIMIT:
        return f"The {role} ran out of time and was stopped before it reported."
    return board_view.question(gate, latest.get("phase"))


def _with_choices_named(text: str | None, said: dict) -> str | None:
    """Relay's warnings name the Arbiter's choices `arbiter-2`. The page
    shows what the choice says instead."""
    return text and re.sub(r"arbiter-\d+", lambda found: f"\u201c{printable(said.get(found[0], found[0]), 120)}\u201d", text)


def _home_as_tilde(path) -> str:
    text, home = str(path), str(Path.home())
    return "~" + text[len(home):] if text == home or text.startswith(home + os.sep) else text


# ---------------------------------------------------------------------------
# One task
# ---------------------------------------------------------------------------

def task(task_id: str, config: dict) -> dict:
    status = read_api.status_payload(task_id, config)
    summary, checkout = status["task"], status["task"]["worktree_path"]
    gone = bool(checkout) and not Path(checkout).is_dir()
    ended = read_api.ended_roles(config, task_id)
    state, problem = _state({**gate_card.row_of(status), "latest_step": status["latest_step"]}, _live(),
                            ended, gone and summary["status"] in ("in_progress", "blocked"))
    reports = board_view._Reports(task_id)
    head = None if gone else audit_ledger.current_head(checkout)
    commits = _step_commits(task_id)
    step_providers = _step_providers(task_id)
    runs = {run["step"]: run for run in status["test_runs"]}
    steps = [_step(step, reports, runs.get(step["step"]), commits.get(step["step"]),
                   step_providers.get(step["step"])) for step in status["history"]]
    latest = status["latest_step"]
    for step in steps:
        step["open"] = bool(latest and not latest["recorded"] and step["step"] == latest["step"])
        if step["open"]:
            step["at"] = latest["started"]
    gate = _gate(status, reports)
    process = _live().get(task_id)
    hung, _ = live_stream.hung_info(task_id, process, config) if state == RUNNING else (False, None)
    return {"id": task_id, "title": brief_of(task_id)["title"], "project": summary["repo"], "state": state,
            "problem": problem, "phase": (latest or {}).get("phase") or summary["current_phase"],
            "running_since": process.started_at if process else None,
            "hung": hung,
            "created": summary["created"], "updated": _latest(
                summary["updated"], ended.get((task_id, (status["latest_step"] or {}).get("step")))), "branch": summary["branch"],
            "base": summary["base"], "checkout": _home_as_tilde(checkout) if checkout else None,
            "checkout_gone": gone, "head": head, "brief": brief_of(task_id), "sizing": status["sizing"],
            "steps": steps, "gate": gate, "phase_seconds": status["phase_seconds"],
            "max_retries": status["max_retries"], "builder_steps": status["builder_steps"]["task"],
            "approvals": status["approvals"], "notes": status["owner_notes"], "follow_ups": status["follow_ups"],
            "rulings": [{key: ruling[key] for key in ("step", "decision", "reason", "report", "timestamp")}
                        for ruling in status["arbiter_rulings"]],
            "findings": _findings_over_time(steps), "readiness": _readiness(status, steps, head, gone),
            "timeline": timeline(task_id), "close": _close(status["close"])}


def _close(close: dict | None) -> dict | None:
    """How a closed task was closed, in lines for the page."""
    if close is None:
        return None
    return {"words": printable(close["words"], 200), "verified": close["verified"],
            "reason": printable(close["reason"], 1000) if close["reason"] else None,
            "missing": [printable(line, 400) for line in close["missing"]],
            "moved_past": [printable(f"{found.get('phase')}, {found.get('severity')}: {found.get('text')}", 400)
                           for found in close["moved_past"] if isinstance(found, dict)]}


def _step(step: dict, reports, run: dict | None, commit: str | None,
          runner: dict | None = None) -> dict:
    read = reports.get(step["artifact"]) if step.get("artifact") else None
    report = read["report"] if read else None
    findings = [{"severity": finding["severity"], "text": finding["statement"], "place": finding["place"]}
                for finding in (report or {}).get("findings", [])]
    return {"step": step["step"], "phase": step["phase"], "verdict": step["verdict"],
            "words": board_view.verdict_in_words(step["verdict"]), "at": step["timestamp"],
            "seconds": step["duration_seconds"], "report": step.get("artifact") if read else None,
            "summary": (report or {}).get("summary_line"), "findings": findings,
            "findings_complete": bool(report and report["findings_complete"]) if report and report["rated"] else None,
            "commit": commit, "run": _run(run),
            "provider": (runner or {}).get("provider"),
            "model": (runner or {}).get("model"),
            "sandbox": (runner or {}).get("sandbox")}


def _step_providers(task_id: str) -> dict[int, dict]:
    """The provider, model and sandbox recorded when each step's role ended,
    or when an adopted parallel Security report became a step."""
    conn = settings.get_db_connection()
    found: dict[int, dict] = {}
    for event_type, step_num, raw in conn.execute(
            "SELECT event_type, step, payload FROM events WHERE task_id = ? AND event_type IN (?, ?) ORDER BY id",
            (task_id, db.EVENT_ROLE_ENDED, db.EVENT_PARALLEL_GATE)):
        try:
            payload = json.loads(raw) if raw else {}
        except (ValueError, RecursionError):
            continue
        if not isinstance(payload, dict) or not payload.get("provider"):
            continue
        if event_type == db.EVENT_ROLE_ENDED and isinstance(step_num, int):
            target_step = step_num
        elif (event_type == db.EVENT_PARALLEL_GATE and payload.get("what") == "adopted"
              and isinstance(payload.get("step"), int)):
            target_step = payload["step"]
        else:
            continue
        found[target_step] = {
            "provider": payload.get("provider"),
            "model": payload.get("model"),
            "sandbox": payload.get("sandbox"),
        }
    return found


def _run(run: dict | None) -> dict | None:
    if not run:
        return None
    return {key: run.get(key) for key in ("step", "outcome", "reason", "commit", "command", "exit_code",
                                          "duration_seconds", "tests_run", "counts_unchecked", "timestamp", "log", "checks")}


def _step_commits(task_id: str) -> dict[int, str]:
    """The checkout's commit when each step's verdict was recorded."""
    conn = settings.get_db_connection()
    if db.ledger_version(conn) < 2:
        return {}
    return {row[0]: row[1] for row in conn.execute(
        "SELECT step, head_sha FROM events WHERE task_id = ? AND event_type = ? AND head_sha IS NOT NULL ORDER BY id",
        (task_id, db.EVENT_VERDICT_RECORDED))}


def _findings_over_time(steps: list[dict]) -> list[dict]:
    """Every rated finding of the task, with the steps that raised it. Two
    are the same only when severity aside their words and place are the
    same; anything looser would be a guess. `standing` is true when the
    role's latest report still lists it."""
    latest_by_role = {step["phase"]: step["step"] for step in steps if step["verdict"]}
    found = {}
    for step in steps:
        for finding in step["findings"]:
            key = (step["phase"], " ".join(str(finding["text"]).lower().split()), finding["place"])
            entry = found.setdefault(key, {**finding, "phase": step["phase"], "steps": []})
            entry["severity"] = finding["severity"]
            entry["steps"].append(step["step"])
    for (phase, _, _), entry in found.items():
        entry["standing"] = entry["steps"][-1] == latest_by_role[phase]
    order = {name: place for place, name in enumerate(report_reader.SEVERITIES)}
    return sorted(found.values(), key=lambda entry: (not entry["standing"], order.get(entry["severity"], 9)))


def _readiness(status: dict, steps: list[dict], head: str | None, checkout_gone: bool) -> list[dict]:
    """What is known about whether the work can ship, one fact per line:
    `state` is yes, no or unknown. It adds up to nothing: the owner does."""
    def line(label, state, detail):
        return {"label": label, "state": state, "detail": detail}
    runs = status["test_runs"]
    if not runs:
        tests = line("Tests", "unknown", "Relay has not run this task's tests")
    elif runs[-1]["outcome"] == evidence.OUTCOME_NOT_COUNTED:
        tests = line("Tests", "unknown", f"no count: {printable(runs[-1]['reason'] or 'no reason recorded', 200)}")
    elif runs[-1]["outcome"] == "not_run":
        tests = line("Tests", "unknown", f"not run: {printable(runs[-1]['reason'] or 'no reason recorded', 200)}")
    else:
        run = runs[-1]
        at = (run["commit"] or "an unknown commit")[:7]
        if run["outcome"] != "passed":
            tests = line("Tests", "no", f"{run['outcome'].replace('_', ' ')} at {at}, run by Relay")
        elif head and run["commit"] != head:
            tests = line("Tests", "no", f"passed at {at}, but the branch has moved to {head[:7]} since")
        elif head is None:
            tests = line("Tests", "unknown", f"passed at {at}; the checkout's commit cannot be read now")
        else:
            tests = line("Tests", "yes", f"passed at {at}, the branch's latest commit, run by Relay")
    lines = [tests]
    for phase, clean in (("reviewer", ("approved",)), ("tester", ("pass",)), ("security", ("secure",))):
        said = [step for step in steps if step["phase"] == phase and step["verdict"]]
        title = {"reviewer": "Review", "tester": "Testing", "security": "Security"}[phase]
        if not said:
            lines.append(line(title, "unknown", "has not run on this task"))
            continue
        last = said[-1]
        moved = head and last["commit"] and last["commit"] != head
        words = f"{last['words'].lower()} at step {last['step']}"
        if moved:
            lines.append(line(title, "no", f"{words}, before the latest commit"))
        else:
            lines.append(line(title, "yes" if last["verdict"] in clean else "no", words))
    if checkout_gone:
        lines.append(line("Checkout", "no", "the folder is gone"))
    return lines


# ---------------------------------------------------------------------------
# The gate: what the owner is asked
# ---------------------------------------------------------------------------

# A short label for each choice, and whether it is hard to take back.
_CHOICE_LABELS = {"approve": "Approve", "approve-commit": "Approve this commit", "accept-close": "Accept and close", "accept-and-log": "Accept and log findings",
                  "deploy-done": "I deployed it. Close the task", "send-back": "Send back", "start-again": "Start again",
                  "ask-arbiter-again": "Ask the Arbiter again", "move-to": "Move to a phase", "abort": "Abort the task",
                  "note": "Add a note", "accept-tests": "Accept the changed tests", "ask-again": "Ask the role again",
                  "close-unverified": "Close without proof"}


def _choice_words(choice: gate_card.Choice, said: dict) -> str:
    """What the choice makes Relay do. The Arbiter's own words are its label."""
    if choice.targets == ("done",) and choice.name in said:
        return "Closes the task. Recorded as an approval of this step."
    if choice.name == "abort":
        return "Closes the task unfinished. Its branch and history stay. It cannot be opened again."
    if choice.name == "send-back" and said:
        return "Sends it back without choosing one of the Arbiter's answers. Say in a note what to do."
    if choice.name in said:
        runs = {gate_card.SEND_BACK: "Sends it back to the Builder for another round.",
                gate_card.ABORT: "Aborts the task.", gate_card.NOTE: "Adds your note and moves nothing."}
        return runs.get(choice.action) or f"Moves the task to {board_view.role_title(choice.targets[0])}."
    if choice.name == "deploy-done":
        return ("Say this only when it is live and the smoke test passed. Relay does not deploy and does not check. "
                "It closes the task.")
    if choice.name == "move-to":
        return "Moves the task to the phase you pick. Recorded as an approval of this step."
    return choice.words


def _gate(status: dict, reports) -> dict | None:
    if status["gate"]["state"] != GATE_WAITING_ON_OWNER:
        return None
    view = board_view.gate_view(status, datetime.now(), reports)
    offered = gate_card.choices(status, reports)
    recommended = gate_card.recommended_choice(status, offered)
    ruling = status["gate"].get("arbiter") or {}
    latest = status["latest_step"] or {}
    said = {choice["name"]: choice["says"] for choice in ruling.get("choices") or []}
    return {"kind": status["gate"]["kind"], "step": latest.get("step"), "phase": latest.get("phase"),
            "since": latest.get("started"), "headline": _asked(status), "says": _claim(status, view), "ask": view["ask"],
            "question": ruling.get("question"), "reason": ruling.get("reason"),
            "warning": _with_choices_named(view["relay_warning"], said), "capped": view["capped"], "findings": view["findings"],
            "report": latest.get("artifact"), "seen": gate_card.seen_digest(status),
            "next_phase": status["gate"]["next_phase"],
            "evidence": [printable(line, 600) for line in gate_card.proof_lines(status["gate"])],
            "choices": [{"name": choice.name, "label": said.get(choice.name) or _CHOICE_LABELS.get(choice.name, choice.name),
                         "words": _choice_words(choice, said), "phases": list(choice.targets) if choice.name == "move-to" else [],
                         "recommended": choice.name == recommended,
                         "closes": (choice.action in (gate_card.ABORT, gate_card.CLOSE_UNVERIFIED)
                                    or choice.targets == ("done",)),
                         "needs_note": choice.action in (gate_card.NOTE, gate_card.CLOSE_UNVERIFIED)} for choice in offered]}


# ---------------------------------------------------------------------------
# History in words
# ---------------------------------------------------------------------------

_SKIPPED = (db.EVENT_STATE_SAVED, db.EVENT_RISK_HINT, db.EVENT_RETRY)


def _provenance(payload: dict) -> str:
    session = payload.get("agent_session")
    if session:
        return f"recorded from an agent session ({printable(session, 60)})"
    where = "the dashboard" if payload.get("via") == "dashboard" else "a terminal"
    return f"recorded from {where}; who ran it was not verified"


def _event_words(event_type: str, phase, step, verdict, payload: dict) -> tuple[str, str, str | None]:
    """(source, sentence, detail) for one event."""
    role, note = board_view.role_title(phase), payload.get("note")
    note = printable(note, 600) if isinstance(note, str) and note else None
    if event_type == db.EVENT_TASK_CREATED:
        return "relay", "Task started", None
    if event_type == db.EVENT_VERDICT_RECORDED:
        return "role", f"{role} reported: {(board_view.verdict_in_words(verdict) or 'no verdict').lower()}", None
    if event_type == db.EVENT_TEST_RUN:
        outcome = str(payload.get("outcome") or "unknown").replace("_", " ")
        at = str(payload.get("commit") or "")[:7]
        return "relay", f"Relay ran the tests: {outcome}" + (f" at {at}" if at else ""), \
            printable(payload["reason"], 300) if payload.get("reason") else None
    if event_type == db.EVENT_APPROVAL:
        target = board_view.role_title(payload.get("next_phase")) if payload.get("next_phase") != "done" else "Done"
        method = "Moved" if payload.get("method") == "override" else "Approved"
        words = f"{method} from {role} to {target}" if payload.get("next_phase") else f"Signed off at {role}"
        return "decision", f"{words}, {_provenance(payload)}", note
    if event_type == db.EVENT_SENT_BACK:
        return "decision", f"Sent back to {board_view.role_title(payload.get('to_phase'))}", note
    if event_type == db.EVENT_OWNER_NOTE:
        return "decision", "Note added", printable(payload.get("text") or note or "", 600) or None
    if event_type == db.EVENT_ROLE_ENDED:
        if payload.get("stopped"):
            return "decision", f"{role} was stopped before it finished", None
        code = payload.get("exit_code")
        runner = [x for x in (payload.get("provider"), payload.get("model")) if x]
        via = f" ({', '.join(runner)})" if runner and (payload.get("provider") != "claude" or payload.get("model")) else ""
        return "relay", f"{role}'s process ended{via}" + ("" if code == 0 else f" with exit code {code}"), None
    if event_type == db.EVENT_STEP_RESUMED:
        return "relay", f"{role} started on step {step}", None
    if event_type == db.EVENT_TIME_LIMIT_STOP:
        return "relay", f"{role} stopped at its time limit", None
    if event_type == db.EVENT_SLEPT_DURING_STEP:
        return "relay", f"The computer slept while {role} worked", None
    if event_type == db.EVENT_ARBITER_STARTED:
        return "relay", "The Arbiter was called", None
    if event_type == db.EVENT_ARBITER_RULED:
        ruling = payload.get("ruling") if isinstance(payload.get("ruling"), dict) else {}
        return "role", f"Arbiter ruled: {printable(ruling.get('decision') or 'unknown', 60).replace('-', ' ')}", \
            printable(ruling.get("reason") or "", 600) or None
    if event_type == db.EVENT_ARBITER_UNREADABLE:
        return "relay", "The Arbiter's report could not be read", None
    if event_type == db.EVENT_FOLLOW_UPS_LOGGED:
        return "relay", "Remaining findings recorded as follow-ups", None
    if event_type == db.EVENT_SIZED:
        size = f"Sized as {payload.get('size')}, {'risky' if payload.get('risky') else 'not risky'}"
        return "relay", size, printable(payload.get("reason") or "", 300) or None
    if event_type == db.EVENT_BASE_CONFIRMED:
        return "relay", "Base branch confirmed", None
    if event_type == db.EVENT_PARALLEL_GATE:
        return "relay", f"Security beside the review: {printable(payload.get('what') or 'recorded', 60)}", None
    if event_type == db.EVENT_RELEASE_DECIDED:
        return _release_words(payload)
    if event_type == db.EVENT_HIGH_ACCEPTED:
        return "decision", f"A high finding from {role} accepted, {session_seen.in_words(payload.get('session'))}", None
    if event_type == db.EVENT_WORKTREE_FINALIZED:
        return "relay", "Merge recorded", None
    return "relay", printable(event_type.replace("_", " ").capitalize(), 80), None


def _release_words(payload: dict) -> tuple[str, str, str | None]:
    commit = printable(str(payload.get("commit") or "?"), 60)[:7]
    if payload.get("decision") == db.RELEASE_UNVERIFIED:
        reason = payload.get("reason")
        return ("decision", f"Closed, not verified, {session_seen.in_words(payload.get('session'))}",
                printable(reason, 600) if isinstance(reason, str) else None)
    if payload.get("decision") == db.RELEASE_OPS:
        return "relay", f"Verified on commit {commit}, so Ops may start", None
    return "relay", f"Verified on commit {commit}, so the task may close", None


def _events(where: str, values: tuple, most: int) -> list[dict]:
    rows = settings.get_db_connection().execute(
        f"SELECT id, task_id, event_type, phase, step, verdict, payload, timestamp FROM events {where} "
        f"ORDER BY id DESC LIMIT ?", (*values, most)).fetchall()
    out = []
    for row in rows:
        try:
            payload = json.loads(row["payload"]) if row["payload"] else {}
        except (ValueError, RecursionError):
            payload = {}
        source, words, detail = _event_words(row["event_type"], row["phase"], row["step"], row["verdict"],
                                             payload if isinstance(payload, dict) else {})
        out.append({"id": row["id"], "task": row["task_id"], "step": row["step"], "at": row["timestamp"],
                    "source": source, "words": words, "detail": detail})
    return out


def timeline(task_id: str) -> list[dict]:
    marks = ",".join("?" * len(_SKIPPED))
    return _events(f"WHERE task_id = ? AND event_type NOT IN ({marks})", (task_id, *_SKIPPED), MOST_ACTIVITY)


def activity() -> dict:
    skipped = (*_SKIPPED, db.EVENT_BASE_CONFIRMED)
    marks = ",".join("?" * len(skipped))
    events = _events(f"WHERE event_type NOT IN ({marks}) AND NOT (event_type = '{db.EVENT_ROLE_ENDED}' AND "
                     f"payload LIKE '%\"exit_code\": 0%')", skipped, MOST_ACTIVITY)
    projects = dict(settings.get_db_connection().execute("SELECT task_id, repo FROM tasks").fetchall())
    return {"events": [{**event, "project": projects.get(event["task"])} for event in events], "most": MOST_ACTIVITY}


# ---------------------------------------------------------------------------
# Reports and changed files
# ---------------------------------------------------------------------------

def report(task_id: str, name: str, config: dict) -> dict:
    text, problem = gate_card.report_text(task_id, name, config)
    if problem:
        return {"name": name, "blocks": [], "problem": problem}
    blocks = markdown_blocks.to_blocks(text)
    if text.startswith("---") and blocks and blocks[0]["kind"] == markdown_blocks.CODE:
        # What it says (task, step, verdict) is on the page already. It is kept, folded, and last.
        blocks = [*blocks[1:], {**blocks[0], "header": True}]
    return {"name": name, "blocks": blocks, "problem": None}


def _git(folder: str, *arguments: str) -> str | None:
    """git, read-only, running nothing the repository's config names."""
    command = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "core.quotePath=false",
               "-C", folder, *arguments]
    try:
        git = subprocess.Popen(command, env=audit_ledger.git_environment(), stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError:
        return None
    late = threading.Timer(GIT_SECONDS, git.kill)
    late.start()
    with git:
        # Only as much as is shown is ever held, however large the change is.
        output = git.stdout.read(MOST_GIT_BYTES)
        cut = len(output) == MOST_GIT_BYTES
        if cut:
            git.kill()
    late.cancel()
    return None if git.returncode and not cut else output.decode("utf-8", "replace")


def _commit(folder: str, name) -> str | None:
    if not name:
        return None
    found = _git(folder, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{name}^{{commit}}")
    return found.strip() if found else None


def _where_the_work_is(status: dict, config: dict) -> tuple[str, str, str] | str:
    """(folder, first commit, last commit) of the task's branch, or why there is none."""
    summary = status["task"]
    folder = summary["worktree_path"]
    if not folder or not Path(folder).is_dir():
        try:
            repository = registry.projects().get(summary["repo"])
        except registry.RegistryError:
            repository = None
        if not repository or not repository.is_dir():
            return "The checkout is gone and the project's folder cannot be read."
        folder = str(repository)
        last = _commit(folder, summary["branch"])
    else:
        last = _commit(folder, "HEAD")
    # The commit Relay confirmed, never the base's name: a branch or tag can be given any name.
    base = _commit(folder, base_trust.recorded_commit(
        summary["task_id"], run_state.load_run_state(summary["task_id"], config), config))
    if not base:
        return "Relay has no confirmed base commit for this task, so it cannot say what the branch changed."
    if not last:
        return "The task's branch cannot be found in the repository."
    fork = (_git(folder, "merge-base", base, last) or "").strip()
    return (folder, base, fork, last) if fork else "The branch shares no history with its base."


def changes(task_id: str, config: dict, path: str | None = None) -> dict:
    """The files the task's branch changes, or one file's patch."""
    found = _where_the_work_is(read_api.status_payload(task_id, config), config)
    if isinstance(found, str):
        return {"files": [], "commits": [], "problem": found}
    folder, base, fork, last = found
    safe = ("--no-ext-diff", "--no-textconv", "--no-color", "--no-renames")
    if path is not None:
        patch = _git(folder, "diff", *safe, fork, last, "--", f":(top,literal){path}")
        return {"path": path, "patch": (patch or "")[:MOST_PATCH_BYTES], "cut": len(patch or "") > MOST_PATCH_BYTES,
                "problem": "git could not show this file" if patch is None else None}
    numbers = _git(folder, "diff", *safe, "--numstat", "-z", fork, last)
    log = _git(folder, "log", "--no-show-signature", "--max-count=50", "--format=%H%x1f%s%x1f%cI", f"{fork}..{last}")
    base_data, _ = evidence.profile_at(Path(folder), base)
    additions, _ = risk_hint.profile_additions(base_data)
    patterns = risk_hint.patterns_for(additions)
    files = []
    for entry in (numbers or "").split("\0"):
        parts = entry.split("\t", 2)
        if len(parts) == 3:
            matched_risk = [
                category for category in risk_hint.RISK_CATEGORIES
                if any(risk_hint.matches(parts[2], pat) for pat in patterns[category])
            ]
            files.append({"path": parts[2], "added": int(parts[0]) if parts[0].isdigit() else None,
                          "removed": int(parts[1]) if parts[1].isdigit() else None,
                          "risk": matched_risk})
    commits = [dict(zip(("commit", "subject", "at"), line.split("\x1f"))) for line in (log or "").splitlines()]
    return {"files": files[:MOST_FILES], "more": max(0, len(files) - MOST_FILES), "commits": commits,
            "from": fork, "to": last, "problem": "git could not compare the branch with its base" if numbers is None else None}


# ---------------------------------------------------------------------------
# Health and settings
# ---------------------------------------------------------------------------

def live_unlocked(task_id: str, config: dict) -> dict:
    """Live process snapshot, hung-process status, and log tail without holding the ledger lock."""
    return live_stream.live_status(task_id, config, process=_live().get(task_id))


def live(task_id: str, config: dict) -> dict:
    """Live process snapshot, hung-process status, and log tail for `task_id`."""
    read_api.status_payload(task_id, config)
    return live_unlocked(task_id, config)


def worktrees(config: dict, linked: dict | None | object = worktrees_view._UNSET) -> dict:
    """Registered repo worktrees and (if opted in) external sessions."""
    return {
        **worktrees_view.worktrees(linked=linked),
        "external_sessions": worktrees_view.external_sessions(config),
    }


def health() -> dict:
    """The doctor's findings, from the same checks `relay doctor` runs."""
    started = time.monotonic()
    findings = [{"check": name, "level": finding.severity.name.lower(), "message": finding.message, "fix": finding.fix}
                for name, finding in doctor.examine()]
    return {"findings": findings, "seconds": round(time.monotonic() - started, 2)}


_HIDDEN = re.compile(r"token|secret|password|passwd|credential|api_?key|auth", re.IGNORECASE)


def settings_view(config: dict) -> dict:
    """What Relay runs with. A setting is listed with the default beside it;
    one whose name looks like a secret is never shown."""
    def shown(name, value):
        return "hidden" if _HIDDEN.search(str(name)) else value
    values = [{"name": name, "value": shown(name, value), "default": shown(name, settings.DEFAULT_CONFIG.get(name)),
               "changed": value != settings.DEFAULT_CONFIG.get(name), "known": name in settings.DEFAULT_CONFIG}
              for name, value in sorted(config.items()) if not isinstance(value, dict) or name == "human_gates"]
    home = settings.RELAY_HOME
    live = install_layout.live_version(home)
    kept = install_layout.kept_versions(home)
    roles = []
    folder = install_layout.version_dir(home, live) if live else Path(__file__).resolve().parent.parent
    for path in sorted((folder / "agents").glob("*.md")):
        described = re.search(r"^description:\s*(.+)$", path.read_text(errors="replace")[:4000], re.MULTILINE)
        launch = agents.launch_settings(path.stem, config)
        roles.append({"name": path.stem, "description": described.group(1).strip() if described else None,
                      "provider": launch.provider,
                      "sandbox": providers.effective_sandbox(path.stem, launch.provider, launch.sandbox),
                      "model": launch.model,
                      "permission": launch.permission_mode, "minutes": launch.timeout_seconds // 60})
    integrations = [{"name": name, "found": shutil.which(program) is not None, "for": what}
                    for name, program, what in (("Claude Code", "claude", "running roles"),
                                                ("Codex", "codex", "running roles in read-only or write sandboxes"),
                                                ("Antigravity (agy)", "agy", "running Gemini roles"),
                                                ("Grok", "grok", "running adversarial review or security roles"),
                                                ("Git", "git", "everything"),
                                                ("GitHub CLI", "gh", "opening pull requests in some roles"))]
    return {"version": VERSION, "live": live, "running": settings.VERSION_ID, "kept": list(kept),
            "home": _home_as_tilde(home), "settings": values, "roles": roles, "integrations": integrations}
