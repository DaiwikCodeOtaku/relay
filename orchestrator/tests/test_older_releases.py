"""A close without proof stays closed under Relay's own past releases, and
a rollback to one that would undo it is refused.

Each release is the real code from this repository's tags. On the files
backend nothing can stop an old release that is run directly, so there the
rollback's refusal is the only protection (docs/known-limits.md)."""

import json
import shutil
import sqlite3
from pathlib import Path

import pytest

import commands
import install
import install_layout
import run_state
import settings
from tests import releases
from tests.evidence_gate_fixtures import T, project  # noqa: F401  (a fixture)
from tests.walk_fixtures import config, files_config  # noqa: F401  (fixtures)

THIS_ONE = "20261201T000000Z-this"

# Every command of a release that can move a task, with every destination.
PHASES = ("designer", "architect", "builder", "reviewer", "tester", "security", "ops", "done")
MOVES = ([("override", T, phase) for phase in PHASES]
         + [("override", T, phase, "--note", "Go on.") for phase in ("ops", "done")]
         + [("decide", T, choice, "--step", "1", "--gate", gate)
            for choice in ("continue", "send-back", "approve", "accept-and-log")
            for gate in ("approval", "owner_decision", "deploy_approval")]
         + [("decide", T, "move-to", "--to", phase, "--step", "1", "--gate", "approval") for phase in ("ops", "done")]
         + [("next", T), ("send-back", T, "--note", "Again."), ("abort", T), ("start", T), ("resume", T),
            ("run", T), ("stop", T), ("resize", T, "--risky", "no")])


@pytest.fixture(scope="module")
def past(tmp_path_factory):
    unpacked = {}

    def folder(tag: str) -> Path:
        if tag not in unpacked:
            unpacked[tag] = releases.unpack(tag, tmp_path_factory.mktemp("releases") / tag)
        return unpacked[tag]
    return folder


def home_with(tmp_path: Path, name: str, backend: str = "sqlite") -> Path:
    """A copy of the test's Relay home, for one command of an old release."""
    home = tmp_path / "homes" / name
    (home / "orchestrator").mkdir(parents=True)
    text = f"persistence_backend: {backend}\nkeep_awake_seconds: 0\nhuman_gates: {{}}\n"
    for place in (home / "config.yaml", home / "orchestrator" / "config.yaml"):   # 0.1.0 reads the second
        place.write_text(text)
    shutil.copytree(tmp_path / "tasks", home / "tasks")
    shutil.copy(tmp_path / "registry.yaml", home)
    if backend == "sqlite":
        source = sqlite3.connect(tmp_path / "relay.db")
        target = sqlite3.connect(home / "relay.db")
        with target:
            source.backup(target)
        source.close(), target.close()
    return home


def where_it_stands(home: Path) -> tuple:
    conn = sqlite3.connect(home / "relay.db")
    try:
        status = conn.execute("SELECT status FROM tasks WHERE task_id=?", (T,)).fetchone()[0]
        ops = conn.execute("SELECT count(*) FROM steps WHERE task_id=? AND phase='ops'", (T,)).fetchone()[0]
        return status, ops
    finally:
        conn.close()


def closed(project, config, how: str):
    """A task closed without proof, or a genuinely aborted one. It was
    stopped at a report that says nothing of its findings."""
    project.start(deploy="yes").built()
    project.role("reviewer", section="")
    close(config, how)


def close(config, how: str):
    if how == "unverified":
        assert commands.cmd_override(T, "done", config, note="No time left.", unverified=True) == 0
    else:
        assert commands.cmd_abort(T, config, "Not needed.") == 0


@pytest.mark.parametrize("tag", releases.RELEASES)
def test_past_releases_cannot_move_an_unverified_close(project, config, past, tmp_path, tag):
    closed(project, config, "unverified")
    known = releases.run(past(tag), home_with(tmp_path, "help"), "--help").stdout
    ran = 0
    for number, move in enumerate(MOVES):
        if f"  {move[0]}" not in known:
            continue
        home = home_with(tmp_path, f"{tag}-{number}")
        done = releases.run(past(tag), home, *move)
        assert "unrecognized arguments" not in done.stderr, move
        assert where_it_stands(home) == ("abandoned", 0), (move, done.stdout[-400:], done.stderr[-400:])
        ran += 1
    assert ran >= 20


def test_the_same_command_does_move_an_aborted_task(project, config, past, tmp_path):
    """The test above can fail: with no close without proof on it, the same
    release moves the task to completed. (0.1.0 cannot write to a ledger of
    this version at all.)"""
    closed(project, config, "aborted")
    home = home_with(tmp_path, "aborted")
    releases.run(past("v0.2.0"), home, "override", T, "done")
    assert where_it_stands(home)[0] == "completed"


@pytest.mark.parametrize("tag", releases.RELEASES)
def test_on_the_files_backend_an_old_release_run_directly_can_move_it(project, files_config, past, tmp_path, tag):
    """A limit the documents name, held here so that they stay true."""
    project.config = files_config
    project.start()
    close(files_config, "unverified")
    home = home_with(tmp_path, "files", "files")
    releases.run(past(tag), home, "override", T, "done")
    moved = "status: completed" in (home / "tasks" / T / "run.yaml").read_text()
    assert moved is (tag in releases.REOPEN_A_CLOSED_TASK)


@pytest.mark.parametrize("backend", ["sqlite", "files"])
@pytest.mark.parametrize("tag", releases.RELEASES)
def test_a_releases_own_code_says_whether_it_keeps_a_task_closed(past, tag, backend):
    """The question a rollback asks. The made-up task it asks about has no
    trigger on it, or every release would look safe."""
    assert install.keeps_closed_tasks_closed(past(tag), backend) is (tag not in releases.REOPEN_A_CLOSED_TASK)


def test_a_release_that_cannot_be_asked_is_not_safe(tmp_path):
    (tmp_path / "broken" / "orchestrator").mkdir(parents=True)
    assert install.keeps_closed_tasks_closed(tmp_path / "broken", "sqlite") is False


@pytest.fixture
def kept(config, tmp_path, monkeypatch, past):
    """A Relay home of installed versions: this code live, past ones kept.
    `kept("v0.2.0")` keeps one and gives the function that rolls back to it."""
    home = tmp_path / "installed"
    monkeypatch.setattr(settings, "RELAY_HOME", home)
    monkeypatch.setattr(settings, "TASKS_DIR", home / "tasks")
    monkeypatch.setattr(settings, "REGISTRY_PATH", home / "registry.yaml")
    monkeypatch.setenv("RELAY_DB_PATH", str(home / "relay.db"))
    (home / "tasks").mkdir(parents=True)

    def keep(tag: str):
        keep.id_of[tag] = f"20260101T000000Z-{tag.replace('.', '')}"
        for version, source in ((keep.id_of[tag], past(tag)), (THIS_ONE, Path(install.__file__).parents[1])):
            folder = install_layout.version_dir(home, version)
            folder.mkdir(parents=True)
            (folder / "orchestrator").symlink_to(source / "orchestrator")
            (folder / install_layout.CLAUDE_AGENTS).mkdir()
            (folder / install_layout.MANIFEST).write_text(json.dumps({"id": version, "ledger_version": 2}))
        (home / "current").symlink_to(f"versions/{THIS_ONE}")
        monkeypatch.setattr(settings, "VERSION_ID", THIS_ONE)
        return lambda: install.roll_back(home, tmp_path, keep.id_of[tag], out=said.append)
    said = keep.said = []
    keep.id_of = {}
    keep.live = lambda: (home / "current").readlink().name
    return keep


@pytest.mark.parametrize("backend", ["sqlite", "files"])
def test_rollback_refuses_a_version_that_reopens_closed_tasks(kept, project, config, backend):
    config["persistence_backend"] = backend
    if backend == "sqlite":
        import db
        db.init_database(settings._db_path()).close()
    roll_back = kept("v0.2.0")
    settings.REGISTRY_PATH.write_text(f"repos:\n  widget: {project.repo}\n")
    project.start(deploy="yes")
    assert commands.cmd_override(T, "done", config, note="No time left.", unverified=True) == 0
    assert roll_back() == 1
    assert f"{kept.id_of['v0.2.0']} can reopen a closed task, and these were closed without proof: task." in kept.said[-1]
    assert kept.live() == THIS_ONE


@pytest.mark.parametrize("tag, how", [("v0.4.0", "unverified"), ("v0.2.0", "aborted")])
def test_rollback_allows_what_is_safe(kept, project, config, tag, how):
    """A release that keeps closed tasks closed, and any release while no
    task was closed without proof."""
    import db
    db.init_database(settings._db_path()).close()
    roll_back = kept(tag)
    settings.REGISTRY_PATH.write_text(f"repos:\n  widget: {project.repo}\n")
    closed(project, config, how)
    assert roll_back() == 0, kept.said
    assert kept.live() == kept.id_of[tag]


def test_a_rollback_and_a_close_wait_for_each_other(kept, files_config, project, monkeypatch, capsys):
    """On the files backend nothing but the rollback's look protects the
    close, so neither may happen while the other is under way."""
    roll_back = kept("v0.2.0")
    settings.REGISTRY_PATH.write_text(f"repos:\n  widget: {project.repo}\n")
    project.config = files_config
    project.start()
    with install_layout.install_lock(settings.RELAY_HOME):       # a rollback is under way
        assert commands.cmd_override(T, "done", files_config, note="No time.", unverified=True) == 1
    assert run_state.load_run_state(T, files_config)["status"] == "in_progress"

    asked = []
    monkeypatch.setattr(commands, "_save_unverified",
                        lambda *args: asked.append(roll_back()))  # a rollback asked for during the close
    commands.cmd_override(T, "done", files_config, note="No time.", unverified=True)
    assert asked == [1] and kept.live() == THIS_ONE


def test_after_a_switch_a_close_on_files_by_the_version_left_behind_is_refused(kept, files_config, project, capsys):
    """This program was started before a rollback to 0.2.0 and closes after
    it: the close would have nothing to protect it."""
    roll_back = kept("v0.2.0")
    settings.REGISTRY_PATH.write_text(f"repos:\n  widget: {project.repo}\n")
    project.config = files_config
    project.start()
    assert roll_back() == 0
    assert commands.cmd_override(T, "done", files_config, note="No time.", unverified=True) == 1
    assert f"was switched to version {kept.id_of['v0.2.0']}" in capsys.readouterr().out
    assert run_state.load_run_state(T, files_config)["status"] == "in_progress"


# --- a ledger rebuilt from its files, and one an old release goes on with ----

def imported(config, tmp_path, monkeypatch):
    """The ledger lost, and rebuilt from the task files by this code."""
    import db
    import migrate_legacy
    settings._db_connection.close()
    monkeypatch.setattr(settings, "_db_connection", None)
    rebuilt = tmp_path / "rebuilt.db"
    monkeypatch.setenv("RELAY_DB_PATH", str(rebuilt))
    db.init_database(rebuilt).close()
    migrate_legacy.import_task(settings.get_db_connection(), T, settings.TASKS_DIR / T)
    (tmp_path / "relay.db").unlink()
    settings.get_db_connection().commit()
    source = sqlite3.connect(rebuilt)
    target = sqlite3.connect(tmp_path / "relay.db")
    with target:
        source.backup(target)
    source.close(), target.close()


def test_a_recovered_close_keeps_its_protection(project, config, past, tmp_path, monkeypatch):
    closed(project, config, "unverified")
    imported(config, tmp_path, monkeypatch)
    status = project.status
    assert status["task"]["status"] == "closed_unverified"
    assert status["close"]["reason"] == "No time left."
    home = home_with(tmp_path, "recovered")
    releases.run(past("v0.2.0"), home, "override", T, "done")
    assert where_it_stands(home) == ("abandoned", 0)


def test_a_recovered_abort_is_still_an_abort(project, config, tmp_path, monkeypatch):
    closed(project, config, "aborted")
    imported(config, tmp_path, monkeypatch)
    assert project.status["task"]["status"] == "abandoned"
    assert not settings.get_db_connection().execute(
        "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='keep_unverified_close'").fetchone()


def test_a_release_rolled_back_to_can_still_write(project, config, past, tmp_path):
    """The protection is only for tasks closed without proof: 0.4.0 starts,
    moves and aborts other tasks on the same ledger."""
    closed(project, config, "unverified")
    home = home_with(tmp_path, "goes-on")
    folder = home / "tasks" / "other"
    folder.mkdir()
    (folder / "brief.md").write_text("---\nsize: fix\nrisky: no\ndeploy: no\n---\n# Task Brief: other\n")
    from tests.git_fixtures import git
    git(project.repo, "worktree", "add", "-q", "-b", "other", str(tmp_path / "other-tree"))
    code = past("v0.4.0")
    started = releases.run(code, home, "start", "other", "--repo", "widget", "--worktree", str(tmp_path / "other-tree"))
    moved = releases.run(code, home, "override", "other", "reviewer")
    aborted = releases.run(code, home, "abort", "other")
    assert [started.returncode, moved.returncode, aborted.returncode] == [0, 0, 0], started.stdout + moved.stdout
    conn = sqlite3.connect(home / "relay.db")
    assert dict(conn.execute("SELECT task_id, status FROM tasks")) == {T: "abandoned", "other": "abandoned"}
    assert conn.execute("SELECT count(*) FROM steps WHERE task_id='other'").fetchone()[0] == 2
    conn.close()
