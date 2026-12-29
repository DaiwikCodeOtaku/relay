"""Every command and every dashboard action, and what each can do to a
task: none closes one as completed, or opens Ops, without proof. A command
or action that is not listed here fails, so a new one has to be thought
about."""

import ast
import re
import sys
from pathlib import Path

import pytest

import audit
import dashboard_actions
import db
import door
import relay
import settings
from tests.evidence_gate_fixtures import T, no_role_started, project  # noqa: F401  (fixtures)
from tests.walk_fixtures import config  # noqa: F401  (a fixture)

ORCHESTRATOR = Path(__file__).resolve().parent.parent

# The ways a task can close as completed or go into Ops. Each is tried below,
# refused and allowed.
CAN_FINISH_A_TASK = {"next", "run", "resume", "send-back", "override", "decide"}
# These write, and none of them can: they make, stop or end a task, note
# something, change its size, or record a release of what is already closed.
CANNOT_FINISH_A_TASK = {"start", "new", "stop", "abort", "note", "resize", "proto", "promote", "register", "init",
                        "approve", "finalize", "deploy", "recover", "rollback", "demo"}
ONLY_READS = {"status", "list", "gate-check", "profile", "validate", "waiting", "card", "show", "doctor", "versions",
              "audit", "receipt", "verify-chain", "dashboard", "hub"}

DASHBOARD_ACTIONS = {"decide": "decide", "run": "run", "note": "note", "stop": "stop", "abort": "abort"}
DASHBOARD_ELSEWHERE = {"/api/tasks": "new", "/api/projects": "init"}


def commands_there_are() -> set[str]:
    listed = re.search(r'add_argument\("command", choices=(\[[^\]]*\])', (ORCHESTRATOR / "relay.py").read_text())
    return set(ast.literal_eval(listed[1])) | set(audit.COMMANDS) | set(relay.OWN_PARSER)


def test_every_command_is_listed():
    groups = (CAN_FINISH_A_TASK, CANNOT_FINISH_A_TASK, ONLY_READS)
    assert sum(map(len, groups)) == len(set().union(*groups))
    assert commands_there_are() == set().union(*groups)


def test_every_dashboard_action_is_listed_and_is_a_command():
    """The dashboard changes a task only by running the command of that
    name, so what holds for the command holds for the page."""
    assert set(dashboard_actions.ON_A_TASK) == set(DASHBOARD_ACTIONS)
    assert set(dashboard_actions.ELSEWHERE) == set(DASHBOARD_ELSEWHERE)
    source = (ORCHESTRATOR / "dashboard_actions.py").read_text()
    assert "import db" not in source and "import commands" not in source and "import run_state" not in source


# --- each way, refused and allowed ----------------------------------------------

def at_the_reviewer(project):
    """The Reviewer's pass is in and unread. A close or Ops is next."""
    project.start(risky="no", deploy="yes").built()
    project.report("approved")


def in_ops(project):
    project.start(risky="no", deploy="yes").built()
    project.role("reviewer")
    assert project.phase == "ops"


def at_the_deploy_gate(project):
    in_ops(project)
    project.report("deploy-ready")
    project.next()
    assert project.status["gate"]["kind"] == "deploy_approval"


def ops_needs_more(project):
    in_ops(project)
    project.report("needs-manual-steps")
    project.next()


def on_the_card(project, choice, *more):
    status = project.status
    return ["decide", T, choice, "--step", str(status["latest_step"]["step"]), "--gate", status["gate"]["kind"], *more]


# (name, where the task is, the command, what it does with proof)
WAYS = [
    ("next", at_the_reviewer, lambda p: ["next", T], "ops"),
    ("run", at_the_reviewer, lambda p: ["run", T], "ops"),
    ("override done", at_the_reviewer, lambda p: ["override", T, "done"], "completed"),
    ("override ops", at_the_reviewer, lambda p: ["override", T, "ops"], "ops"),
    ("decide deploy-done", at_the_deploy_gate, lambda p: on_the_card(p, "deploy-done"), "completed"),
    ("decide move-to ops", at_the_deploy_gate, lambda p: on_the_card(p, "move-to", "--to", "ops"), "ops"),
    ("resume", in_ops, lambda p: ["resume", T], "handed out"),
    ("send-back", ops_needs_more, lambda p: ["send-back", T, "--note", "Again."], "ops"),
]


def relay_does(monkeypatch, config, arguments) -> int:
    monkeypatch.setattr(settings, "load_config", lambda: config)
    monkeypatch.setattr(sys, "argv", ["relay", *arguments])
    try:
        relay.main()
    except SystemExit as ended:
        return int(ended.code or 0)
    return 0


def test_every_command_that_can_is_tried():
    assert {name.split()[0] for name, *_ in WAYS} == CAN_FINISH_A_TASK


@pytest.mark.parametrize("where, command", [way[1:3] for way in WAYS], ids=[way[0] for way in WAYS])
def test_no_way_in_without_proof(project, config, monkeypatch, no_role_started, where, command):
    where(project)
    arguments = command(project)
    project.commit("flag.txt", "bad\n")           # the tests of what would close now fail
    ops_steps, ops_started = project.steps.count("ops"), no_role_started.count("ops")
    released = len(project.events("release_decided"))
    relay_does(monkeypatch, config, arguments)
    assert not project.closed
    assert (project.steps.count("ops"), no_role_started.count("ops")) == (ops_steps, ops_started)
    assert len(project.events("release_decided")) == released


@pytest.mark.parametrize("where, command, then", [way[1:] for way in WAYS], ids=[way[0] for way in WAYS])
def test_each_way_works_with_proof(project, config, monkeypatch, no_role_started, where, command, then):
    where(project)
    arguments = command(project)
    ops_steps, ops_started = project.steps.count("ops"), no_role_started.count("ops")
    relay_does(monkeypatch, config, arguments)
    if then == "completed":
        assert project.row["status"] == "completed" and project.status["task"]["verified"] is True
    else:
        assert no_role_started.count("ops") == ops_started + 1
        assert project.steps.count("ops") == ops_steps + (then == "ops")


@pytest.mark.parametrize("where, command", [way[1:3] for way in WAYS], ids=[way[0] for way in WAYS])
def test_without_the_guard_a_task_slips_through(project, config, monkeypatch, no_role_started, where, command):
    """The first test can fail: take the door and the ledger's own check
    out, and the same command closes the task or starts Ops."""
    where(project)
    arguments = command(project)
    project.commit("flag.txt", "bad\n")
    before = project.steps.count("ops"), no_role_started.count("ops")
    monkeypatch.setattr(db, "_require_proof", lambda *args: None)
    monkeypatch.setattr(door, "look", lambda *args, **kwargs: door.Look(commit=project.head, run_event=1))
    monkeypatch.setattr(door, "ops_step_without_proof", lambda *args: None)
    relay_does(monkeypatch, config, arguments)
    assert project.closed or (project.steps.count("ops"), no_role_started.count("ops")) != before


# --- the ledger is written in one place ---------------------------------------

WRITES = re.compile(r"\b(UPDATE\s+(?:tasks|steps)\s+SET|(?:INSERT|REPLACE)(?:\s+OR\s+\w+)?\s+INTO\s+(?:tasks|steps)\b|"
                    r"DELETE\s+FROM\s+(?:tasks|steps)\b)", re.IGNORECASE)
WHERE_THEY_ARE = {
    # A task's status, phase and steps.
    ("db", "_insert_task_row"), ("db", "update_task"), ("db", "close_unverified"), ("db", "record_dispatch"),
    ("db", "record_verdict"), ("db", "sync_step_verdict_from_file"),
    ("migrate_legacy", "import_task"),
    # Only the commit a task was last seen on, and what was merged and deployed.
    ("db", "release_refusal"), ("db", "record_approval"), ("audit_ledger", "capture"), ("audit", "record_release"),
}


def functions_that_write() -> dict[tuple[str, str], str]:
    found = {}
    for path in sorted(ORCHESTRATOR.glob("*.py")):
        tree = ast.parse(path.read_text())
        for function in (node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)):
            text = " ".join(node.value for node in ast.walk(function)
                            if isinstance(node, ast.Constant) and isinstance(node.value, str))
            if WRITES.search(text):
                found[(path.stem, function.name)] = text
    return found


def test_tasks_and_steps_are_written_only_where_the_guard_is():
    assert set(functions_that_write()) == WHERE_THEY_ARE


def test_a_release_record_never_changes_a_status():
    for name in (("audit", "record_release"), ("audit_ledger", "capture")):
        assert not re.search(r"\bstatus\s*=\s*\?|'status'|current_phase\s*=", functions_that_write()[name]), name
