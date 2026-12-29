"""What an upgrade does to a ledger an older Relay wrote: it moves no task,
trusts no old run or old report for a close, and gets the proof for an Ops
step that was opened without it."""

import json

import pytest

import commands
import recorded_runs
import settings
from tests.evidence_gate_fixtures import T, no_role_started, project  # noqa: F401  (fixtures)
from tests.git_fixtures import git
from tests.walk_fixtures import config  # noqa: F401  (a fixture)


def as_an_older_relay_left_it(*, open_ops: int | None = None, status: str | None = None) -> None:
    """Take out of the ledger what an older Relay did not write: the counts'
    source in a run, and the event of a close. `open_ops` adds the Ops step
    it would have opened; `status` closes the task as it did."""
    conn = settings.get_db_connection()
    for event_id, payload in conn.execute("SELECT id, payload FROM events WHERE event_type='test_run'").fetchall():
        kept = {name: value for name, value in json.loads(payload).items() if name not in ("counts_source", "rules")}
        _rewrite(conn, "UPDATE events SET payload=? WHERE id=?", (json.dumps(kept), event_id))
    if open_ops is not None:
        conn.execute("INSERT INTO steps (task_id, step, phase, artifact_filename, created_at) VALUES (?,?,?,?,?)",
                     (T, open_ops, "ops", f"{open_ops:02d}-ops.md", "2026-12-01T00:00:00Z"))
        conn.execute("UPDATE tasks SET current_phase='ops', next_step=? WHERE task_id=?", (open_ops + 1, T))
    if status:
        conn.execute("UPDATE tasks SET status=? WHERE task_id=?", (status, T))
    conn.commit()


def _rewrite(conn, statement, values) -> None:
    """Events are never changed; a test that plays the past has to."""
    triggers = conn.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger' AND tbl_name='events'").fetchall()
    for name, _ in triggers:
        conn.execute(f"DROP TRIGGER {name}")
    conn.execute(statement, values)
    for _, sql in triggers:
        conn.execute(sql)


def everyone_has_reviewed(project, deploy="no"):
    project.start(risky="no", deploy=deploy).built()
    project.report("approved")
    return project


def test_upgrade_moves_nothing(project, config):
    everyone_has_reviewed(project)
    as_an_older_relay_left_it()
    before = project.everything()
    for look in (lambda: commands.cmd_status(T, config), lambda: commands.cmd_list(config),
                 lambda: commands.cmd_waiting(config), lambda: commands.cmd_card(T, config)):
        look()
    assert project.everything() == before


def test_an_older_pass_is_run_once_more(project):
    everyone_has_reviewed(project)
    as_an_older_relay_left_it()
    assert len(project.runs()) == 1
    project.next()
    assert project.runs() == [project.head, project.head]
    assert project.row["status"] == "completed" and project.status["task"]["verified"] is True


def test_running_a_step_again_keeps_the_log_of_its_earlier_run(project, config):
    """The Builder's step waited for the owner when Relay was upgraded: its
    run is made again for the same step."""
    project.start(risky="no").built()
    folder = settings.TASKS_DIR / T
    first = project.events("test_run")[0]["payload"]["log"]
    (folder / first).write_text("what the first run printed\n")
    as_an_older_relay_left_it()
    state = {**project.state(), "base_commit": git(project.repo, "rev-parse", "main")}
    recorded_runs.ensure_test_run(T, state, "builder", "ready-for-review", 1, config)
    logs = [event["payload"]["log"] for event in project.events("test_run")]
    assert len(logs) == 2 and logs[0] != logs[1]
    assert (folder / first).read_text() == "what the first run printed\n" and (folder / logs[1]).is_file()


def test_an_older_pass_whose_tests_fail_now_does_not_close(project):
    project.start(risky="no").built()
    project.commit("flag.txt", "bad\n")
    project.report("approved")
    as_an_older_relay_left_it()
    project.next()
    assert not project.closed and project.phase == "builder"


def test_an_ops_step_opened_without_proof_gets_it_first(project, config, no_role_started):
    everyone_has_reviewed(project, deploy="yes")
    conn = settings.get_db_connection()
    conn.execute("UPDATE steps SET verdict='approved' WHERE task_id=? AND step=2", (T,))
    conn.commit()
    as_an_older_relay_left_it(open_ops=3)
    import resume
    assert resume.cmd_resume(T, config, auto=False) == 1
    assert no_role_started.count("ops") == 0, "Ops started before there was proof"
    runs = len(project.runs())
    project.next()
    assert len(project.runs()) == runs + 1
    assert project.steps.count("ops") >= 1 and project.phase == "ops"
    assert no_role_started.count("ops") == 1
    assert project.events("release_decided")[-1]["payload"]["decision"] == "ops"


def test_an_ops_step_opened_before_a_review_waits_for_it(project, config, no_role_started):
    """The commit moved after the Reviewer: the review comes first, and
    then a new Ops step."""
    everyone_has_reviewed(project, deploy="yes")
    conn = settings.get_db_connection()
    conn.execute("UPDATE steps SET verdict='approved' WHERE task_id=? AND step=2", (T,))
    conn.commit()
    project.commit()
    as_an_older_relay_left_it(open_ops=3)
    project.next()
    assert project.phase == "reviewer" and no_role_started.count("ops") == 0
    project.role("reviewer")
    assert project.phase == "ops" and no_role_started.count("ops") == 1


@pytest.mark.parametrize("when", ["before the upgrade", "by an older Relay after it"])
def test_a_close_with_no_record_reads_unknown(project, config, capsys, when):
    everyone_has_reviewed(project)
    if when == "before the upgrade":
        as_an_older_relay_left_it(status="completed")
    else:
        as_an_older_relay_left_it()
        project.status                                  # this Relay has read it
        as_an_older_relay_left_it(status="completed")
    task = project.status["task"]
    assert (task["status"], task["verified"]) == ("completed", None)
    capsys.readouterr()
    commands.cmd_status(T, config)
    assert "verification unknown" in capsys.readouterr().out
