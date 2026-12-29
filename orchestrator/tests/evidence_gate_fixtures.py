"""A throwaway project for tests of what a close needs: a git repository
whose test command writes a JUnit report, a task on a branch of its own,
and scripted roles that write their reports as a real one would.

Nothing here imports a module the check added, so a test that uses it
fails on what it asserts when it is run against the code from before.
"""

from pathlib import Path

import pytest

import commands
import db
import read_api
import run_state
import settings
from tests.git_fixtures import commit_all, git, write_profile
from tests.report_fixtures import findings_for

T = "task"

# Passes while flag.txt says "good", and reports how many tests ran and failed.
CHECK = '''\
import os
from pathlib import Path
good = Path("flag.txt").read_text().strip() == "good"
Path("reports").mkdir(exist_ok=True)
Path("reports/junit.xml").write_text(
    f'<testsuite tests="3" failures="{0 if good else 1}" errors="0" skipped="0"/>')
raise SystemExit(0 if good else 1)
'''

CLEAN = {"reviewer": "approved", "tester": "pass", "security": "secure"}


class Project:
    """One task in one repository, driven as `relay` drives it."""

    def __init__(self, config: dict, root: Path):
        self.config = config
        self.repo = root / "widget"
        self.tree = root / "widget-task"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / ".gitignore").write_text("reports/\n")
        (self.repo / "check.py").write_text(CHECK)
        (self.repo / "flag.txt").write_text("good\n")
        write_profile(self.repo, "python3 check.py", "test_report: reports/junit.xml\n")
        commit_all(self.repo, "start")
        settings.REGISTRY_PATH.write_text(f"repos:\n  widget: {self.repo}\n")

    def start(self, *, risky: str = "yes", deploy: str = "no", size: str = "fix", task: str = T) -> "Project":
        """The task, in a worktree of its own, waiting on its first role."""
        folder = settings.TASKS_DIR / task
        folder.mkdir(parents=True)
        (folder / "brief.md").write_text(f"---\nsize: {size}\nrisky: {risky}\ndeploy: {deploy}\n---\n# Brief\n")
        git(self.repo, "worktree", "add", "-q", "-b", "work", str(self.tree))
        assert commands.cmd_start(task, auto=False, config=self.config, repo="widget",
                                  worktree=str(self.tree)) == 0
        return self

    # --- git -------------------------------------------------------------

    @property
    def head(self) -> str:
        return git(self.tree, "rev-parse", "HEAD")

    def commit(self, name: str = "work.txt", text: str | None = None) -> str:
        path = self.tree / name
        path.write_text(text if text is not None else f"{path.read_text() if path.exists() else ''}more\n")
        return commit_all(self.tree, f"change {name}")

    # --- roles -----------------------------------------------------------

    def report_path(self) -> Path:
        latest = read_api.status_payload(T, self.config)["latest_step"]
        # On the files backend a step's file has no recorded name until it exists.
        return settings.TASKS_DIR / T / (latest["artifact"] or f"{latest['step']:02d}-{latest['phase']}.md")

    def report(self, verdict: str, section: str | None = None, extra: str = "") -> Path:
        """The open step's role writes its report. `section` replaces the
        findings section that goes with the verdict."""
        latest = read_api.status_payload(T, self.config)["latest_step"]
        path = self.report_path()
        path.write_text(f"---\ntask_id: {T}\nphase: {latest['phase']}\nstep: {latest['step']}\n"
                        f"verdict: {verdict}\n{extra}---\n\n# Report\n"
                        + (findings_for(verdict) if section is None else section))
        return path

    def next(self) -> int:
        return commands.cmd_next(T, auto=False, config=self.config)

    def role(self, phase: str, verdict: str | None = None, section: str | None = None, commit: bool = False) -> int:
        """`phase` must be the open step: it (commits,) reports, and Relay
        goes on. The Tester names the commit it made, as its role file asks."""
        assert self.phase == phase, f"the open step is {self.phase}, not {phase}"
        if commit:
            self.commit()
        self.report(verdict or CLEAN[phase], section,
                    extra=f"commit: {self.head}\n" if commit and phase == "tester" else "")
        return self.next()

    def built(self) -> "Project":
        """The Builder has committed and reported, and the Reviewer is open."""
        if self.phase == "designer":
            self.report("ready-for-architect"), self.next()
        if self.phase == "architect":
            self.report("ready-for-builder", extra="deploy: no\n"), self.next()
        self.commit()
        self.report("ready-for-review")
        self.next()
        return self

    # --- what the ledger holds -------------------------------------------

    @property
    def status(self) -> dict:
        return read_api.status_payload(T, self.config)

    @property
    def phase(self) -> str:
        return self.status["latest_step"]["phase"]

    @property
    def closed(self) -> bool:
        return self.row["status"] != "in_progress"

    @property
    def row(self) -> dict:
        return dict(settings.get_db_connection().execute(
            "SELECT * FROM tasks WHERE task_id=?", (T,)).fetchone())

    @property
    def steps(self) -> list[str]:
        return [row[0] for row in settings.get_db_connection().execute(
            "SELECT phase FROM steps WHERE task_id=? ORDER BY step", (T,))]

    def step_commits(self) -> list[tuple[str, str]]:
        """Each step with the commit the checkout was on when it was handed out."""
        return [(row[0], row[1]) for row in settings.get_db_connection().execute(
            "SELECT phase, head_sha FROM steps WHERE task_id=? ORDER BY step", (T,))]

    def events(self, event_type: str) -> list[dict]:
        return [event for event in db.get_events(settings.get_db_connection(), T)
                if event["event_type"] == event_type]

    def runs(self) -> list[str]:
        return [event["payload"]["commit"] for event in self.events("test_run")]

    def everything(self) -> tuple:
        """The whole ledger, for "nothing was recorded"."""
        conn = settings.get_db_connection()
        return tuple(tuple(map(tuple, conn.execute(f"SELECT * FROM {table}").fetchall()))
                     for table in ("tasks", "steps", "events"))

    def state(self) -> dict:
        return run_state.load_run_state(T, self.config)


@pytest.fixture
def project(config, tmp_path) -> Project:
    return Project(config, tmp_path)


@pytest.fixture
def no_role_started(monkeypatch):
    """Every start of a role is noted; none is made."""
    import agents
    started = []
    monkeypatch.setattr(agents, "invoke_agent",
                        lambda phase, *args, **kwargs: started.append(phase) or 0)
    return started


@pytest.fixture
def beside(monkeypatch, project):
    """Play the Reviewer and Security run together on the Builder's commit:
    `beside(security_section, during=...)` answers the open Builder step
    under --auto, and `during` runs while both roles work."""
    import agents
    import parallel_gates

    def play(section: str | None = None, verdict: str = "secure", during=None) -> None:
        def both(phase, task_id, prompt, config, *, other_phase, other_prompt, cwd=None, step=None):
            assert (phase, other_phase) == ("reviewer", "security")
            project.report("approved")
            if during:
                during()
            holding = settings.TASKS_DIR / task_id / parallel_gates.holding_name(step)
            holding.parent.mkdir(parents=True, exist_ok=True)
            holding.write_text(f"---\ntask_id: {task_id}\nphase: security\nstep: {step + 1}\nverdict: {verdict}\n"
                               f"---\n\n# Report\n" + (findings_for(verdict) if section is None else section))
            return 0, agents.AlongsideRun(agents.RoleRun(0, False, 1), 90, "agent_timeout_seconds")
        monkeypatch.setattr(agents, "invoke_agent_with_another", both)
        monkeypatch.setattr(agents, "invoke_agent", lambda *args, **kwargs: 0)
        while project.phase in ("designer", "architect"):
            project.report("ready-for-architect" if project.phase == "designer" else "ready-for-builder",
                           extra="deploy: no\n")
            project.next()
        project.commit()
        project.report("ready-for-review")
        assert commands.cmd_next(T, auto=True, config=project.config) == 0
    return play
