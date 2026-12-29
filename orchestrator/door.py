"""The door: what a task needs before it closes as completed or goes into
Ops.

Two things, both about the commit the task's checkout holds now, with
nothing uncommitted: Relay's own latest test run passed on it and counted at
least one test, and every role the task needs has judged it in a report that
states its findings. A finding rated high also needs the owner's own
acceptance. look() works out where a task stands on all of that and writes
nothing; proof() turns a look with nothing missing into what the ledger
asks for (db.Proof).

A review is of the commit the role was handed. The Tester may add tests, so
its report counts for a later commit when it names that commit in full. The
Reviewer and Security change no code: a commit made while they worked was
not judged by them.
"""

import hashlib
import re
from dataclasses import dataclass, field, replace
from pathlib import Path

import arbiter
import audit_ledger
import base_trust
import db
import evidence
import finding_origin
import parallel_gates
import recorded_runs
import report_reader
import run_state
import session_seen
import settings
import sizing as sizing_module
from printable import printable
from settings import _sqlite_enabled, _task_cwd, get_db_connection

COMPLETED = db.RELEASE_COMPLETED
OPS = db.RELEASE_OPS

ROLES = ("reviewer", "tester", "security")
# The order the missing ones run in once the Reviewer has seen the build:
# only the Tester may add a commit, so it goes before the others.
REPEAT_ORDER = ("tester", "reviewer", "security")

MOST_FINDINGS_KEPT = 50
MOST_FINDING_CHARACTERS = 300

FILES_BACKEND = ("this task is on the files backend, which keeps no record of tests or reviews, so Relay cannot "
                 "prove it")
NO_CHECKOUT = "the task has no checkout with a commit Relay can read"
CHECKOUT_GONE = "the task's checkout folder is gone, so Relay cannot read its commit"
GIT_CANNOT_SAY = "git could not say whether the checkout has uncommitted changes"
ONLY_THE_OWNER = "only the owner can accept a high finding"

_COMMIT_LIKE = re.compile(r"[0-9a-f]{7,64}")


class Refused(Exception):
    """The task cannot close as completed or go into Ops: what is missing."""

    def __init__(self, missing: list[str]):
        super().__init__("; ".join(missing))
        self.missing = missing


@dataclass(frozen=True)
class Review:
    """A role's latest report and the commit it is about."""
    phase: str
    step: int
    verdict: str | None
    report: str
    commit: str | None
    problem: str | None = None      # why the report cannot be acted on as it is written
    high: bool = False              # it holds a high, whatever its origin
    accepted: bool = False          # the owner accepted this very report
    built_since: bool = False       # a Builder step came after it
    findings: tuple[dict, ...] = ()
    sha256: str | None = None

    @property
    def judged(self) -> bool:
        """It is a report with an answer, not a role that could not go on."""
        return self.problem is None and any(
            (self.phase, self.verdict) in verdicts for verdicts in
            (arbiter.CLEAN_PASS.items(), arbiter.WARNING_VERDICTS, arbiter.HIGH_VERDICTS))

    @property
    def standing_high(self) -> bool:
        return self.high and not self.accepted

    @property
    def high_words(self) -> str:
        highs = [finding["text"] for finding in self.findings if finding["severity"] == "high"]
        what = f": {highs[0]}" if highs else ""
        return f"the {self.phase.capitalize()}'s report at step {self.step} holds a high{what}"


@dataclass(frozen=True)
class Look:
    """Where a task stands at the door. Everything is about `commit`."""
    commit: str | None = None
    needs_run: bool = False                    # no run of Relay's stands for this commit
    failed: str | None = None                  # Relay's run on this commit did not pass, in one sentence
    changed_tests: dict | None = None          # its tests changed and the owner has not accepted that run
    missing: tuple[str, ...] = ()              # roles with no review of this commit, in the order they run
    too_many_repeats: tuple[str, ...] = ()     # of those, the ones that already ran again too often
    highs: tuple[Review, ...] = ()             # reports of this commit with a high the owner has not accepted
    blockers: tuple[str, ...] = ()             # what no role can put right
    ops_verdict: tuple[int, str] | None = None  # what Ops already reported on this commit: (step, verdict)
    run_event: int | None = None
    reviews: dict = field(default_factory=dict)

    @property
    def open(self) -> bool:
        return not self.what_is_missing()

    def what_is_missing(self) -> list[str]:
        """Every reason the door is shut, in sentences without a period."""
        lines = list(self.blockers)
        at = f" {self.commit[:12]}" if self.commit else ""
        if self.failed:
            lines.append(self.failed)
        elif self.needs_run:
            lines.append(f"Relay has no passing test run of its own on commit{at}")
        for role in self.missing:
            problem = self.reviews[role].problem if role in self.reviews else None
            lines.append(f"the {role.capitalize()} has not reviewed commit{at}" + (f" ({problem})" if problem else ""))
        if self.changed_tests:
            lines.append(f"the tests changed and you have not accepted Relay's run on commit{at}")
        lines += [f"{review.high_words}, and {ONLY_THE_OWNER}" for review in self.highs]
        return lines


def look(task_id: str, state: dict, config: dict, *, phase: str | None = None, step: int | None = None,
         verdict: str | None = None, sizing: "sizing_module.Sizing | None" = None,
         ask_again: bool = False) -> Look:
    """Where the task stands. Reads the ledger, the reports and git, and
    writes nothing. `phase`, `step` and `verdict` are the latest report,
    when Relay has read it but not recorded it yet. With `ask_again`, a
    test run Relay could not make counts as one still to make."""
    if not _sqlite_enabled(config):
        return Look(blockers=(FILES_BACKEND,))
    commit = audit_ledger.current_head(_task_cwd(state))
    reviews = _reviews(task_id, state, config, commit, step, verdict)
    if commit is None:
        checkout = _task_cwd(state)
        gone = bool(checkout) and not Path(checkout).is_dir()
        return Look(blockers=(CHECKOUT_GONE if gone else NO_CHECKOUT,), reviews=reviews)
    steps = db.steps_with_commits(get_db_connection(), task_id)
    required = _required(sizing or sizing_module.read_sizing(task_id, config), reviews)
    missing = _missing(required, reviews, commit, steps)
    found = Look(commit=commit, missing=missing, reviews=reviews,
                 too_many_repeats=tuple(role for role in missing
                                        if _repeats(steps, role) > config.get("max_retries", 3)),
                 highs=tuple(reviews[role] for role in ROLES
                             if role in reviews and role not in missing and reviews[role].standing_high),
                 blockers=_dirty(state), ops_verdict=_ops_verdict(steps, commit, task_id, step, verdict))
    return _with_the_run(found, task_id, state, config, ask_again)


def _dirty(state: dict) -> tuple[str, ...]:
    try:
        changed = evidence.uncommitted_changes(Path(_task_cwd(state)))
    except evidence.GitCannotSay:
        return (GIT_CANNOT_SAY,)
    return (f"the checkout has uncommitted changes ({evidence.listed_printable(changed)})",) if changed else ()


# ---------------------------------------------------------------------------
# Relay's own test run
# ---------------------------------------------------------------------------

def _with_the_run(found: Look, task_id: str, state: dict, config: dict, ask_again: bool) -> Look:
    runs = db.events_with_commits(get_db_connection(), task_id, db.EVENT_TEST_RUN)
    latest = runs[-1] if runs else None
    run = latest["payload"] if latest and isinstance(latest["payload"], dict) else None
    if run and run.get("outcome") == evidence.OUTCOME_NOT_RUN:
        # Nothing ran, so there is nothing to reuse and nothing to wait for:
        # asked for by name, Relay tries once more; otherwise it says why.
        if ask_again:
            return replace(found, needs_run=True)
        return replace(found, blockers=found.blockers + (evidence.summary(run).rstrip("."),))
    if found.blockers:
        return found
    # A state read from the ledger does not hold the confirmed base commit.
    confirmed = state.get("base_commit") or base_trust.recorded_commit(task_id, state, config)
    if not recorded_runs.stands_for_the_checkout(run, {**state, "base_commit": confirmed}):
        return replace(found, needs_run=True)
    if run.get("outcome") in evidence.FAILING_OUTCOMES:
        return replace(found, failed=f"Relay's own test run on commit {found.commit[:12]} did not pass "
                                     f"({run['outcome']})")
    if not evidence.is_proof(run):
        return replace(found, blockers=found.blockers + (evidence.summary(run).rstrip("."),))
    found = replace(found, run_event=latest["id"])
    if evidence.needs_owner_confirmation(run) and not _owner_accepted_the_run(task_id, latest["id"]):
        return replace(found, changed_tests={**run, "step": latest["step"], "phase": latest["phase"]})
    return found


def _owner_accepted_the_run(task_id: str, run_event: int) -> bool:
    """The owner accepted this very run's changed tests, from a session no
    agent was seen in."""
    return any(isinstance(event["payload"], dict) and event["payload"].get("run_event") == run_event
               and session_seen.nothing_like_an_agent(event["payload"].get("session"))
               for event in db.events_with_commits(get_db_connection(), task_id,
                                                   db.EVENT_TEST_COMMAND_ACCEPTED))


def latest_run_event(task_id: str) -> int | None:
    """The id of Relay's latest test run of the task."""
    runs = db.events_with_commits(get_db_connection(), task_id, db.EVENT_TEST_RUN)
    return runs[-1]["id"] if runs else None


# ---------------------------------------------------------------------------
# Reviews: which commit each role judged
# ---------------------------------------------------------------------------

def _reviews(task_id: str, state: dict, config: dict, head: str | None, latest_step: int | None,
             latest_verdict: str | None) -> dict[str, Review]:
    """The latest report of each role that rates findings."""
    conn = get_db_connection()
    steps = db.steps_with_commits(conn, task_id)
    if latest_verdict is not None:
        steps = [{**step, "verdict": latest_verdict} if step["step"] == latest_step else step for step in steps]
    last_build = max((step["step"] for step in steps if step["phase"] == "builder"), default=-1)
    routed = {entry.get("step"): arbiter.routed_verdict(entry) for entry in state.get("history") or []
              if isinstance(entry, dict)}
    accepted = _accepted_reports(task_id)
    commits = _Commits(task_id, config, head)
    found = {}
    for step in steps:
        if step["phase"] not in ROLES or not _has_reported(task_id, step):
            continue
        found[step["phase"]] = _review(task_id, step, routed.get(step["step"]) or step["verdict"], commits,
                                       accepted, built_since=step["step"] < last_build)
    return found


def _has_reported(task_id: str, step: dict) -> bool:
    """A step with a verdict, or one whose report is there and gives none."""
    return step["verdict"] is not None or (settings.TASKS_DIR / task_id / str(step["report"])).is_file()


def _review(task_id: str, step: dict, routed: str | None, commits: "_Commits", accepted: set,
            built_since: bool) -> Review:
    text, _too_large = run_state.read_report_file(settings.TASKS_DIR / task_id, step["report"])
    problem = (finding_origin.report_problem(step["phase"], routed, text)
               or finding_origin.unsupported_high(step["phase"], routed, text))
    commit, unclear = commits.judged_by(step, text)
    findings = _findings(step["phase"], step["step"], text)
    sha256 = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest() if text is not None else None
    high = ((step["phase"], routed) in arbiter.HIGH_VERDICTS
            or any(finding["severity"] == "high" for finding in findings))
    return Review(phase=step["phase"], step=step["step"], verdict=routed, report=step["report"], commit=commit,
                  problem=problem or unclear, high=high, built_since=built_since, findings=findings,
                  accepted=(step["phase"], step["step"], sha256) in accepted, sha256=sha256)


def _findings(phase: str, step: int, text: str | None) -> tuple[dict, ...]:
    """The highs and mediums of a report: what a close moves past."""
    if text is None:
        return ()
    return tuple({"phase": phase, "step": step, "severity": finding["severity"],
                  "origin": finding.get("origin"),
                  "text": printable(finding["statement"], MOST_FINDING_CHARACTERS)}
                 for finding in report_reader.read_report(text)["findings"]
                 if finding["severity"] in finding_origin.LOGGED_SEVERITIES)[:MOST_FINDINGS_KEPT]


def _accepted_reports(task_id: str) -> set:
    """(phase, step, the report's hash) of each high the owner accepted,
    from a session no agent was seen in."""
    return {(event["phase"], event["step"], event["payload"].get("report_sha256"))
            for event in db.events_with_commits(get_db_connection(), task_id, db.EVENT_HIGH_ACCEPTED)
            if isinstance(event["payload"], dict)
            and session_seen.nothing_like_an_agent(event["payload"].get("session"))}


class _Commits:
    """Which commit each step's report is about."""

    def __init__(self, task_id: str, config: dict, head: str | None):
        conn = get_db_connection()
        self.head = head
        self.read_at = {event["step"]: event["commit"] for event in db.events_with_commits(
            conn, task_id, db.EVENT_VERDICT_RECORDED)}
        self.resumed_at = {event["step"]: event["commit"] for event in db.events_with_commits(
            conn, task_id, db.EVENT_STEP_RESUMED)}
        self.adopted = parallel_gates.adopted_steps(task_id, config)

    def judged_by(self, step: dict, text: str | None) -> tuple[str | None, str | None]:
        """(the commit, why it is unclear). A report from beside the
        Reviewer is about the commit that run was started on, wherever the
        checkout is when Relay takes it up."""
        adopted = self.adopted.get(step["step"])
        if adopted is not None:
            start = end = adopted.get("commit")
        else:
            start = self.resumed_at.get(step["step"]) or step["commit"]
            end = self.read_at.get(step["step"], self.head)
        named = _named_commit(text)
        if named and not any(commit and commit.startswith(named) for commit in (start, end)):
            return None, (f"The {step['phase'].capitalize()}'s report is about commit {named[:12]}, which is not "
                          f"the one it was handed ({(start or 'unknown')[:12]})")
        if step["phase"] == "tester" and named and named == end:
            return end, None
        return start, None


def _named_commit(text: str | None) -> str | None:
    """The commit the report's own `commit:` line names, if it reads as one."""
    if text is None:
        return None
    named = run_state.frontmatter_in(text).get("commit")
    named = str(named).strip().lower() if isinstance(named, (str, int)) and not isinstance(named, bool) else ""
    return named if _COMMIT_LIKE.fullmatch(named) else None


def commit_problem(task_id: str, state: dict, config: dict, phase: str, step: int | None) -> str | None:
    """Why it is unclear which commit the latest report is about, or None."""
    if phase not in ROLES or not _sqlite_enabled(config):
        return None
    row = next((row for row in db.steps_with_commits(get_db_connection(), task_id) if row["step"] == step), None)
    if row is None:
        return None
    text, _too_large = run_state.read_report_file(settings.TASKS_DIR / task_id, row["report"])
    head = audit_ledger.current_head(_task_cwd(state))
    return _Commits(task_id, config, head).judged_by(row, text)[1]


def _required(sizing: "sizing_module.Sizing", reviews: dict[str, Review]) -> list[str]:
    """The roles whose review a close needs. One whose latest report holds a
    high nobody accepted is needed whatever the task's sizing now says."""
    return [role for role in ROLES
            if role == "reviewer" or sizing.risky or (role in reviews and reviews[role].standing_high)]


def _missing(required: list[str], reviews: dict[str, Review], commit: str, steps: list[dict]) -> tuple[str, ...]:
    """The required roles with no review of this commit, in the order they
    run: the Reviewer first on a build it has not seen, then as in
    REPEAT_ORDER. A high the Builder answered without a new commit has to be
    looked at again too."""
    def reviewed(role: str) -> bool:
        review = reviews.get(role)
        return bool(review and review.judged and review.commit == commit
                    and not (review.standing_high and review.built_since))

    missing = [role for role in REPEAT_ORDER if role in required and not reviewed(role)]
    if "reviewer" in missing and not _steps_since_build(steps, "reviewer"):
        missing.remove("reviewer")
        missing.insert(0, "reviewer")
    return tuple(missing)


def _steps_since_build(steps: list[dict], role: str) -> int:
    last_build = max((step["step"] for step in steps if step["phase"] == "builder"), default=-1)
    return sum(1 for step in steps if step["phase"] == role and step["step"] > last_build)


def _repeats(steps: list[dict], role: str) -> int:
    """How often the role would have run again on this build with one more
    step: 0 before its first. Counted from the
    ledger's steps, so a new `relay run` does not start the count again."""
    return _steps_since_build(steps, role)


def _ops_verdict(steps: list[dict], commit: str, task_id: str, latest_step: int | None,
                 latest_verdict: str | None) -> tuple[int, str] | None:
    """What Ops last reported, when it was handed this very commit and
    nothing was built since."""
    ops = [step for step in steps if step["phase"] == "ops"]
    if not ops or any(step["phase"] == "builder" and step["step"] > ops[-1]["step"] for step in steps):
        return None
    verdict = latest_verdict if ops[-1]["step"] == latest_step and latest_verdict else ops[-1]["verdict"]
    return (ops[-1]["step"], verdict) if verdict and ops[-1]["commit"] == commit else None


# ---------------------------------------------------------------------------
# Going through
# ---------------------------------------------------------------------------

def proof(found: Look, decision: str, *, how: str) -> "db.Proof":
    """What the ledger asks for before it makes the move. Refused, naming
    what is missing, when the look found anything. `how` says what made the
    decision ("next", "override", ...)."""
    if not found.open:
        raise Refused(found.what_is_missing())
    reviews = [found.reviews[role] for role in ROLES if role in found.reviews]
    record = {"how": how, "commit": found.commit, "run_event": found.run_event,
              "reviews": [{"phase": review.phase, "step": review.step, "verdict": review.verdict,
                           "commit": review.commit, "report": review.report, "report_sha256": review.sha256}
                          for review in reviews],
              "moved_past": [finding for review in reviews if review.commit == found.commit
                             for finding in review.findings],
              "highs_accepted": [{"phase": review.phase, "step": review.step} for review in reviews
                                 if review.high and review.accepted],
              "session": session_seen.look().as_record()}
    return db.Proof(decision, found.commit, found.run_event, record)


def ops_step_without_proof(task_id: str, state: dict, config: dict) -> int | None:
    """The open Ops step of a task with no proof on record for the commit
    the checkout holds: an older Relay started it, it was imported, or the
    commit moved. None otherwise."""
    if not _sqlite_enabled(config) or state.get("status") != "in_progress":
        return None
    steps = db.steps_with_commits(get_db_connection(), task_id)
    if not steps or steps[-1]["phase"] != "ops" or steps[-1]["verdict"] is not None:
        return None
    number, head = steps[-1]["step"], audit_ledger.current_head(_task_cwd(state))
    proven = any(event["step"] == number and isinstance(event["payload"], dict)
                 and event["payload"].get("decision") == OPS and event["payload"].get("commit") == head
                 for event in db.events_with_commits(get_db_connection(), task_id, db.EVENT_RELEASE_DECIDED))
    return None if proven else number


def highs_moved_past(task_id: str, state: dict, config: dict, to_phase: str) -> list[Review]:
    """The reports with a high the owner has not accepted that a move to
    `to_phase` goes on past: none when it goes back for a fix, or asks the
    same role again."""
    if not _sqlite_enabled(config):
        return []
    order = settings.PIPELINE_ORDER
    if to_phase == settings.ARBITER:
        return []
    target = order.index(to_phase) if to_phase in order else len(order)
    head = audit_ledger.current_head(_task_cwd(state))
    return [review for review in _reviews(task_id, state, config, head, None, None).values()
            if review.standing_high and not review.built_since and target > order.index(review.phase)]


def accept_highs(task_id: str, reviews: list[Review], to_phase: str, session: dict) -> None:
    """Record the owner's acceptance of each report, by its own text."""
    for review in reviews:
        db.record_high_accepted(get_db_connection(), task_id, phase=review.phase, step=review.step,
                                report=review.report, report_sha256=review.sha256,
                                findings=[finding["text"] for finding in review.findings
                                          if finding["severity"] == "high"],
                                next_phase=to_phase, session=session)
