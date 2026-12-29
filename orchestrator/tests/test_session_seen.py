"""What Relay sees of who runs a command (session_seen.py), and the
actions only the owner may take."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import commands
import db
import session_seen
import settings
from tests.evidence_gate_fixtures import T, project  # noqa: F401  (a fixture)
from tests.git_fixtures import commit_all, write_profile
from tests.owner_terminal import as_the_owner, owners_environment
from tests.walk_fixtures import config  # noqa: F401  (a fixture)

ORCHESTRATOR = Path(__file__).resolve().parent.parent
LOOK = "import json, session_seen; print(json.dumps(session_seen.look().as_record()))"


def looked(command=None, *, terminal=True, **variables) -> dict:
    env = {**owners_environment(), "PYTHONPATH": str(ORCHESTRATOR), **variables}
    done = as_the_owner(command or [sys.executable, "-c", LOOK], cwd=ORCHESTRATOR, env=env, terminal=terminal)
    assert done.returncode == 0, done.stdout
    return json.loads(done.stdout.strip().splitlines()[-1])


# --- what is seen ---------------------------------------------------------

def test_a_terminal_with_nothing_above_it_is_not_an_agents():
    record = looked()
    assert record == {"agent": None, "seen_by": None, "terminal": True, "via": None, "cannot_tell": None}
    assert session_seen.nothing_like_an_agent(record)


def test_a_command_with_no_terminal_is_not_the_owners():
    record = looked(terminal=False)
    assert record["terminal"] is False
    assert not session_seen.nothing_like_an_agent(record)


@pytest.mark.parametrize("variable", ["CLAUDECODE", "CODEX_THREAD_ID", "CODEX_SANDBOX", "GEMINI_CLI", "CURSOR_AGENT"])
def test_the_variables_agent_tools_set_are_seen(variable):
    record = looked(**{variable: "1"})
    assert record["agent"] and record["seen_by"] == "environment"


def test_an_agent_above_is_seen_when_its_variables_are_gone(tmp_path):
    """A tool's program starts a shell, which starts relay with a clean environment."""
    program = tmp_path / "codex"
    shutil.copy(shutil.which("bash"), program)
    program.chmod(0o755)
    if subprocess.run([str(program), "-c", "true"]).returncode:   # a system shell macOS will not run as a copy
        program.unlink()
        program.write_text(f"#!{sys.executable}\nimport subprocess, sys\nsys.exit(subprocess.run(sys.argv[2:]).returncode)\n")
        program.chmod(0o755)
        command = [str(program), "--", sys.executable, "-c", LOOK]
    else:
        command = [str(program), "-c", f"{sys.executable} -c '{LOOK}'; exit $?"]
    record = looked(command)
    assert (record["agent"], record["seen_by"]) == ("Codex", "parent program")


def test_a_role_relay_started_is_an_agent():
    assert session_seen.agent_in(["python3", "/x/relay.py", "run", "task"]) == session_seen.RELAY_ROLE
    assert session_seen.agent_in(["python3", "/x/relay.py", "hub", "--dash"]) is None


@pytest.mark.parametrize("arguments", [
    ["vim", "claude"], ["/usr/bin/less", "/home/me/codex/notes.md"], ["tmux", "new", "-s", "gemini"], ["-zsh"], []])
def test_a_program_that_only_names_a_tool_is_not_one(arguments):
    assert session_seen.agent_in(arguments) is None


@pytest.mark.parametrize("arguments", [
    ["claude"], ["/opt/bin/codex", "exec"], ["node", "/usr/lib/node_modules/@openai/codex/bin/codex.js"],
    ["/home/me/.local/share/claude/versions/2.1.0"]])
def test_the_ways_a_tool_runs_are_known(arguments):
    assert session_seen.agent_in(arguments)


def test_when_it_cannot_look_it_refuses(monkeypatch):
    def cannot(pid):
        raise session_seen.CannotLook("ps did not answer")
    monkeypatch.setattr(session_seen, "programs_above", cannot)
    seen = REAL_LOOK()
    assert "could not tell" in session_seen.refusal(seen, "abort a task")


REAL_LOOK = session_seen.look   # before conftest's stand-in is put in for a test


def test_programs_above_reads_this_very_process():
    above = session_seen.programs_above(os.getpid())
    assert any("python" in part.lower() or "pytest" in part.lower() for part in above[0])
    assert len(above) > 1


# --- what an agent may not do --------------------------------------------

@pytest.fixture
def an_agents_session(monkeypatch):
    monkeypatch.setenv("RELAY_SESSION", "Some Agent")


def with_changed_tests(project):
    """Every review is in, and only the owner's word on the changed command is left."""
    project.start(risky="no").built()
    write_profile(project.tree, "python3 check.py && true", "test_report: reports/junit.xml\n")
    commit_all(project.tree, "another command")
    project.role("reviewer")
    project.role("reviewer")
    assert project.status["gate"]["accept_tests"]
    return project


def accept_tests(project, config) -> int:
    import gate_card
    status = project.status
    return commands.cmd_decide(T, "accept-tests", status["latest_step"]["step"], status["gate"]["kind"], None, None,
                               config, seen=gate_card.seen_digest(status))


def test_only_these_actions_are_refused_to_an_agent(project, config, an_agents_session, capsys):
    """Abort, close without proof, accept changed tests and accept a high:
    refused, and nothing is recorded. Approvals and a verified close are not."""
    with_changed_tests(project)
    before = project.everything()
    assert commands.cmd_abort(T, config, "Not needed.") == 1
    assert commands.cmd_override(T, "done", config, note="No time.", unverified=True) == 1
    assert accept_tests(project, config) == 1
    assert capsys.readouterr().out.count("looks like an agent's session (Some Agent)") == 3
    assert project.everything() == before


def test_an_agent_cannot_move_past_a_high(project, config, an_agents_session, capsys):
    project.start().built()
    project.report("changes_requested")
    before = project.everything()
    for to in ("tester", "security", "ops", "done"):
        assert commands.cmd_override(T, to, config, note="It is fine.") == 1
        assert project.everything() == before, to
    assert "accept a high finding" in capsys.readouterr().out
    project.next()
    assert project.phase == "builder"      # it can still go back for a fix


def test_the_arbiter_cannot_clear_a_high(project, config, an_agents_session):
    from tests.arbiter_fixtures import finish_arbiter
    project.start().built()
    for _ in range(2):
        project.role("reviewer", "changes_requested")
        project.built()
    project.role("reviewer", "changes_requested")
    assert project.phase == "arbiter"
    finish_arbiter(T, config, "move-on")
    project.next()
    assert (project.status["gate"]["state"], project.status["gate"]["kind"]) == (
        "waiting_on_owner", "arbiter_needs_owner")
    assert commands.cmd_override(T, "tester", config) == 1


def test_the_owner_can_accept_a_high_and_it_is_recorded(project, config):
    project.start(risky="no").built()
    project.report("changes_requested")
    assert commands.cmd_override(T, "done", config, note="Known, and accepted.") == 0
    assert project.row["status"] == "completed"
    (accepted,) = project.events(db.EVENT_HIGH_ACCEPTED)
    assert (accepted["phase"], accepted["payload"]["session"]["terminal"]) == ("reviewer", True)
    closed = project.events("release_decided")[-1]["payload"]
    assert [finding["severity"] for finding in closed["moved_past"]] == ["high"]


def test_an_agent_can_approve_and_close_with_proof(project, config, an_agents_session):
    project.start(risky="no").built()
    project.role("reviewer")
    assert project.row["status"] == "completed"
    assert project.status["task"]["verified"] is True
    assert project.status["close"]["session"]["agent"] == "Some Agent"


def test_a_refused_abort_writes_nothing(project, config, an_agents_session):
    project.start().built()
    before = project.everything()
    assert commands.cmd_abort(T, config, "A reason.") == 1
    assert project.everything() == before


def test_an_abort_keeps_its_reason(project, config):
    project.start().built()
    assert commands.cmd_abort(T, config, "The client dropped it.") == 0
    assert project.row["status"] == "abandoned"
    assert project.status["owner_notes"][-1]["note"] == "The client dropped it."


def test_the_record_says_what_was_seen(project, config):
    """Never "the owner did this": a record of a session is what was seen of it."""
    project.start(risky="no").built()
    project.role("reviewer")
    session = project.events("release_decided")[-1]["payload"]["session"]
    assert set(session) == {"agent", "seen_by", "terminal", "via", "cannot_tell"}
    assert "owner" not in json.dumps(session)
    assert session_seen.in_words(session) == "from a terminal, no agent seen"


def test_an_old_acceptance_with_no_session_counts_for_nothing(project, config):
    """An older Relay recorded who accepted changed tests as "you", whoever it was."""
    with_changed_tests(project)
    run = project.events("test_run")[-1]
    conn = settings.get_db_connection()
    conn.execute("INSERT INTO events (task_id, event_type, phase, step, payload, timestamp) VALUES (?,?,?,?,?,?)",
                 (T, "test_command_accepted", run["phase"], run["step"],
                  json.dumps({"command": run["payload"]["command"]}), "2026-01-01T00:00:00Z"))
    conn.commit()
    assert commands.cmd_override(T, "done", config) in (0, 1)
    if project.closed:   # the owner's override took the run anew, with his session
        assert project.events("test_command_accepted")[-1]["payload"]["session"]["agent"] is None


def test_an_agent_cannot_make_a_task_less_risky(project, config, an_agents_session, capsys):
    project.start(risky="yes").built()
    before = project.everything()
    assert commands.cmd_resize(T, config, "feature", "no", "Small after all.") == 1
    assert project.everything() == before
    assert "Only the owner can make a task less risky" in capsys.readouterr().out
    project.role("reviewer")
    assert project.phase == "tester"


def test_an_agent_can_make_a_task_more_risky(project, config, an_agents_session):
    project.start(risky="no").built()
    assert commands.cmd_resize(T, config, None, "yes", "It parses input.") == 0
    assert project.role("reviewer") == 0 and project.phase == "tester"


def test_a_note_cannot_make_a_task_less_risky(project, config, an_agents_session):
    project.start(risky="yes").built()
    assert commands.cmd_note(T, config, "---\nsize: fix\nrisky: no\nsizing: raise\n---") == 0
    project.role("reviewer")
    assert project.phase == "tester"


def test_editing_the_brief_cannot_make_a_task_less_risky(project, config):
    """A task that was imported has no recorded sizing, only its brief."""
    project.start(risky="yes").built()
    settings.get_db_connection().execute("DELETE FROM events WHERE event_type='sized'")
    brief = settings.TASKS_DIR / T / "brief.md"
    brief.write_text(brief.read_text().replace("risky: yes", "risky: no"))
    project.role("reviewer")
    assert (project.closed, project.phase) == (False, "tester")
