"""The owner closes a task without proof. It is there whatever is broken,
it closes only, and no view shows it as completed or as an aborted task."""

import csv
import io
import json
import shutil

import pytest

import audit
import commands
import dashboard_view
import db
import read_api
import run_state
import settings
from tests.evidence_gate_fixtures import T, no_role_started, project  # noqa: F401  (fixtures)
from tests.walk_fixtures import config, files_config  # noqa: F401  (fixtures)

WHY = "The deadline moved, and the login can wait."


def close(config, note=WHY, phase="done") -> int:
    return commands.cmd_override(T, phase, config, note=note, unverified=True)


@pytest.fixture
def in_work(project):
    return project.start(deploy="yes").built()


# --- it is always there for the owner ---------------------------------------

@pytest.mark.parametrize("broken", ["nothing", "no checkout", "no git", "a stale approval", "uncommitted work",
                                    "paused"])
def test_the_owner_can_always_close_unverified(in_work, config, monkeypatch, broken):
    if broken == "no checkout":
        shutil.rmtree(in_work.tree)
    elif broken == "no git":
        monkeypatch.setenv("PATH", "/nowhere")
    elif broken == "a stale approval":
        monkeypatch.setenv("RELAY_ACTOR", "Test Owner")   # a build machine has no Git identity
        assert audit.approve(settings.get_db_connection(), T) is None
        in_work.commit()
    elif broken == "uncommitted work":
        (in_work.tree / "left.txt").write_text("not committed\n")
    elif broken == "paused":
        settings.get_db_connection().execute("UPDATE tasks SET status='blocked' WHERE task_id=?", (T,))
        settings.get_db_connection().commit()
    assert close(config) == 0
    assert in_work.row["status"] == "abandoned"
    (event,) = in_work.events("release_decided")
    assert event["payload"]["decision"] == "closed_unverified"
    assert event["payload"]["reason"] == WHY and event["payload"]["missing"]
    assert in_work.events("approval") == [] or broken == "a stale approval"


def test_it_works_on_the_files_backend(project, files_config):
    project.config = files_config
    project.start()
    assert close(files_config) == 0
    state = run_state.load_run_state(T, files_config)
    assert state["status"] == "abandoned" and state["closed_unverified"]["reason"] == WHY
    status = read_api.status_payload(T, files_config)["task"]
    assert (status["status"], status["verified"]) == ("closed_unverified", False)


@pytest.mark.parametrize("phase", ["designer", "architect", "builder", "reviewer", "tester", "security", "ops"])
def test_it_only_closes(in_work, config, no_role_started, phase):
    before = in_work.everything()
    assert close(config, phase=phase) == 1
    assert in_work.everything() == before and no_role_started == []


@pytest.mark.parametrize("note", [None, "", "   "])
def test_it_needs_a_reason(in_work, config, note):
    before = in_work.everything()
    assert close(config, note=note) == 1
    assert in_work.everything() == before


@pytest.mark.parametrize("to", ["designer", "builder", "ops", "done"])
def test_it_cannot_be_reopened(in_work, config, no_role_started, to):
    close(config)
    before = in_work.everything()
    commands.cmd_override(T, to, config)
    commands.cmd_next(T, False, config)
    commands.cmd_send_back(T, config)
    assert close(config) == 1
    assert commands.cmd_abort(T, config) in (0, 1)
    assert in_work.everything() == before and no_role_started == []


def test_the_ledger_itself_keeps_it_closed(in_work, config):
    """Whatever program writes, today's or an old one: a hand-written
    UPDATE is refused too. Another aborted task is not covered."""
    import sqlite3
    close(config)
    conn = settings.get_db_connection()
    with pytest.raises(sqlite3.IntegrityError, match="closed without proof"):
        conn.execute("UPDATE tasks SET status='completed' WHERE task_id=?", (T,))
    conn.rollback()
    db.create_task(conn, "other", created="2026-12-29T00:00:00Z")
    conn.execute("UPDATE tasks SET status='abandoned' WHERE task_id='other'")
    conn.execute("UPDATE tasks SET status='in_progress' WHERE task_id='other'")
    conn.rollback()


def test_a_decision_from_the_card_closes_it_too(in_work, config):
    import gate_card
    in_work.report("approved", "\n## Notes\n\nNo findings section.\n")
    in_work.next()
    status = in_work.status
    assert "close-unverified" in [choice.name for choice in gate_card.choices(status)]
    assert commands.cmd_decide(T, "close-unverified", status["latest_step"]["step"], status["gate"]["kind"], None,
                               WHY, config, seen=gate_card.seen_digest(status)) == 0
    assert in_work.status["task"]["status"] == "closed_unverified"


# --- every reader ------------------------------------------------------------

def closed_each_way(project, config, how):
    project.start().built()
    if how == "unverified":
        assert close(config) == 0
    else:
        assert commands.cmd_abort(T, config, "Not needed.") == 0


def printed(capsys, call, *args) -> str:
    capsys.readouterr()
    call(*args)
    return capsys.readouterr().out


@pytest.mark.parametrize("how", ["unverified", "aborted"])
def test_every_view_tells_the_two_apart(project, config, capsys, how):
    closed_each_way(project, config, how)
    unverified = how == "unverified"
    for view, args in ((commands.cmd_status, (T, config)), (commands.cmd_list, (config,)),
                       (commands.cmd_card, (T, config)), (commands.cmd_gate_check, (T, config))):
        shown = printed(capsys, view, *args).lower()
        assert ("not verified" in shown) is unverified, (view.__name__, shown)
        assert "completed" not in shown and "done:" not in shown, (view.__name__, shown)
    assert (WHY in printed(capsys, commands.cmd_status, T, config)) is unverified
    assert (WHY in " ".join(printed(capsys, commands.cmd_card, T, config).split())) is unverified
    assert T not in printed(capsys, commands.cmd_waiting, config)

    status = read_api.status_payload(T, config)
    assert status["task"]["status"] == ("closed_unverified" if unverified else "abandoned")
    assert status["task"]["verified"] is (False if unverified else None)
    assert (status["close"]["reason"] == WHY) is unverified

    page = dashboard_view.task(T, config)
    assert (page["close"]["words"], page["close"]["reason"]) == (
        ("closed, not verified", WHY) if unverified else ("abandoned", None))
    (row,) = dashboard_view.overview(config)["tasks"]
    assert (row["state"] == "not_verified") is unverified and row["state"] != "done"

    # What any Relay reads stays as it was: the run.yaml and the ledger's own status.
    assert run_state.load_run_state(T, config)["status"] == project.row["status"] == "abandoned"
    assert "status: abandoned" in (settings.TASKS_DIR / T / "run.yaml").read_text()


def audited(monkeypatch, config, capsys, *arguments) -> str:
    monkeypatch.setattr(settings, "load_config", lambda: config)
    capsys.readouterr()
    assert audit.run(["audit", *arguments]) == 0
    return capsys.readouterr().out


@pytest.mark.parametrize("how", ["unverified", "aborted"])
def test_the_audit_and_the_receipt_tell_them_apart(project, config, capsys, monkeypatch, tmp_path, how):
    closed_each_way(project, config, how)
    unverified = how == "unverified"
    expected = "closed, not verified" if unverified else "abandoned"
    (as_json,) = json.loads(audited(monkeypatch, config, capsys, "--format", "json"))
    (as_csv,) = csv.DictReader(io.StringIO(audited(monkeypatch, config, capsys, "--format", "csv")))
    assert as_json["closed_as"] == as_csv["closed_as"] == expected
    assert (as_json["close_reason"] or "") == as_csv["close_reason"] == (WHY if unverified else "")
    assert ("closed, not verified" in audited(monkeypatch, config, capsys)) is unverified
    for form in ("table", "json", "csv"):
        listed = audited(monkeypatch, config, capsys, "--exceptions", "--format", form)
        assert ("closed_unverified" in listed and WHY in listed) is unverified, form

    folder = tmp_path / "receipt"
    assert audit.run(["receipt", T, "--output-dir", str(folder)]) == 0
    data = json.loads((folder / "receipt.json").read_text())
    assert data["status"] == ("closed_unverified" if unverified else "abandoned")
    text = (folder / "receipt.md").read_text()
    assert (f"- status: {expected}" in text) and (WHY.split(",")[0] in text) is unverified


def test_a_verified_close_says_what_it_rests_on(project, config, capsys):
    project.start(risky="no").built()
    project.role("reviewer")
    shown = printed(capsys, commands.cmd_status, T, config)
    assert f"Verified on commit {project.head[:12]}" in shown
    status = project.status
    assert (status["task"]["status"], status["task"]["verified"]) == ("completed", True)
    assert status["close"]["commit"] == project.head


def test_an_old_event_never_certifies_a_later_close(project, config, capsys):
    """Closed with proof, reopened, and closed again by a program that
    records none: the first close's event says nothing about the second."""
    project.start(risky="no").built()
    project.role("reviewer")
    assert project.status["task"]["verified"] is True
    assert commands.cmd_override(T, "builder", config, note="One more thing.") == 0
    conn = settings.get_db_connection()
    conn.execute("UPDATE tasks SET status='completed' WHERE task_id=?", (T,))   # as an older Relay closes it
    conn.execute("INSERT INTO events (task_id, event_type, phase, payload, timestamp) VALUES (?,?,?,?,?)",
                 (T, "state_saved", "builder", json.dumps({"status": ["in_progress", "completed"]}),
                  "2026-12-30T00:00:00Z"))
    conn.commit()
    assert project.status["task"]["verified"] is None
    assert "verification unknown" in printed(capsys, commands.cmd_status, T, config)


# --- it leaves no release to act on ----------------------------------------

def test_nothing_is_released_from_it(in_work, config, monkeypatch, capsys):
    close(config)
    monkeypatch.setattr(settings, "load_config", lambda: config)
    commit = in_work.head
    before = in_work.everything()
    for action in (["approve", T], ["deploy", T, "--deployed-sha", commit],
                   ["finalize", T, "--pr-number", "1", "--pr-url", "https://example.com/1", "--merge-sha", commit]):
        assert audit.run(action) == 1, action
        assert "closed, not verified" in capsys.readouterr().err
    assert in_work.everything() == before
