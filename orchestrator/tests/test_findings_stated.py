"""A review says what it found: "None." or a table Relay can read, and
nothing beside it that the table leaves out. Any other report is not a
clean one, whichever role wrote it and whatever its verdict."""

import pytest

import commands
from tests.evidence_gate_fixtures import CLEAN, T, beside, project  # noqa: F401  (fixtures)
from tests.report_fixtures import HEAD, row
from tests.walk_fixtures import config  # noqa: F401  (a fixture)

TITLE = "\n## Rated findings\n\n"
NOT_STATED = {
    "missing": "\n## What I read\n\nThe diff.\n",
    "empty": TITLE,
    "two sections": TITLE + "None.\n" + TITLE + "None.\n",
    "a severity nobody defined": "\n" + HEAD + row("severe", "The input is not checked."),
    "None. above a finding": TITLE + "None.\n\n" + HEAD.split("\n\n", 1)[1] + row("low", "A typo."),
    "words instead": TITLE + "Nothing worth a row, though the login can be skipped.\n",
    "a finding in words under the rows": "\n" + HEAD + row("low", "A typo.") + "\nAlso: the login can be skipped.\n",
    "cut short": "\n" + HEAD + "| 1 | high | introd",
}
STATED = {"None.": TITLE + "None.\n", "a readable table": "\n" + HEAD + row("low", "A typo.")}


def stopped_at(project, phase):
    gate = project.status["gate"]
    return (project.closed, project.phase, gate["state"]) == (False, phase, "waiting_on_owner")


def walk_to(project, role):
    project.start().built()
    for phase in ("reviewer", "tester", "security"):
        if phase == role:
            return project
        project.role(phase)


@pytest.mark.parametrize("section", NOT_STATED.values(), ids=NOT_STATED)
def test_security_must_state_its_findings(project, section):
    walk_to(project, "security").role("security", "secure", section)
    assert stopped_at(project, "security")
    assert project.status["gate"]["kind"] == "report_unclear"


@pytest.mark.parametrize("section", NOT_STATED.values(), ids=NOT_STATED)
def test_security_must_state_them_from_beside_the_reviewer_too(project, beside, section):
    project.start()
    beside(section)
    for _ in range(6):
        if project.closed or project.status["gate"]["state"] == "waiting_on_owner":
            break
        if project.status["latest_step"]["verdict"] is None:
            project.report(CLEAN[project.phase])
        project.next()
    assert not project.closed
    assert project.status["gate"]["state"] == "waiting_on_owner"


@pytest.mark.parametrize("role", ["reviewer", "tester"])
@pytest.mark.parametrize("section", NOT_STATED.values(), ids=NOT_STATED)
def test_the_reviewer_and_tester_must_too(project, role, section):
    walk_to(project, role).role(role, None, section)
    assert stopped_at(project, role)


@pytest.mark.parametrize("role", ["reviewer", "tester", "security"])
@pytest.mark.parametrize("section", STATED.values(), ids=STATED)
def test_a_report_that_says_what_it_found_goes_on(project, role, section):
    walk_to(project, role).role(role, None, section)
    assert not stopped_at(project, role)


def test_a_warning_with_nothing_listed_is_not_taken(project):
    walk_to(project, "reviewer").role("reviewer", "approved_with_warnings", TITLE + "None.\n")
    assert stopped_at(project, "reviewer")


def test_a_corrected_report_goes_on(project):
    walk_to(project, "reviewer").role("reviewer", None, NOT_STATED["missing"])
    assert stopped_at(project, "reviewer")
    project.report("approved")
    project.next()
    assert project.phase == "tester"


@pytest.mark.parametrize("role", ["reviewer", "tester", "security"])
def test_a_high_outside_the_section_beats_none(project, role):
    walk_to(project, role).role(role, None, TITLE + "None.\n\n## Findings\n\n" + HEAD.split("\n\n", 1)[1]
                                + row("high", "Anyone can log in."))
    assert stopped_at(project, role)


@pytest.mark.parametrize("section", [*NOT_STATED.values(), STATED["None."], STATED["a readable table"]],
                         ids=[*NOT_STATED, "None.", "only a low"])
def test_a_verdict_that_sends_work_back_is_no_review_without_its_high(project, config, section):
    project.start(risky="no").built()
    project.report("changes_requested", section)
    assert commands.cmd_override(T, "done", config, note="Known and accepted.") == 1
    assert not project.closed
    project.next()
    assert project.phase == "builder"      # it still sends the work back


def test_a_high_that_is_stated_can_still_be_accepted_by_the_owner(project, config):
    project.start(risky="no").built()
    project.report("changes_requested")
    assert commands.cmd_override(T, "done", config, note="Known and accepted.") == 0
    assert project.closed
