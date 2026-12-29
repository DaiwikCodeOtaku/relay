"""The door at the moment of the close: what changes while a task closes
stops it, and a proof is for one move at one commit (door.py, db.py)."""

import pytest

import audit
import commands
import db
import door
import evidence
import gate_card
import run_state
import settings
from tests.evidence_gate_fixtures import T, project  # noqa: F401  (a fixture)
from tests.git_fixtures import commit_all, write_profile
from tests.walk_fixtures import config  # noqa: F401  (a fixture)


@pytest.fixture
def ready(project):
    """Everything a close needs is there; the Reviewer has reported and
    nothing has read it yet."""
    project.start(risky="no").built()
    project.report("approved")
    return project


@pytest.mark.parametrize("change", ["commit", "edited file", "git failure"])
def test_a_change_during_the_close_stops_it(ready, config, monkeypatch, change):
    """It happens after Relay looked and before the ledger saves."""
    real_proof = door.proof

    def then_it_changes(*args, **kwargs):
        proof = real_proof(*args, **kwargs)
        if change == "commit":
            ready.commit()
        elif change == "edited file":
            (ready.tree / "work.txt").write_text("edited, not committed\n")
        else:
            monkeypatch.setenv("PATH", "/nowhere")
        return proof
    monkeypatch.setattr(door, "proof", then_it_changes)
    ready.next()
    assert ready.row["status"] == "in_progress"
    assert ready.events("release_decided") == []


def test_another_git_folder_in_the_environment_changes_nothing(ready, monkeypatch, tmp_path):
    """GIT_DIR and its like point git at another repository. Relay asks
    about the task's own checkout whatever they say."""
    from tests.git_fixtures import git
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-q", "-b", "main")
    (other / "a").write_text("a\n")
    commit_all(other, "other")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    (ready.tree / "left.txt").write_text("not committed\n")
    ready.next()
    assert not ready.closed and "left.txt" in ready.status["gate"]["reason"]


def test_no_second_run_on_the_same_commit(project):
    project.start(risky="no").built()
    project.role("reviewer")
    assert project.row["status"] == "completed" and project.runs() == [project.head]


@pytest.mark.parametrize("left", ["untracked", "changed"])
def test_uncommitted_work_never_closes(ready, left):
    (ready.tree / ("new.txt" if left == "untracked" else "work.txt")).write_text("left\n")
    for _ in range(2):
        ready.next()
        assert not ready.closed
    assert "uncommitted" in ready.status["gate"]["reason"]


# --- the ledger asks for itself ----------------------------------------------

def save_as_completed(project, config, proof):
    state = project.state()
    state["status"] = "completed"
    run_state.save_run_state(T, state, config, proof=proof)


def real_proof(project, config, decision=door.COMPLETED):
    state = project.state()
    look = door.look(T, state, config, phase="reviewer", step=project.status["latest_step"]["step"],
                     verdict="approved")
    return door.proof(look, decision, how="test")


@pytest.mark.parametrize("what", ["none", "a word", "for Ops", "another run", "another commit"])
def test_the_ledger_refuses_a_close_whose_proof_is_not_for_it(ready, config, what):
    good = real_proof(ready, config)
    proof = {"none": None, "a word": "proven", "for Ops": good._replace(decision=door.OPS),
             "another run": good._replace(run_event=good.run_event + 1),
             "another commit": good._replace(commit="0" * 40)}[what]
    with pytest.raises(db.NotProven):
        save_as_completed(ready, config, proof)
    assert ready.row["status"] == "in_progress" and ready.events("release_decided") == []


def test_the_ledger_takes_the_real_one(ready, config):
    save_as_completed(ready, config, real_proof(ready, config))
    assert ready.row["status"] == "completed"


def test_the_ledger_refuses_an_ops_step_without_proof(ready, config):
    before = ready.everything()
    with pytest.raises(db.NotProven):
        db.record_dispatch(settings.get_db_connection(), T, phase="ops", step=9, artifact_filename="09-ops.md",
                           created_at="2026-12-29T00:00:00Z")
    with pytest.raises(db.NotProven):
        db.record_step_resumed(settings.get_db_connection(), T, phase="ops", step=2, auto=False)
    state = ready.state()
    state["current_phase"] = "ops"
    with pytest.raises(db.NotProven):
        run_state.save_run_state(T, state, config)
    assert ready.everything() == before


# --- one decision, all of it or none ------------------------------------------

def test_a_moved_commit_undoes_the_whole_decision(project, config, monkeypatch):
    """approve-commit saves a sign-off, the note and the move together. HEAD
    moves after the first check: none of the three is left."""
    monkeypatch.setenv("RELAY_ACTOR", "Test Owner")   # a build machine has no Git identity
    project.start(risky="no").built()
    assert audit.approve(settings.get_db_connection(), T) is None
    project.commit()
    project.role("reviewer")
    project.role("reviewer")
    status = project.status
    assert status["gate"]["kind"] == "approval_outdated"
    before, real_next = project.everything(), commands.cmd_next

    def decide() -> int:
        return commands.cmd_decide(T, "approve-commit", status["latest_step"]["step"], status["gate"]["kind"], None,
                                   "Looks right.", config, seen=gate_card.seen_digest(status))

    def someone_commits_first(*args, **kwargs):
        project.commit()
        return real_next(*args, **kwargs)
    monkeypatch.setattr(commands, "cmd_next", someone_commits_first)
    assert decide() == 1
    assert project.everything() == before

    monkeypatch.setattr(commands, "cmd_next", real_next)
    from tests.git_fixtures import git
    git(project.tree, "reset", "-q", "--hard", "HEAD~1")
    assert decide() == 0
    assert project.row["status"] == "completed" and project.status["owner_notes"][-1]["note"] == "Looks right."


def test_an_interrupted_run_can_be_repeated_once_asked(ready, config, monkeypatch):
    """A run Relay could not make is not made again by itself; `relay next`
    asks for one more."""
    ready.commit()
    ready.next()                        # the tests, and the Reviewer again
    write_profile(ready.repo, "python3 check.py", "test_report: reports/junit.xml\ntest_harness: [flag.txt]\n")
    commit_all(ready.repo, "main now lists its harness")   # so the run no longer stands
    ready.report("approved")
    calls = []

    def cannot(*args, **kwargs):
        calls.append(1)
        return evidence.not_run("Relay could not start the tests.", commit=ready.head)
    real = evidence.run_tests
    monkeypatch.setattr(evidence, "run_tests", cannot)
    ready.next()
    assert len(calls) == 1 and not ready.closed
    for _ in range(3):   # looking at it makes no run
        assert ready.status["gate"]["state"] == "waiting_on_owner"
    assert commands.cmd_override(T, "done", config) == 1
    assert len(calls) == 1
    monkeypatch.setattr(evidence, "run_tests", real)
    ready.next()
    assert ready.runs()[-1] == ready.head
    assert ready.events("test_run")[-1]["payload"]["outcome"] == "passed"
