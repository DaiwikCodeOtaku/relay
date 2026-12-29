"""What setting up says of a project's tests: which command Relay will use,
that it is not proven yet, and what is missing for a task to finish as
verified. Setting up runs no tests."""

import json

import pytest

import commands
import doctor
import evidence
import onboarding
import registry
import settings
from tests.evidence_gate_fixtures import T, project  # noqa: F401  (a fixture)
from tests.git_fixtures import commit_all, git, write_profile
from tests.walk_fixtures import config, files_config  # noqa: F401  (fixtures)

KINDS = {
    "go": ({"go.mod": "module example.com/x\n"}, "go test -v ./..."),
    "rust": ({"Cargo.toml": "[package]\nname = 'x'\n"}, "cargo test"),
    "node": ({"package.json": json.dumps({"scripts": {"test": "touch RAN && jest"}})}, "npm test"),
}


def a_repo(tmp_path, files: dict):
    repo = tmp_path / "fresh"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    for name, text in {"a.txt": "a\n", **files}.items():
        (repo / name).write_text(text)
    commit_all(repo, "start")
    return repo


@pytest.mark.parametrize("files, command", KINDS.values(), ids=KINDS)
def test_register_drafts_a_profile(config, tmp_path, capsys, monkeypatch, files, command):
    """The profile `relay init` would write, for `relay register` too."""
    import relay
    import sys
    repo = a_repo(tmp_path, files)
    monkeypatch.setattr(settings, "load_config", lambda: config)
    monkeypatch.setattr(sys, "argv", ["relay", "register", str(repo)])
    relay.main()
    drafted = repo / ".relay" / "profile.yaml"
    assert f"test: {json.dumps(command)}" in drafted.read_text() or command in drafted.read_text()
    assert registry.projects()["fresh"] == repo
    said = capsys.readouterr().out
    assert "not proven yet" in said.replace("\n", " ").replace("  ", " ") and "commit it" in said
    assert not (repo / "RAN").exists(), "registering ran the tests"
    assert git(repo, "log", "--oneline").count("\n") == 0, "registering committed something"


def test_register_leaves_a_profile_that_is_there(config, tmp_path, capsys, monkeypatch):
    repo = a_repo(tmp_path, KINDS["go"][0])
    write_profile(repo, "make check")
    before = (repo / ".relay" / "profile.yaml").read_text()
    onboarding.draft_profile(repo)
    assert (repo / ".relay" / "profile.yaml").read_text() == before
    assert "Left as it is" in capsys.readouterr().out


def test_register_says_when_it_knows_no_test_command(config, tmp_path, capsys):
    repo = a_repo(tmp_path, {})
    onboarding.draft_profile(repo)
    assert not (repo / ".relay" / "profile.yaml").exists()
    assert "tasks here cannot finish as verified" in capsys.readouterr().out


@pytest.mark.parametrize("files", [KINDS["go"][0], KINDS["node"][0]])
def test_setup_never_claims_tests_work(config, tmp_path, capsys, monkeypatch, files):
    repo = a_repo(tmp_path, files)
    monkeypatch.setattr(settings, "load_config", lambda: config)
    monkeypatch.setattr(onboarding, "prepare_ledger", lambda: "ready", raising=False)
    assert onboarding.cmd_init(repo, None, None, interactive=False) in (0, None)
    said = " ".join(capsys.readouterr().out.split())
    assert "Relay has not run it, so it is not proven yet." in said
    for claim in ("tests pass", "tests work", "verified."):
        assert claim not in said


# --- starting ------------------------------------------------------------------

def test_start_refuses_an_unknown_repo(config, project, capsys):
    (settings.TASKS_DIR / T).mkdir()
    (settings.TASKS_DIR / T / "brief.md").write_text("# Brief\n")
    assert commands.cmd_start(T, auto=False, config=config, repo="nowhere") == 1
    assert "nowhere" in capsys.readouterr().out
    assert settings.get_db_connection().execute("SELECT count(*) FROM tasks").fetchone()[0] == 0


WARNING = "Warning: this task cannot finish as verified yet"


def test_start_warns_once(config, project, capsys):
    git(project.repo, "rm", "-q", ".relay/profile.yaml")
    git(project.repo, "commit", "-q", "-m", "no profile")
    project.start()
    assert capsys.readouterr().out.count(WARNING) == 1


def test_start_does_not_warn_when_there_are_tests(config, project, capsys):
    project.start()
    assert WARNING not in capsys.readouterr().out


def test_start_warns_on_the_files_backend(files_config, project, capsys):
    project.config = files_config
    project.start()
    said = capsys.readouterr().out
    assert said.count(WARNING) == 1 and "files backend" in said


# --- doctor ---------------------------------------------------------------------

def test_doctor_separates_three_states_by_base(config, tmp_path, monkeypatch):
    """What the base says, not only the folder: a profile that is not
    committed to the base is no setup for a task. No test is run."""
    ran = []
    monkeypatch.setattr(evidence, "_run_command", lambda *args, **kwargs: ran.append(args))
    monkeypatch.setattr(settings, "load_config", lambda: config)
    lines = []
    for name, extra in (("counted", "test_report: out.xml\n"), ("summary", ""), ("bare", None)):
        (tmp_path / name).mkdir()
        repo = a_repo(tmp_path / name, {})
        if extra is not None:
            write_profile(repo, "touch RAN", extra)
            commit_all(repo, "tests")
        lines.append(f"  {name}: {repo}\n")
    only_here = tmp_path / "uncommitted"
    only_here.mkdir()
    repo = a_repo(only_here, {})
    write_profile(repo, "touch RAN", "test_report: out.xml\n")
    settings.REGISTRY_PATH.write_text("repos:\n" + "".join(lines) + f"  uncommitted: {repo}\n")
    found = {finding.level if hasattr(finding, "level") else finding[0]: str(finding)
             for finding in doctor.check_tests()}
    said = [str(finding) for finding in doctor.check_tests()]
    missing = next(line for line in said if "no test command Relay can use" in line)
    with_report = next(line for line in said if evidence.SETUP_WITH_REPORT in line)
    not_counted = next(line for line in said if evidence.SETUP_NOT_COUNTED in line)
    assert "bare" in missing and "uncommitted on main" in missing and "counted" not in missing.replace("uncommitted", "")
    assert "counted on main" in with_report and "summary" in not_counted
    assert found and not ran
    assert not any("passed" in line or "verified on" in line for line in said)


def test_doctor_reads_the_base_of_each_open_task(config, project, monkeypatch):
    """The task's base has no profile, and the project's default base does."""
    monkeypatch.setattr(settings, "load_config", lambda: config)
    git(project.repo, "switch", "-q", "-c", "release")
    git(project.repo, "rm", "-q", ".relay/profile.yaml")
    git(project.repo, "commit", "-q", "-m", "no profile")
    git(project.repo, "switch", "-q", "main")
    folder = settings.TASKS_DIR / T
    folder.mkdir()
    (folder / "brief.md").write_text("# Brief\n")
    git(project.repo, "worktree", "add", "-q", "-b", "work", str(project.tree), "release")
    assert commands.cmd_start(T, auto=False, config=config, repo="widget", base="release",
                              worktree=str(project.tree)) == 0
    (missing,) = [finding.message for finding in doctor.check_tests() if "no test command" in finding.message]
    assert missing.endswith(f": widget on release, the base of {T}")


def test_doctor_names_every_project_with_no_test_command(config, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "load_config", lambda: config)
    names = [f"project-{number}" for number in range(doctor.SHOWN_ITEMS + 2)]
    for name in names:
        (tmp_path / name).mkdir()
        a_repo(tmp_path / name, {})
    settings.REGISTRY_PATH.write_text("repos:\n" + "".join(f"  {name}: {tmp_path / name / 'fresh'}\n" for name in names))
    (missing,) = [finding.message for finding in doctor.check_tests() if "no test command" in finding.message]
    assert all(f"{name} on main" in missing for name in names) and "more" not in missing


def test_doctor_says_when_it_cannot_read_the_bases(config, project, monkeypatch):
    import sqlite3

    def broken():
        raise sqlite3.OperationalError("no such column: base")
    monkeypatch.setattr(settings, "load_config", lambda: config)
    monkeypatch.setattr(settings, "get_db_connection", broken)
    assert any("the bases of open tasks were not checked" in finding.message for finding in doctor.check_tests())
