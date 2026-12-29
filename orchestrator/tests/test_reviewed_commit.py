"""Every review a close needs judged the very commit that closes. A role
that saw another commit runs again; nobody runs again for nothing."""

import commands
import parallel_gates
from tests.evidence_gate_fixtures import T, beside, project  # noqa: F401  (fixtures)
from tests.git_fixtures import commit_all, git
from tests.report_fixtures import HEAD, row
from tests.walk_fixtures import config  # noqa: F401  (a fixture)


def test_no_new_commit_means_no_repeat(project):
    project.start().built()
    for role in ("reviewer", "tester", "security"):
        project.role(role)
    assert project.row["status"] == "completed"
    assert project.steps[-4:] == ["builder", "reviewer", "tester", "security"]


def test_a_tester_commit_brings_back_only_the_missing_roles(project):
    project.start().built()
    first = project.head
    project.role("reviewer")
    project.role("tester", commit=True)
    second = project.head
    assert (project.closed, project.phase) == (False, "reviewer"), "the Reviewer never saw the Tester's commit"
    project.role("reviewer")
    project.role("security")
    assert project.row["status"] == "completed"
    assert project.step_commits()[-4:] == [("reviewer", first), ("tester", first), ("reviewer", second),
                                           ("security", second)]
    assert project.runs() == [first, second]


def test_the_same_with_security_beside_the_reviewer(project, beside):
    project.start()
    beside()
    first = project.head
    project.next()                      # the Reviewer's pass; Security's report is the next step
    project.role("tester", commit=True)
    second = project.head
    again = []
    while not project.closed and len(again) < 4:
        again.append(project.phase)
        project.role(project.phase)
    assert sorted(again) == ["reviewer", "security"]
    assert project.row["status"] == "completed"
    assert {commit for phase, commit in project.step_commits()[-2:]} == {second} != {first}


def test_a_commit_during_or_after_the_reviews_repeats_them(project):
    project.start(risky="no").built()
    project.commit()                    # someone commits while the Reviewer works
    project.role("reviewer")
    assert (project.closed, project.phase) == (False, "reviewer")
    git(project.repo, "commit", "-q", "--allow-empty", "-m", "main moves")
    git(project.tree, "merge", "-q", "--no-edit", "-m", "merge main", "main")
    project.role("reviewer")
    assert (project.closed, project.phase) == (False, "reviewer")
    project.role("reviewer")
    assert project.row["status"] == "completed"


def test_main_moving_alone_repeats_nothing(project):
    project.start(risky="no").built()
    git(project.repo, "commit", "-q", "--allow-empty", "-m", "main moves")
    project.role("reviewer")
    assert project.row["status"] == "completed" and project.steps.count("reviewer") == 1


def test_a_later_bad_report_cancels_an_earlier_pass(project, config):
    project.start(deploy="yes").built()
    for role in ("reviewer", "tester", "security"):
        project.role(role)
    assert project.phase == "ops"
    assert commands.cmd_override(T, "tester", config) == 0     # asked again on the same commit
    project.role("tester", "fail")
    assert commands.cmd_override(T, "reviewer", config) == 0
    project.role("reviewer")
    assert not project.closed and project.phase != "ops", "the Tester's latest report on this commit is a fail"
    for _ in range(4):                    # the roles still missing, each once, and never round and round
        if project.phase in ("reviewer", "tester", "security"):
            project.role(project.phase)
    assert project.steps.count("tester") == 3 and project.phase == "ops"


def test_repeats_stop_across_separate_runs(project, config):
    """A commit lands under every review: Relay asks again up to the limit
    and then stops for the owner, however many commands that took."""
    project.start(risky="no").built()
    asked = 0
    while project.status["gate"]["state"] != "waiting_on_owner" and asked < 12:
        project.role("reviewer", commit=True)
        asked += 1
    assert asked == config["max_retries"] + 1
    assert project.status["gate"]["state"] == "waiting_on_owner" and not project.closed


def test_a_high_that_was_not_fixed_by_a_commit_is_looked_at_again(project):
    """The Builder answers Security's high in words only. Security has judged
    this commit, and has to say what it makes of the answer."""
    project.start().built()
    for role, verdict in (("reviewer", "approved"), ("tester", "pass"), ("security", "critical-findings")):
        project.role(role, verdict)
    assert project.phase == "builder"
    project.report("ready-for-review")
    project.next()
    project.role("reviewer")
    assert (project.closed, project.phase) == (False, "security")


def test_a_report_about_another_commit_is_not_taken(project):
    project.start(risky="no").built()
    project.report("approved", extra="commit: 0123456789abcdef0123456789abcdef01234567\n")
    project.next()
    assert not project.closed
    assert project.status["gate"]["state"] == "waiting_on_owner"
    assert "0123456789ab" in project.status["gate"]["reason"]


def test_security_from_beside_judged_only_the_commit_it_ran_on(project, beside, monkeypatch):
    """The commit moves after Relay chose the report and before it became a
    step: it is about the commit its run recorded, so Security runs again."""
    project.start(deploy="yes")
    beside()
    judged = project.head
    adopt = parallel_gates.adopt

    def moved_first(*args, **kwargs):
        project.commit()
        return adopt(*args, **kwargs)
    monkeypatch.setattr(parallel_gates, "adopt", moved_first)
    project.next()                      # the Reviewer passes, and Security's report is taken up
    moved = project.head
    assert moved != judged and "security" in project.steps
    fresh = 0
    for _ in range(6):
        if project.phase == "ops" or project.closed:
            break
        fresh += project.phase == "security"
        project.role(project.phase)
    assert project.phase == "ops"
    assert fresh == 1, "nobody looked at the new commit for Security"
    (security,) = [review for review in project.events("release_decided")[-1]["payload"]["reviews"]
                   if review["phase"] == "security"]
    assert security["commit"] == moved


def test_a_warning_is_still_an_agents_to_accept(project):
    """Only a high waits for the owner: the Arbiter may pass a medium on."""
    from tests.arbiter_fixtures import finish_arbiter
    project.start().built()
    project.role("reviewer", "approved_with_warnings", "\n" + HEAD + row("medium", "A slow loop."))
    assert project.phase == "arbiter"
    finish_arbiter(T, project.config, "move-on")
    project.next()
    assert project.phase == "tester"
