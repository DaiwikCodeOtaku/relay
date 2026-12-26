"""Tests for Relay v0.4.0 Slices 0, 3, and 4:
- Live output tail and hung-process detection (live_stream.py, /api/tasks/<id>/live)
- Worktrees view and opt-in external sessions (worktrees_view.py, /api/worktrees)
- Optional Hub banner and /relay-setup installer (hub_cli.py)
"""

import os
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

    log_file = logs_dir / "run-demo-task-20261226.log"
    log_file.write_text("line 1\nline 2\nstill going\n")

    now = datetime.now(timezone.utc)
    # 1. Fresh log -> not hung
    os.utime(log_file, (now.timestamp(), now.timestamp()))
    proc = running.Process(pid=12345, version="checkout", command="run",
                           started_at=(now - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                           task="demo-task")
    info = live_stream.live_status("demo-task", {"stale_output_minutes": 10}, process=proc, now=now)
    assert info["running"] is True
    assert info["hung"] is False
    assert "still going" in info["log_tail"]

    # 2. Silent log (12m old > 10m threshold) -> flagged as hung
    stale = (now - timedelta(minutes=12)).timestamp()
    os.utime(log_file, (stale, stale))
    info_hung = live_stream.live_status("demo-task", {"stale_output_minutes": 10}, process=proc, now=now)
    assert info_hung["hung"] is True
    assert info_hung["idle_seconds"] >= 12 * 60 - 2

    # 3. Symlinked log file is ignored safely
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP SECRET")
    link = tasks_dir / "demo-task" / "live"
    link.mkdir()
    (link / "step-01.log").symlink_to(secret)
    info_safe = live_stream.live_status("demo-task", {"stale_output_minutes": 10}, process=None, now=now)
    assert "TOP SECRET" not in info_safe["log_tail"]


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
# Slice 4: external sessions opt-in & demo guard
# ---------------------------------------------------------------------------

def test_external_sessions_respects_opt_in_and_demo_guard(monkeypatch):
    assert worktrees_view.external_sessions({})["enabled"] is False
    monkeypatch.setenv("RELAY_DEMO", "1")
    assert worktrees_view.external_sessions({"show_external_sessions": True})["enabled"] is False


# ---------------------------------------------------------------------------
# Slice 0: relay hub --banner-only and --install-setup
# ---------------------------------------------------------------------------

def test_hub_banner_and_setup_installer(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(settings, "RELAY_HOME", tmp_path / "relay-home")
    assert hub_cli.run_hub(["--banner-only"]) == 0
    out = capsys.readouterr().out
    assert "HUB v0.4.0" in out
    assert "Fleet:" in out

    fake_home = tmp_path / "fake-home"
    code, msg = hub_cli.install_setup_command(home=fake_home)
    assert code == 0 and "Installed /relay-setup" in msg
    installed = fake_home / ".claude" / "commands" / "relay-setup.md"
    assert installed.is_file() and "--dry-run" in installed.read_text()

    # Refuses overwrite without --force
    code2, msg2 = hub_cli.install_setup_command(home=fake_home)
    assert code2 == 1 and "already exists" in msg2

    # Succeeds with --force
    code3, _ = hub_cli.install_setup_command(force=True, home=fake_home)
    assert code3 == 0
