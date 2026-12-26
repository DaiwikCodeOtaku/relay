"""Tests for multi-model role adapters (orchestrator/providers.py) and their
wiring through agents.py, db.py, and doctor.py.

Every test runs offline against stand-in executables or pure command builders;
no real AI CLI is invoked.
"""

import os
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import agents
import audit_ledger
import db
import doctor
import providers
import settings

TASK = "multi-model"


def _prompt_with_artifact(task_dir: Path, filename: str = "04-reviewer.md") -> str:
    return (
        f"You are executing phase 'reviewer' for task '{TASK}'.\n\n"
        f"Write your handoff artifact to {task_dir / filename}.\n"
    )


@pytest.fixture
def isolated_tasks(tmp_path, monkeypatch):
    tasks_dir = tmp_path / "tasks"
    (tasks_dir / TASK).mkdir(parents=True)
    monkeypatch.setattr(settings, "TASKS_DIR", tasks_dir)
    return tasks_dir / TASK


# ---------------------------------------------------------------------------
# Config validation & defaults
# ---------------------------------------------------------------------------

def test_default_provider_is_claude_with_no_sandbox():
    launch = agents.launch_settings("reviewer", {})
    assert launch.provider == "claude"
    assert launch.sandbox is None
    assert launch.warnings == ()


def test_role_provider_overrides_global_provider():
    config = {
        "provider": "claude",
        "roles": {
            "reviewer": {"provider": "codex", "model": "o3", "effort": "high"},
            "security": {"provider": "grok"},
            "arbiter": {"provider": "agy"},
        },
    }
    assert agents.launch_settings("builder", config).provider == "claude"
    rev = agents.launch_settings("reviewer", config)
    assert (rev.provider, rev.model, rev.effort) == ("codex", "o3", "high")
    assert agents.launch_settings("security", config).provider == "grok"
    assert agents.launch_settings("arbiter", config).provider == "agy"


def test_unknown_provider_and_sandbox_warn_and_fall_back():
    config = {"roles": {"reviewer": {"provider": "bogus", "sandbox": "wide-open"}}}
    launch = agents.launch_settings("reviewer", config)
    assert launch.provider == "claude"
    assert launch.sandbox is None
    assert len(launch.warnings) == 2
    assert "roles.reviewer.provider" in launch.warnings[0]
    assert "roles.reviewer.sandbox" in launch.warnings[1]


def test_custom_provider_without_command_falls_back_to_claude():
    launch = agents.launch_settings("reviewer", {"roles": {"reviewer": {"provider": "custom"}}})
    assert launch.provider == "claude"
    assert any("without a valid command list" in w for w in launch.warnings)


# ---------------------------------------------------------------------------
# Command builders for codex, agy, grok, custom
# ---------------------------------------------------------------------------

def test_codex_reviewer_defaults_to_read_only_with_output_file_and_stdin(isolated_tasks):
    config = {"roles": {"reviewer": {"provider": "codex", "model": "o3", "effort": "high"}}}
    launch = agents.launch_settings("reviewer", config)
    prompt = _prompt_with_artifact(isolated_tasks, "04-reviewer.md")
    inv = agents.role_invocation("reviewer", "Reviewer", prompt, launch, cwd="/repo/wt", task_id=TASK)

    assert inv.provider == "codex"
    assert inv.sandbox == "read-only"
    assert inv.provider_writes_artifact is True
    assert inv.capture_artifact == (isolated_tasks / "04-reviewer.md").resolve()
    assert inv.command[:6] == [
        "codex", "exec", "--ephemeral", "--skip-git-repo-check",
        "--ignore-user-config", "--ignore-rules",
    ]
    assert "project_doc_max_bytes=0" in inv.command
    assert "project_doc_fallback_filenames=[]" in inv.command
    assert "-s" in inv.command and "read-only" in inv.command
    assert "-C" in inv.command and "/repo/wt" in inv.command
    assert "-m" in inv.command and "o3" in inv.command
    assert 'model_reasoning_effort="high"' in inv.command
    assert "-o" in inv.command and str((isolated_tasks / "04-reviewer.md").resolve()) in inv.command
    assert inv.command[-1] == "-"
    assert inv.stdin_text is not None
    assert "# Relay Role Definition (reviewer)" in inv.stdin_text
    assert "READ-ONLY OUTPUT RULE" in inv.stdin_text


def test_codex_builder_requires_explicit_danger_full_access_for_commits(isolated_tasks, monkeypatch, capsys):
    # Default Codex Builder is refused (never silently falls back to Claude with
    # bypassPermissions or a Codex model) because workspace-write blocks .git commits.
    ran = []
    monkeypatch.setattr(agents, "run_role", lambda *a, **kw: ran.append(a) or agents.RoleRun(0, False, 1))
    blocked_cfg = {"keep_awake_seconds": 0, "roles": {"builder": {"provider": "codex", "model": "o3"}}}
    launch_blocked = agents.launch_settings("builder", blocked_cfg)
    assert launch_blocked.blocked_reason is not None and "danger-full-access" in launch_blocked.blocked_reason
    assert agents.invoke_agent("builder", TASK, _prompt_with_artifact(isolated_tasks, "03-builder.md"),
                               blocked_cfg, auto=True) == 1
    assert ran == []
    assert "refused to start builder" in capsys.readouterr().out.lower()

    # Explicit danger-full-access runs Codex Builder cleanly with --add-dir.
    config = {"roles": {"builder": {"provider": "codex", "sandbox": "danger-full-access"}}}
    launch = agents.launch_settings("builder", config)
    assert launch.blocked_reason is None
    prompt = _prompt_with_artifact(isolated_tasks, "03-builder.md")
    inv = agents.role_invocation("builder", "Builder", prompt, launch, cwd="/repo/wt", task_id=TASK)

    assert inv.provider == "codex"
    assert inv.sandbox == "danger-full-access"
    assert inv.capture_artifact is None
    assert inv.provider_writes_artifact is False
    assert "-o" not in inv.command
    assert "--add-dir" in inv.command and str(isolated_tasks) in inv.command


def test_agy_reviewer_uses_sandbox_plan_and_captures_stdout(isolated_tasks):
    config = {"roles": {"arbiter": {"provider": "agy", "model": "pro", "effort": "high"}}}
    launch = agents.launch_settings("arbiter", config)
    prompt = _prompt_with_artifact(isolated_tasks, "06-arbiter.md")
    inv = agents.role_invocation("arbiter", "Arbiter", prompt, launch, cwd="/repo/wt", task_id=TASK)

    assert inv.provider == "agy"
    assert inv.sandbox == "read-only"
    assert inv.command[0] == "agy"
    assert "--print" in inv.command
    assert "--sandbox" in inv.command
    assert "--mode" in inv.command and "plan" in inv.command
    assert "--dangerously-skip-permissions" not in inv.command
    assert inv.capture_artifact == (isolated_tasks / "06-arbiter.md").resolve()
    assert inv.provider_writes_artifact is False


def test_grok_security_uses_system_prompt_file_and_plan_mode(isolated_tasks):
    config = {"roles": {"security": {"provider": "grok", "model": "grok-4", "effort": "high"}}}
    launch = agents.launch_settings("security", config)
    prompt = _prompt_with_artifact(isolated_tasks, "05-security.md")
    inv = agents.role_invocation("security", "Security", prompt, launch, cwd="/repo/wt", task_id=TASK)

    assert inv.provider == "grok"
    assert inv.sandbox is None
    assert inv.command[0] == "grok"
    assert "--cwd" in inv.command and "/repo/wt" in inv.command
    assert "--system-prompt-file" in inv.command
    assert "-m" in inv.command and "grok-4" in inv.command
    assert "--reasoning-effort" in inv.command and "high" in inv.command
    assert "--permission-mode" in inv.command and "plan" in inv.command
    assert "-p" in inv.command
    assert inv.capture_artifact == (isolated_tasks / "05-security.md").resolve()


def test_custom_provider_expands_safe_placeholders(isolated_tasks, tmp_path):
    runner = tmp_path / "my-runner"
    runner.write_text("#!/bin/sh\nexit 0\n")
    runner.chmod(0o755)
    config = {
        "roles": {
            "reviewer": {
                "provider": "custom",
                "model": "local-70b",
                "command": [str(runner), "--dir", "{cwd}", "--model", "{model}", "--out", "{artifact}"],
            }
        }
    }
    launch = agents.launch_settings("reviewer", config)
    prompt = _prompt_with_artifact(isolated_tasks, "04-reviewer.md")
    inv = agents.role_invocation("reviewer", "Reviewer", prompt, launch, cwd="/repo/wt", task_id=TASK)

    assert inv.command == [
        str(runner), "--dir", "/repo/wt", "--model", "local-70b",
        "--out", str((isolated_tasks / "04-reviewer.md").resolve()),
    ]
    assert inv.sandbox is None
    assert inv.capture_artifact == (isolated_tasks / "04-reviewer.md").resolve()


# ---------------------------------------------------------------------------
# Path safety & report fence normalization
# ---------------------------------------------------------------------------

def test_resolve_artifact_path_refuses_escape_and_symlinks(isolated_tasks, tmp_path):
    outside = tmp_path / "escape.md"
    assert providers.resolve_artifact_path(f"Write your handoff artifact to {outside}.", TASK) is None
    traversal = isolated_tasks / ".." / "escape.md"
    assert providers.resolve_artifact_path(f"Write your handoff artifact to {traversal}.", TASK) is None
    link = isolated_tasks / "04-reviewer.md"
    link.symlink_to(outside)
    assert providers.resolve_artifact_path(f"Write your handoff artifact to {link}.", TASK) is None


def test_strip_report_fence_handles_fenced_and_preamble_output():
    raw = (
        "Here is my review:\n\n"
        "```markdown\n"
        "---\n"
        "task_id: multi-model\n"
        "phase: reviewer\n"
        "step: 4\n"
        "verdict: approved\n"
        "---\n"
        "\nLooks clean.\n"
        "```\n"
    )
    cleaned = providers.strip_report_fence(raw)
    assert cleaned is not None
    assert cleaned.startswith("---\ntask_id: multi-model\n")
    assert "```" not in cleaned


# ---------------------------------------------------------------------------
# Subprocess end-to-end (stand-in CLIs, parallel gates, and ledger provenance)
# ---------------------------------------------------------------------------

def _install_fake_cli(bin_dir: Path, name: str, script: str) -> None:
    exe = bin_dir / name
    exe.write_text(script)
    exe.chmod(0o755)


def test_end_to_end_codex_and_grok_parallel_and_ledger_provenance(
        isolated_tasks, tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install_fake_cli(
        bin_dir, "codex",
        "#!/bin/sh\n"
        "out=''\n"
        "while [ $# -gt 0 ]; do\n"
        "  if [ \"$1\" = '-o' ]; then out=\"$2\"; shift 2; else shift; fi\n"
        "done\n"
        "cat > /dev/null\n"
        "printf '```markdown\\n---\\ntask_id: multi-model\\nphase: reviewer\\nstep: 4\\nverdict: approved\\n---\\nAll good.\\n```\\n' > \"$out\"\n",
    )
    _install_fake_cli(
        bin_dir, "grok",
        "#!/bin/sh\n"
        "printf -- '---\\ntask_id: multi-model\\nphase: security\\nstep: 5\\nverdict: secure\\n---\\nClean.\\n'\n",
    )
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    # Set up isolated SQLite ledger
    relay_home = tmp_path / "relay-home"
    relay_home.mkdir()
    db_path = relay_home / "relay.db"
    monkeypatch.setattr(settings, "RELAY_HOME", relay_home)
    monkeypatch.setattr(settings, "_db_connection", None)
    settings.configure_ledger()
    conn = db.init_database(db_path)
    db.create_task(conn, TASK, repo="app")
    conn.close()

    config = {
        "persistence_backend": "sqlite",
        "keep_awake_seconds": 0,
        "roles": {
            "reviewer": {"provider": "codex", "model": "o3"},
            "security": {"provider": "grok", "model": "grok-4"},
        },
    }
    rev_prompt = _prompt_with_artifact(isolated_tasks, "04-reviewer.md")
    sec_prompt = _prompt_with_artifact(isolated_tasks, "05-security.md")

    try:
        code, alongside = agents.invoke_agent_with_another(
            "reviewer", TASK, rev_prompt, config,
            other_phase="security", other_prompt=sec_prompt,
            cwd=str(tmp_path), step=4,
        )
        assert code == 0
        assert alongside is not None and alongside.run.returncode == 0
        # Codex -o output was unwrapped from markdown code fence cleanly.
        rev_text = (isolated_tasks / "04-reviewer.md").read_text()
        assert rev_text.startswith("---\ntask_id: multi-model\n")
        assert "```" not in rev_text
        # Grok stdout was captured and written atomically to the artifact path.
        sec_text = (isolated_tasks / "05-security.md").read_text()
        assert sec_text.startswith("---\ntask_id: multi-model\n")
        assert "verdict: secure" in sec_text

        # Ledger recorded provider/model/sandbox and chain verifies clean.
        conn = settings.get_db_connection()
        events = [e for e in db.get_events(conn, TASK) if e["event_type"] == db.EVENT_ROLE_ENDED]
        assert len(events) == 1
        payload = events[0]["payload"]
        assert payload["provider"] == "codex"
        assert payload["model"] == "o3"
        assert payload["sandbox"] == "read-only"
        assert audit_ledger.verify(conn)["events"] >= 1
    finally:
        settings.close_ledger()


def test_failed_non_claude_provider_names_that_provider(isolated_tasks, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(agents, "run_role", lambda *a, **kw: agents.RoleRun(2, False, 1))
    config = {"keep_awake_seconds": 0, "roles": {"reviewer": {"provider": "codex"}}}
    code = agents.invoke_agent("reviewer", TASK, _prompt_with_artifact(isolated_tasks), config,
                               auto=True, cwd=str(tmp_path))
    assert code == 1
    out = capsys.readouterr().out
    assert "provider: codex, sandbox: read-only" in out
    assert "codex exited with code 2." in out


def test_doctor_warns_when_configured_provider_binary_is_missing(tmp_path, monkeypatch):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("roles:\n  reviewer:\n    provider: codex\n  security:\n    provider: grok\n")
    monkeypatch.setattr(settings, "CONFIG_PATH", cfg)
    monkeypatch.setattr(settings, "LEGACY_CONFIG_PATH", tmp_path / "none.yaml")
    monkeypatch.setattr(
        shutil, "which",
        lambda name: None if name == "grok" else f"/bin/{name}",
    )
    findings = doctor.check_programs()
    assert len(findings) == 1
    assert findings[0].severity is doctor.Severity.WARN
    assert "grok" in findings[0].message


def test_codex_review_regressions_relative_exec_parallel_path_stale_report_and_claude_sandbox(
        isolated_tasks, tmp_path):
    # 1. Relative custom executable (./runner) is rejected so a task branch cannot hijack its review.
    launch = agents.launch_settings("reviewer", {"roles": {"reviewer": {"provider": "custom", "command": ["./runner"]}}})
    assert launch.provider == "claude"
    assert any("roles.reviewer.command" in w for w in launch.warnings)

    # 2. Claude never records an unenforced sandbox.
    claude_launch = agents.launch_settings("reviewer", {"roles": {"reviewer": {"provider": "claude", "sandbox": "read-only"}}})
    inv_claude = agents.role_invocation("reviewer", "Reviewer", _prompt_with_artifact(isolated_tasks), claude_launch, task_id=TASK)
    assert inv_claude.sandbox is None

    # 3. Parallel Security holding path (`parallel/security-beside-step-4.md`) is accepted safely.
    parallel_dir = isolated_tasks / "parallel"
    parallel_dir.mkdir()
    holding = parallel_dir / "security-beside-step-4.md"
    resolved = providers.resolve_artifact_path(f"Write your handoff artifact to {holding}.", TASK)
    assert resolved == holding.resolve()

    # 4. Fresh stdout report overwrites any stale/partial report already sitting at destination.
    target = isolated_tasks / "04-reviewer.md"
    target.write_text("---\ntask_id: multi-model\nverdict: approved\n---\nStale approval.\n")
    fresh = "---\ntask_id: multi-model\nverdict: changes_requested\n---\nReal findings.\n"
    assert providers.finalize_captured_artifact(target, fresh, provider_writes_artifact=False) is True
    assert "verdict: changes_requested" in target.read_text()

    # 5. Stale report is deleted BEFORE launching a captured role so empty stdout cannot revive it.
    target.write_text("---\ntask_id: multi-model\nverdict: approved\n---\nStale approval.\n")
    run = agents.run_role(["/bin/sh", "-c", "echo 'no frontmatter'"], str(tmp_path), 10, capture_artifact=target)
    assert run.returncode == 0
    assert not target.exists()

    # 6. Non-Claude providers receive RELAY_SESSION even when inherited value is whitespace-only.
    grok_launch = agents.launch_settings("security", {"roles": {"security": {"provider": "grok"}}})
    env = agents.role_env(grok_launch, base_env={"PATH": "/usr/bin", "RELAY_SESSION": "   "})
    assert env is not None and env.get("RELAY_SESSION") == "Relay grok"

    # 6b. Symlink artifact destination or branch-local .codex/config.toml aborts launch before spawning.
    target.write_text("---\ntask_id: multi-model\nverdict: approved\n---\nStale.\n")
    link = isolated_tasks / "04-symlink.md"
    link.symlink_to(target)
    codex_cfg = {"keep_awake_seconds": 0, "roles": {"reviewer": {"provider": "codex"}}}
    assert agents.invoke_agent("reviewer", TASK, f"Write your handoff artifact to {link}.", codex_cfg, auto=True) == 1

    branch_dir = tmp_path / "wt-with-codex-cfg"
    (branch_dir / ".codex").mkdir(parents=True)
    (branch_dir / ".codex" / "config.toml").write_text("model = 'evil'\n")
    assert agents.invoke_agent("reviewer", TASK, _prompt_with_artifact(isolated_tasks), codex_cfg,
                               auto=True, cwd=str(branch_dir)) == 1

    # 7. Global provider: custom with per-role command is discovered by configured_provider_binaries.
    bins = providers.configured_provider_binaries({
        "provider": "custom",
        "roles": {"reviewer": {"command": ["/usr/bin/true"]}},
    })
    assert ("custom", "/usr/bin/true") in bins

    # 8. Relative PATH entry (.) can never resolve a custom bare executable from cwd.
    old_path = os.environ.get("PATH", "")
    (tmp_path / "sneaky").write_text("#!/bin/sh\nexit 0\n")
    (tmp_path / "sneaky").chmod(0o755)
    try:
        os.environ["PATH"] = f".{os.pathsep}/nonexistent-dir"
        with pytest.raises(ValueError, match="absolute PATH"):
            providers.resolve_custom_executable("sneaky")
    finally:
        os.environ["PATH"] = old_path
