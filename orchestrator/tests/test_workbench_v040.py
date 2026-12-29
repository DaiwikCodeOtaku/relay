"""Tests for Relay v0.4.0 Slices 0, 3, and 4:
- Live output tail and hung-process detection (live_stream.py, /api/tasks/<id>/live)
- Worktrees view and opt-in external sessions (worktrees_view.py, /api/worktrees)
- Optional Hub banner and /relay-setup installer (hub_cli.py)
"""

import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import hub_cli
import live_stream
import running
import settings
import worktrees_view
from tests.demo_fixtures import TASKS, Dashboard, workspace
from version import VERSION


# ---------------------------------------------------------------------------
# Slice 3: live output tail + hung-process watchdog
# ---------------------------------------------------------------------------

def test_live_stream_tails_log_and_flags_hung_process(tmp_path, monkeypatch):
    relay_home = tmp_path / "relay-home"
    tasks_dir = relay_home / "tasks"
    logs_dir = relay_home / "logs"
    logs_dir.mkdir(parents=True)
    (tasks_dir / "demo-task").mkdir(parents=True)
    monkeypatch.setattr(settings, "RELAY_HOME", relay_home)
    monkeypatch.setattr(settings, "TASKS_DIR", tasks_dir)

    log_file = logs_dir / "run-demo-task-20261226-120000-000000.log"
    log_file.write_text("line 1\nline 2\nstill going\n")

    now = datetime.now(timezone.utc)
    # 1. Fresh bound log -> not hung
    os.utime(log_file, (now.timestamp(), now.timestamp()))
    proc = running.Process(pid=12345, version="checkout", command="run",
                           started_at=(now - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                           task="demo-task", log_file=log_file.name)
    info = live_stream.live_status("demo-task", {"stale_output_minutes": 10}, process=proc, now=now)
    assert info["running"] is True
    assert info["hung"] is False
    assert "still going" in info["log_tail"]

    # 2. Silent bound log (12m old > 10m threshold) -> flagged as hung
    stale = (now - timedelta(minutes=12)).timestamp()
    os.utime(log_file, (stale, stale))
    info_hung = live_stream.live_status("demo-task", {"stale_output_minutes": 10}, process=proc, now=now)
    assert info_hung["hung"] is True
    assert info_hung["idle_seconds"] >= 12 * 60 - 2
    assert live_stream.hung_info("demo-task", proc, {"stale_output_minutes": 10}, now=now)[0] is True

    # 3. Foreground run (no bound log_file) NEVER adopts a prior detached log even 1s earlier
    fg_started = now - timedelta(minutes=11)
    fg_proc = running.Process(pid=12346, version="checkout", command="run",
                              started_at=fg_started.strftime("%Y-%m-%dT%H:%M:%SZ"),
                              task="demo-task", log_file=None)
    os.utime(log_file, ((fg_started - timedelta(seconds=1)).timestamp(),
                        (fg_started - timedelta(seconds=1)).timestamp()))
    info_fg = live_stream.live_status("demo-task", {"stale_output_minutes": 10}, process=fg_proc, now=now)
    assert info_fg["running"] is True
    assert info_fg["hung"] is False
    assert info_fg["log_name"] is None
    assert info_fg["log_tail"] == ""

    # 4. FIFO in logs dir does not block open
    fifo_log = logs_dir / "run-fifo-task-20261226-120000-000000.log"
    os.mkfifo(fifo_log)
    assert live_stream.read_log_tail(fifo_log) == ("", False, None)

    # 5. Symlinked log file is ignored safely
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP SECRET")
    link = tasks_dir / "demo-task" / "live"
    link.mkdir()
    (link / "step-01.log").symlink_to(secret)
    info_safe = live_stream.live_status("demo-task", {"stale_output_minutes": 10}, process=None, now=now)
    assert "TOP SECRET" not in info_safe["log_tail"]


def test_live_stream_rejects_ancestor_symlink_prefix_collision_and_foreground_false_positive(tmp_path, monkeypatch):
    relay_home = tmp_path / "relay-home"
    tasks_dir = relay_home / "tasks"
    logs_dir = relay_home / "logs"
    logs_dir.mkdir(parents=True)
    tasks_dir.mkdir(parents=True)
    monkeypatch.setattr(settings, "RELAY_HOME", relay_home)
    monkeypatch.setattr(settings, "TASKS_DIR", tasks_dir)

    # 1. Ancestor symlink at tasks/<id> must never be read
    outside = tmp_path / "outside"
    (outside / "live").mkdir(parents=True)
    (outside / "live" / "leak.log").write_text("PRIVATE OUTSIDE CONTENT\n")
    (tasks_dir / "escape-task").symlink_to(outside)
    assert live_stream.latest_log_file("escape-task") is None
    assert live_stream.read_log_tail(tasks_dir / "escape-task" / "live" / "leak.log") == ("", False, None)

    # 2. Prefix collision: task `fix` must NOT match `run-fix-ui-...log`
    (tasks_dir / "fix").mkdir()
    (logs_dir / "run-fix-ui-20261226-120000-000000.log").write_text("from fix-ui\n")
    assert live_stream.latest_log_file("fix") is None
    (logs_dir / "run-fix-20261226-120000-000000.log").write_text("from fix\n")
    found = live_stream.latest_log_file("fix")
    assert found is not None and found.name == "run-fix-20261226-120000-000000.log"

    # 3. Foreground `relay run` with no live log must NOT false-alarm as hung
    (tasks_dir / "fg-task").mkdir()
    now = datetime.now(timezone.utc)
    proc = running.Process(pid=22222, version="checkout", command="run",
                           started_at=(now - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                           task="fg-task")
    info = live_stream.live_status("fg-task", {"stale_output_minutes": 10}, process=proc, now=now)
    assert info["running"] is True
    assert info["hung"] is False
    assert info["idle_seconds"] is None
    assert live_stream.hung_info("fg-task", proc, {"stale_output_minutes": 10}, now=now) == (False, None)


def test_dashboard_live_and_worktrees_endpoints(tmp_path):
    made = workspace(tmp_path, "slugify")
    made.new_task(TASKS["cap-slug-length"], "--start")
    with Dashboard(made) as dashboard:
        live = dashboard.get("/api/tasks/cap-slug-length/live")
        assert live["running"] is False
        assert live["hung"] is False
        assert "log_tail" in live

        wt = dashboard.get("/api/worktrees")
        assert wt["problem"] is None
        assert len(wt["repos"]) == 1
        repo = wt["repos"][0]
        assert repo["alias"] == "slugify"
        # Main checkout + the task's worktree
        assert len(repo["worktrees"]) >= 2
        linked_ids = {item["task"]["id"] for item in repo["worktrees"] if item["task"]}
        assert "cap-slug-length" in linked_ids
        # External sessions stay disabled by default
        assert wt["external_sessions"]["enabled"] is False
        assert wt["external_sessions"]["sessions"] == []


# ---------------------------------------------------------------------------
# Slice 4: worktree git-filter safety, cleanup command, and external sessions
# ---------------------------------------------------------------------------

def test_worktrees_skips_git_status_when_clean_filter_is_configured(tmp_path):
    repo = tmp_path / "filtered-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("hi\n")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

    # Without filters, dirty count works cleanly
    assert worktrees_view._has_git_filters(repo) is False
    assert worktrees_view._dirty_count(repo) == 0

    # Configure a branch-controlled clean filter that would touch a marker file if executed
    marker = tmp_path / "filter-ran"
    (repo / ".gitattributes").write_text("*.txt filter=pwn\n")
    (repo / "a.txt").write_text("trigger\n")
    subprocess.run(["git", "config", "filter.pwn.clean", f"sh -c 'touch {marker}; cat'"], cwd=repo, check=True)

    assert worktrees_view._has_git_filters(repo) is True
    assert worktrees_view._dirty_count(repo) is None
    assert not marker.exists()


def test_worktrees_hides_cleanup_when_ledger_lookup_fails(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("hi\n")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    wt = tmp_path / "wt-clean"
    subprocess.run(["git", "worktree", "add", "-q", "-b", "feat/x", str(wt)], cwd=repo, check=True)

    monkeypatch.setattr(worktrees_view.registry, "projects", lambda: {"demo": repo})
    # When ledger lookup fails (linked=None), cleanup MUST be suppressed
    res_fail = worktrees_view.worktrees(linked=None)
    assert res_fail["problem"] is not None
    assert all(item["cleanup"] is None for item in res_fail["repos"][0]["worktrees"])
    assert all(item["bare"] is False for item in res_fail["repos"][0]["worktrees"])
    # When ledger lookup succeeds with no active task, targeted remove command is offered
    res_ok = worktrees_view.worktrees(linked={})
    assert res_ok["problem"] is None
    non_main = [item for item in res_ok["repos"][0]["worktrees"] if not item["is_main"]]
    assert len(non_main) == 1 and "worktree remove" in (non_main[0]["cleanup"] or "")


def test_external_sessions_respects_opt_in_and_demo_guard(monkeypatch):
    assert worktrees_view.external_sessions({})["enabled"] is False
    # Quoted YAML string "false" must NOT enable external sessions
    assert worktrees_view.external_sessions({"show_external_sessions": "false"})["enabled"] is False
    assert worktrees_view.external_sessions({"show_external_sessions": "true"})["enabled"] is False
    assert worktrees_view.external_sessions({"show_external_sessions": 1})["enabled"] is False
    monkeypatch.setenv("RELAY_DEMO", "1")
    assert worktrees_view.external_sessions({"show_external_sessions": True})["enabled"] is False


# ---------------------------------------------------------------------------
# Slice 0: relay hub --banner-only, accurate counts, and --install-setup
# ---------------------------------------------------------------------------

def test_hub_banner_counts_and_setup_installer(tmp_path, monkeypatch, capsys):
    made = workspace(tmp_path, "slugify")
    made.new_task(TASKS["add-command-line"], "--start")
    relay_home = Path(made.env["RELAY_HOME"])
    monkeypatch.setattr(settings, "RELAY_HOME", relay_home)
    monkeypatch.setattr(settings, "TASKS_DIR", relay_home / "tasks")
    monkeypatch.setattr(settings, "CONFIG_PATH", relay_home / "config.yaml")
    monkeypatch.setattr(settings, "REGISTRY_PATH", relay_home / "registry.yaml")

    # Freshly started task has not reached an owner gate yet -> 0 waiting, 1 in flight
    assert hub_cli.run_hub(["--banner-only"]) == 0
    out_before = capsys.readouterr().out
    assert f"HUB v{VERSION}" in out_before
    assert "Fleet:" in out_before
    assert "1 total, 0 waiting on you, 1 in flight" in out_before

    # Run the scripted Designer step so the feature task parks at the owner gate -> 1 waiting, 0 in flight
    made.relay("run", "add-command-line")
    assert hub_cli.run_hub(["--banner-only"]) == 0
    out = capsys.readouterr().out
    assert "1 total, 1 waiting on you, 0 in flight" in out

    fake_home = tmp_path / "fake-home"
    code, msg = hub_cli.install_setup_command(home=fake_home)
    assert code == 0 and "Installed /relay-setup" in msg
    installed = fake_home / ".claude" / "commands" / "relay-setup.md"
    assert installed.is_file() and "--dry-run" in installed.read_text()
    assert '"${RELAY_HOME:-$HOME/Projects/.relay}/config.yaml"' in installed.read_text()

    # Refuses overwrite without --force
    code2, msg2 = hub_cli.install_setup_command(home=fake_home)
    assert code2 == 1 and "already exists" in msg2

    # Succeeds with --force
    code3, _ = hub_cli.install_setup_command(force=True, home=fake_home)
    assert code3 == 0

    # Refuses symlinked ~/.claude ancestor
    sym_home = tmp_path / "sym-home"
    sym_home.mkdir()
    outside = tmp_path / "outside-claude"
    outside.mkdir()
    (sym_home / ".claude").symlink_to(outside)
    code4, msg4 = hub_cli.install_setup_command(home=sym_home)
    assert code4 == 1 and "symlink" in msg4.lower()
    assert not (outside / "commands" / "relay-setup.md").exists()


def test_hub_refuses_relative_path_claude(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(settings, "RELAY_HOME", tmp_path / "relay-home")
    fake_bin = tmp_path / "relbin"
    fake_bin.mkdir()
    fake_claude = fake_bin / "claude"
    fake_claude.write_text("#!/bin/sh\nexit 0\n")
    fake_claude.chmod(0o755)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", "relbin")
    code = hub_cli.run_hub([])
    assert code == 1
    assert "absolute PATH" in capsys.readouterr().err
