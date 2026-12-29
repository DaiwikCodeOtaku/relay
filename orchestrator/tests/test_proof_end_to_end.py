"""The rules about a close and Ops, tried with real `relay` processes: from
a terminal of the owner's, from an agent's session, and from a dashboard
over its own web requests."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import demo
import gate_card
import read_api
import resume
import settings
from tests.demo_fixtures import Dashboard, workspace
from tests.evidence_gate_fixtures import T, no_role_started, project  # noqa: F401  (fixtures)
from tests.git_fixtures import commit_all, write_profile
from tests.owner_terminal import as_the_owner
from tests.report_fixtures import findings_for
from tests.walk_fixtures import config, files_config  # noqa: F401  (fixtures)

RELAY = demo.ORCHESTRATOR / "relay.py"
TASK = {"id": "cap", "repo": "slugify", "size": "fix", "risky": "no", "deploy": "yes", "goal": "Cap a slug.",
        "criteria": ["It is capped."]}


class Work:
    """One deploying task in a real workspace. The roles' program only notes
    that it was started; the test writes each report."""

    def __init__(self, root: Path):
        self.made = workspace(root, "slugify")
        self.started = root / "started"
        (self.made.root / "bin" / "claude").write_text(f"#!/bin/sh\necho \"$@\" >> '{self.started}'\n")
        self.made.new_task(TASK, "--start")
        self.tree = Path(self.status["task"]["worktree_path"])
        self.commit("slugify.py", "\n# capped\n")
        self.report("ready-for-review")
        self.relay_next()

    @property
    def status(self) -> dict:
        return self.made.status(TASK["id"])

    @property
    def ops_steps(self) -> int:
        return [step["phase"] for step in self.status["history"]].count("ops")

    @property
    def ops_started(self) -> int:
        lines = self.started.read_text().splitlines() if self.started.exists() else []
        return sum("Ops" in line for line in lines)

    def commit(self, name: str, more: str) -> None:
        with open(self.tree / name, "a") as file:
            file.write(more)
        self.made.git(self.tree, "commit", "--quiet", "--all", "--message", f"Change {name}")

    def break_the_tests(self) -> None:
        self.commit("slugify.py", "\nraise SystemExit(1)\n")

    def report(self, verdict: str) -> None:
        latest = self.status["latest_step"]
        (self.made.home / "tasks" / TASK["id"] / latest["artifact"]).write_text(
            f"---\ntask_id: {TASK['id']}\nphase: {latest['phase']}\nstep: {latest['step']}\nverdict: {verdict}\n---\n"
            f"\n# Report\n{findings_for(verdict)}")

    def relay_next(self) -> str:
        return self.made.relay("next", TASK["id"], may_fail=True)

    def into_ops(self) -> "Work":
        self.report("approved")
        self.relay_next()
        assert self.status["latest_step"]["phase"] == "ops"
        return self

    def ops_asks(self) -> "Work":
        self.into_ops().report("needs-manual-steps")
        self.relay_next()
        assert self.status["gate"]["state"] == "waiting_on_owner"
        return self

    def as_who(self, who: str, *arguments: str) -> str:
        """`relay` by the owner at a terminal, or by an agent."""
        if who == "owner":
            return as_the_owner([sys.executable, RELAY, *arguments], cwd=self.made.root, env=self.made.env).stdout
        return subprocess.run([sys.executable, str(RELAY), *arguments], cwd=self.made.root, text=True,
                              env={**self.made.env, "CLAUDECODE": "1"}, capture_output=True).stdout


@pytest.fixture
def work(tmp_path):
    return Work(tmp_path)


def the_gate(work) -> list[str]:
    status = work.status
    return ["--step", str(status["latest_step"]["step"]), "--gate", status["gate"]["kind"]]


@pytest.mark.parametrize("who", ["owner", "agent"])
def test_nobody_opens_ops_without_proof(work, tmp_path, who):
    """Every way there is to open Ops, or to start its role again, after a
    commit broke the tests."""
    work.ops_asks().break_the_tests()
    before = work.ops_steps, work.ops_started
    note = tmp_path / "note.txt"
    note.write_text("Again.")
    task = TASK["id"]
    for command in (["override", task, "ops"], ["decide", task, "move-to", "--to", "ops", *the_gate(work)],
                    ["decide", task, "send-back", "--note-file", str(note), *the_gate(work)],
                    ["send-back", task, "--note", "Again."], ["resume", task], ["run", task], ["next", task]):
        said = work.as_who(who, *command)
        assert (work.ops_steps, work.ops_started) == before, (command, said)
        assert work.status["task"]["status"] == "in_progress"


@pytest.mark.parametrize("who", ["owner", "agent"])
def test_ops_opens_with_proof(work, who):
    """The control: the same words, with the proof there."""
    work.ops_asks()
    before = work.ops_steps
    said = work.as_who(who, "override", TASK["id"], "ops")
    assert work.ops_steps == before + 1, said


def test_the_dashboard_opens_no_ops_without_proof(work):
    work.ops_asks()
    with Dashboard(work.made) as page:
        work.break_the_tests()
        before = work.ops_steps, work.ops_started
        shown = page.task(TASK["id"])
        for choice, more in (("move-to", {"phase": "ops"}), ("send-back", {"note": "Again."})):
            gate = work.status
            page.post(f"/api/tasks/{TASK['id']}/decide",
                      {"choice": choice, "step": gate["latest_step"]["step"], "gate": gate["gate"]["kind"] or "none",
                       "seen": gate_card_seen(work), "go_on": True, **more})
            assert (work.ops_steps, work.ops_started) == before, (choice, shown["state"])
        page.post(f"/api/tasks/{TASK['id']}/run", {})
        page.wait_for(TASK["id"], "stopped", "needs_you", "ready", "handed_out")
        assert (work.ops_steps, work.ops_started) == before


def gate_card_seen(work) -> str:
    """The fingerprint the page would send, worked out in the workspace's own home."""
    code = ("import sys, settings, read_api, gate_card; "
            "print(gate_card.seen_digest(read_api.status_payload(sys.argv[1], settings.load_config())))")
    return subprocess.run([sys.executable, "-c", code, TASK["id"]], cwd=demo.ORCHESTRATOR, env=work.made.env,
                          capture_output=True, text=True, check=True).stdout.strip()


# --- what only the owner can do ---------------------------------------------

@pytest.mark.parametrize("arguments", [["abort", TASK["id"]],
                                       ["override", TASK["id"], "done", "--unverified", "--note", "It can wait."]],
                         ids=["abort", "close unverified"])
def test_only_the_owner_can_end_a_task_without_proof(work, arguments):
    """An agent's session, and a command with no terminal, are refused and
    write nothing; the owner's terminal is not, with no desktop needed."""
    before = work.status
    assert "Only the owner" in work.as_who("agent", *arguments)
    scheduled = as_the_owner([sys.executable, RELAY, *arguments], cwd=work.made.root, env=work.made.env, terminal=False)
    assert scheduled.returncode == 1 and "terminal" in scheduled.stdout
    assert {**work.status, "generated_at": 0} == {**before, "generated_at": 0}
    said = work.as_who("owner", *arguments)
    assert work.status["task"]["status"] == ("abandoned" if arguments[0] == "abort" else "closed_unverified"), said


def test_a_dashboard_of_the_owners_can_and_an_agents_cannot(work):
    """A dashboard an agent started is the agent's."""
    work.made.env["CLAUDECODE"] = "1"
    with Dashboard(work.made) as page:
        answer = page.post(f"/api/tasks/{TASK['id']}/abort", {"confirm": TASK["id"]})
        assert not answer["ok"] and "Only the owner" in answer["output"]
    assert work.status["task"]["status"] == "in_progress"
    del work.made.env["CLAUDECODE"]
    with Dashboard(work.made) as page:
        assert page.post(f"/api/tasks/{TASK['id']}/abort", {"confirm": TASK["id"]})["ok"]
    assert work.status["task"]["status"] == "abandoned"


# --- running with no agent installed ------------------------------------------

def test_run_needs_no_provider_for_tests(tmp_path):
    """Only Relay's own test run is missing, and no role's program is on
    the computer: Run on the page still finishes the task."""
    plain = {**TASK, "deploy": "no"}
    work = Work.__new__(Work)
    work.made, work.started = workspace(tmp_path, "slugify"), tmp_path / "started"
    work.made.new_task(plain, "--start")
    work.tree = Path(work.status["task"]["worktree_path"])
    work.commit("slugify.py", "\n# capped\n")
    work.report("ready-for-review")
    work.relay_next()
    work.report("approved")
    programs = work.made.root / "bin"
    (programs / "claude").unlink()
    (programs / "git").symlink_to(shutil.which("git"))
    work.made.env["PATH"] = f"{programs}:/usr/bin:/bin"
    assert shutil.which("claude", path=work.made.env["PATH"]) is None
    with Dashboard(work.made) as page:
        answer = page.post(f"/api/tasks/{plain['id']}/run", {})
        assert answer["ok"], answer
        assert page.wait_for(plain["id"], "done") == "done"
    assert work.status["task"]["verified"] is True


# --- resume, and the files backend ---------------------------------------------

@pytest.mark.parametrize("backend", ["sqlite", "files"])
def test_a_refused_resume_starts_nothing(project, config, files_config, no_role_started, backend):
    if backend == "files":
        project.config = files_config
        project.start(risky="no", deploy="yes")
        state = project.state()
        state.update(current_phase="ops", next_step=3)
        import run_state
        state["history"] = [{"step": 1, "phase": "builder", "verdict": "ready-for-review"}, {"step": 2, "phase": "ops"}]
        run_state.save_run_state(T, state, files_config)
        before = (settings.TASKS_DIR / T / "run.yaml").read_text()
    else:
        project.start(risky="no", deploy="yes").built()
        project.role("reviewer")
        project.commit("flag.txt", "bad\n")
        before = project.everything()
    no_role_started.clear()
    assert resume.cmd_resume(T, project.config, auto=False) == 1
    assert resume.cmd_resume(T, project.config, auto=True) == 1
    assert no_role_started == []
    after = (settings.TASKS_DIR / T / "run.yaml").read_text() if backend == "files" else project.everything()
    assert after == before


def test_the_files_backend_only_closes_by_exception(project, files_config, capsys):
    import commands
    project.config = files_config
    project.start(risky="no").built()
    project.role("reviewer")
    assert project.state()["status"] == "in_progress"
    assert commands.cmd_override(T, "done", files_config) == 1
    assert "files backend" in capsys.readouterr().out
    assert commands.cmd_override(T, "done", files_config, note="It can wait.", unverified=True) == 0
    assert read_api.status_payload(T, files_config)["task"]["status"] == "closed_unverified"


# --- accepting changed tests -------------------------------------------------------

def test_accept_tests_takes_the_exact_run_shown(project, config, capsys):
    """The owner accepts the run on the card, with the close it allows. A
    commit made after the card was drawn takes the choice away."""
    import commands
    project.start(risky="no").built()
    write_profile(project.tree, "python3 check.py && true", "test_report: reports/junit.xml\n")
    commit_all(project.tree, "another command")
    project.role("reviewer")
    project.role("reviewer")
    status = project.status
    run = status["gate"]["accept_tests"]
    assert run["commit"] == project.head
    shown = " ".join(gate_card.render(status, 80).split()) if hasattr(gate_card, "render") else None
    assert shown is None or project.head[:12] in shown

    def accept(seen):
        return commands.cmd_decide(T, "accept-tests", status["latest_step"]["step"], status["gate"]["kind"], None,
                                   None, config, seen=seen)
    seen = gate_card.seen_digest(status)
    moved = project.commit()
    before = project.everything()
    assert accept(seen) == 1 and project.everything() == before
    subprocess.run(["git", "-C", str(project.tree), "reset", "-q", "--hard", f"{moved}~1"], check=True)
    assert accept(gate_card.seen_digest(project.status)) == 0
    assert project.row["status"] == "completed" and project.status["task"]["verified"] is True
    (accepted,) = project.events("test_command_accepted")
    assert json.dumps(accepted["payload"]).count(run["commit"]) >= 1
