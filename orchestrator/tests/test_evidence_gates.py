"""A task closes as completed, or goes into Ops, only when Relay's own
tests passed on the commit it would close at."""

import pytest

import commands
import db
import settings
from tests.evidence_gate_fixtures import CLEAN, T, beside, no_role_started, project  # noqa: F401  (fixtures)
from tests.git_fixtures import commit_all, git, write_profile
from tests.report_fixtures import HEAD, row
from tests.walk_fixtures import config  # noqa: F401  (a fixture)


def with_check(project, report: str, exit_code: int = 0):
    """The project's test command writes this report and ends with this code."""
    (project.repo / "check.py").write_text(
        "from pathlib import Path\nPath('reports').mkdir(exist_ok=True)\n"
        f"Path('reports/junit.xml').write_text({report!r})\nraise SystemExit({exit_code})\n")
    commit_all(project.repo, "another check")
    return project


# --- what Relay's own run says ------------------------------------------

@pytest.mark.parametrize("risky", ["yes", "no"])
def test_a_task_with_no_profile_never_closes(project, config, risky):
    git(project.repo, "rm", "-q", ".relay/profile.yaml")
    git(project.repo, "commit", "-q", "-m", "no profile")
    project.start(risky=risky).built()
    for _ in range(4):
        phase = project.phase
        if phase in CLEAN and project.status["latest_step"]["verdict"] is None:
            project.report(CLEAN[phase])
        project.next()
    assert project.row["status"] == "in_progress"
    assert project.status["gate"]["state"] == "waiting_on_owner"
    assert project.phase == "builder"   # it stopped at the first run, before more roles were spent


def test_a_failure_in_the_report_beats_exit_zero(project):
    with_check(project, '<testsuite tests="4" failures="1" errors="0" skipped="0"/>').start(risky="no").built()
    assert project.phase == "builder" and project.steps.count("builder") == 2
    assert project.events("test_run")[-1]["payload"]["outcome"] == "failed"


def test_only_skipped_tests_is_not_a_pass(project):
    with_check(project, '<testsuite tests="4" failures="0" errors="0" skipped="4"/>').start(risky="no").built()
    assert project.events("test_run")[-1]["payload"]["outcome"] != "passed"
    assert "reviewer" not in project.steps


# --- the commit it closes at ---------------------------------------------

def test_a_commit_after_the_pass_is_tested_before_closing(project):
    project.start(risky="no").built()
    tested = project.head
    broken = project.commit("flag.txt", "bad\n")
    project.role("reviewer")
    assert project.row["status"] == "in_progress"
    assert project.runs() == [tested, broken]
    assert project.events("test_run")[-1]["payload"]["outcome"] == "failed"
    assert project.phase == "builder"


def test_a_passing_later_commit_closes_there(project):
    project.start(risky="no").built()
    later = project.commit()
    project.role("reviewer")
    assert (project.phase, project.closed) == ("reviewer", False)
    project.role("reviewer")
    assert project.row["status"] == "completed"
    assert project.runs()[-1] == later == project.step_commits()[-1][1]
    assert project.status["task"]["verified"] is True


def test_the_failing_run_is_what_the_builder_is_handed(project, capsys):
    project.start(risky="no").built()
    project.commit("flag.txt", "bad\n")
    capsys.readouterr()
    project.role("reviewer")
    said = capsys.readouterr().out
    assert "This step exists because that run did not pass." in said


# --- what a report says of itself -----------------------------------------

A_HIGH = "\n" + HEAD + row("high", "Anyone can read the file.")


def test_secure_beside_a_high_stops(project):
    project.start().built()
    project.role("reviewer")
    project.role("tester")
    project.role("security", "secure", A_HIGH)
    assert (project.closed, project.phase) == (False, "security")
    assert project.status["gate"]["state"] == "waiting_on_owner"
    assert "Anyone can read the file." in project.status["gate"]["reason"]


def test_secure_beside_a_high_stops_from_beside_the_reviewer(project, beside, config):
    project.start()
    beside(A_HIGH)
    while not project.closed and project.status["gate"]["state"] != "waiting_on_owner":
        if project.status["latest_step"]["verdict"] is None:
            project.report(CLEAN[project.phase])
        project.next()
    assert not project.closed
    assert "Anyone can read the file." in project.status["gate"]["reason"]


# --- no decision goes round it --------------------------------------------

def test_override_from_builder_to_done_names_the_missing_roles(project, config, capsys):
    project.start().built()
    before = project.everything()
    capsys.readouterr()
    assert commands.cmd_override(T, "done", config) == 1
    said = capsys.readouterr().out
    for role in ("Reviewer", "Tester", "Security"):
        assert f"the {role} has not reviewed commit" in said
    assert project.everything() == before


@pytest.mark.parametrize("to", ["done", "ops"])
def test_no_decision_closes_without_proof(project, config, capsys, no_role_started, to):
    """Every review is in, and then the tests break: an override is refused,
    names what is missing and saves nothing."""
    project.start(deploy="yes").built()
    for role in ("reviewer", "tester"):
        project.role(role)
    project.commit("flag.txt", "bad\n")
    project.report("secure")
    before, started = project.everything(), len(no_role_started)
    capsys.readouterr()
    assert commands.cmd_override(T, to, config) == 1
    assert "Relay has no passing test run of its own on commit" in capsys.readouterr().out
    assert project.everything() == before and len(no_role_started) == started


def in_ops(project):
    """The task is in Ops with its proof, and then a commit breaks the tests."""
    project.start(deploy="yes").built()
    for role in ("reviewer", "tester", "security"):
        project.role(role)
    assert project.phase == "ops"
    project.commit("flag.txt", "bad\n")
    return project


def test_send_back_does_not_reopen_ops(project, config, no_role_started):
    """An Ops report that needs work goes back to Ops only with proof."""
    in_ops(project).report("needs-manual-steps")
    project.next()
    before = project.steps.count("ops")
    started = no_role_started.count("ops")
    commands.cmd_send_back(T, config, note="Try again.")
    project.next()
    assert project.steps.count("ops") == before and no_role_started.count("ops") == started


def test_resume_does_not_reopen_ops(project, config, no_role_started):
    import resume
    in_ops(project)
    before, started = project.everything(), len(no_role_started)
    assert resume.cmd_resume(T, config, auto=False) == 1
    assert project.everything() == before and len(no_role_started) == started


def test_next_gets_the_proof_before_it_hands_out_an_open_ops_step(project, config):
    in_ops(project)
    project.next()
    assert project.events("test_run")[-1]["payload"]["outcome"] == "failed"
    assert project.phase == "builder"


# --- the tests a task changed ---------------------------------------------

def test_a_changed_test_command_needs_the_owner_before_a_close(project, config, capsys):
    """Changing how the repo is tested makes Relay's pass the branch's own
    word, so it closes nothing until the owner accepts that run."""
    project.start(risky="no").built()
    write_profile(project.tree, "python3 check.py && true", "test_report: reports/junit.xml\n")
    commit_all(project.tree, "another command")
    project.role("reviewer")
    project.role("reviewer")
    gate = project.status["gate"]
    assert (project.closed, gate["state"], gate["kind"]) == (False, "waiting_on_owner", "not_verified")
    assert gate["accept_tests"]["command"] == "python3 check.py && true"


@pytest.mark.parametrize("deploy", ["no", "yes"])
def test_a_commit_made_while_the_close_is_written_undoes_it(project, config, monkeypatch, no_role_started, deploy):
    """Someone commits after the ledger looked at the commit and before it
    writes the release down."""
    project.start(risky="no", deploy=deploy).built()
    real = db._require_proof

    def then_someone_commits(*args):
        real(*args)
        project.commit()
    monkeypatch.setattr(db, "_require_proof", then_someone_commits)
    project.report("approved")
    assert project.next() == 1
    assert project.events(db.EVENT_RELEASE_DECIDED) == []
    assert not project.closed and "ops" not in project.steps


def test_a_close_shows_the_commit_its_proof_names(project, config):
    project.start(risky="no").built().role("reviewer")
    proven = project.head
    settings.get_db_connection().execute("UPDATE events SET head_sha=? WHERE event_type='release_decided'", ("f" * 40,))
    assert project.status["close"]["commit"] == proven


@pytest.mark.parametrize("most", [0, 1])
def test_the_retry_limit_never_stops_a_first_review(project, config, most):
    config["max_retries"] = most
    project.start(risky="yes").built().role("reviewer")
    assert project.phase == "tester"
    project.role("tester")
    assert project.phase == "security"
    project.role("security")
    assert project.closed


def test_the_retry_limit_of_none_stops_the_first_repeat(project, config):
    config["max_retries"] = 0
    project.start(risky="yes").built().role("reviewer")
    project.role("tester", commit=True)
    assert project.status["gate"]["state"] == "waiting_on_owner"
    assert project.steps.count("reviewer") == 1


@pytest.mark.parametrize("stopped_after_the_verdict", [False, True])
@pytest.mark.parametrize("to", ["done", "ops"])
def test_an_override_applies_the_raise_in_the_report_it_moves_past(project, config, capsys, no_role_started, to,
                                                                  stopped_after_the_verdict):
    """The Reviewer approves and calls the task risky. `relay next` has not
    read that yet, or was stopped once it had recorded the verdict."""
    project.start(risky="no", deploy="yes").built()
    path = project.report("approved", extra="sizing: raise\nrisky: yes\nsizing_reason: It changes who may sign in.\n")
    if stopped_after_the_verdict:
        db.get_latest_step(settings.get_db_connection(), T, path.parent)
    before, started = project.everything(), len(no_role_started)
    capsys.readouterr()
    assert commands.cmd_override(T, to, config) == 1
    said = capsys.readouterr().out
    assert "the Tester has not reviewed commit" in said and "the Security has not reviewed commit" in said
    assert project.everything() == before and len(no_role_started) == started


def test_an_override_to_a_role_records_the_raise(project, config, no_role_started):
    project.start(risky="no").built()
    project.report("approved", extra="sizing: raise\nrisky: yes\nsizing_reason: It changes who may sign in.\n")
    assert commands.cmd_override(T, "tester", config) == 0
    assert commands.cmd_override(T, "security", config) == 0    # asked again, recorded once
    assert [event["payload"]["risky"] for event in project.events("sized")] == [False, True]


def test_an_override_does_not_close_on_a_run_under_the_bases_old_rules(project, config, capsys):
    """The base gains a rule after the run. The run no longer stands for the
    base as it is now, so the close is refused and no decision is recorded."""
    project.start(risky="no").built()
    project.report("approved")
    write_profile(project.repo, "python3 check.py", "test_report: reports/junit.xml\ntest_harness: [check.py]\n")
    moved_to = commit_all(project.repo, "the base adds a rule")
    before = project.row, len(project.steps), [event for event in project.events("approval")]
    capsys.readouterr()
    assert commands.cmd_override(T, "done", config) == 1
    assert "Relay has no passing test run of its own on commit" in capsys.readouterr().out
    assert (project.row, len(project.steps), project.events("approval")) == before
    assert project.events("verdict_recorded")[-1]["phase"] != "reviewer"
    assert project.events("base_confirmed")[-1]["payload"]["commit"] == moved_to


def test_a_base_that_cannot_be_checked_stops_only_a_verified_close(project, config, capsys):
    project.start(risky="no").built()
    project.report("approved")
    git(project.repo, "commit", "-q", "--amend", "-m", "the base is rewritten")
    before = project.everything()
    capsys.readouterr()
    assert commands.cmd_override(T, "done", config) == 1
    said = capsys.readouterr().out
    assert "the base was rewritten" in said and "--unverified" in said
    assert project.everything() == before
    assert commands.cmd_override(T, "done", config, note="It can wait.", unverified=True) == 0
    assert project.status["task"]["status"] == "closed_unverified"
