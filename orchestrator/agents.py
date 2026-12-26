"""Running an agent for a phase: building its prompt and invoking it (or
printing the command).

Under --auto each role runs with the model, effort, permission mode and
time limit Relay's own config gives it (launch_settings), in a process
group of its own, so a role that runs past its limit is stopped with
every process it started.
"""

import os
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import yaml

import arbiter
import awake
import base_trust
import db
import providers
import report_reader
import practices
import role_context
import run_state
import settings
import stop_signals
from printable import printable
from settings import _resolve_repo_path, _task_cwd, load_yaml


# ---------------------------------------------------------------------------
# Agent invocation
# ---------------------------------------------------------------------------

# The phases whose reports rate their findings.
RATING_PHASES = ("reviewer", "tester", "security")

# The name `claude --agent` is given for each phase Relay dispatches under
# --auto. Claude Code finds a role by the `name:` line of its file, so each
# value must equal that line in agents/<phase>.md; tests/test_agent_dispatch.py
# reads the real files and fails when one differs. The legacy `pentest` phase
# has no role file and so no entry: Relay refuses to start it automatically.
AGENT_NAMES = {
    "designer": "Designer",
    "architect": "Architect",
    "builder": "Builder",
    "reviewer": "Reviewer",
    "tester": "Tester",
    "security": "Security",
    "ops": "Ops",
    "arbiter": "Arbiter",
}


# What `claude --permission-mode` and `claude --effort` accept, as
# `claude --help` lists them at Claude Code 2.1.330. A newer Claude Code may
# accept more; a value outside these is refused with a warning.
PERMISSION_MODES = ("acceptEdits", "auto", "bypassPermissions", "manual", "dontAsk", "plan")
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")

# Every role runs in the mode that never asks, because a question under
# --print cannot be answered. The roles that only write reports keep Bash,
# which their Write hook does not check, so only their role files' words
# keep them read-only through the shell.
DEFAULT_PERMISSION_MODES = {phase: "bypassPermissions" for phase in AGENT_NAMES}

# Roles handed every report in step order instead of the curated list
# (role_context.reading_list). The Arbiter reads the whole loop with fresh
# eyes, so it is handed all of it.
FULL_HISTORY_PHASES: frozenset = frozenset({"arbiter"})

# How long a stopped role's process group has to exit after TERM before KILL.
STOP_GRACE_SECONDS = 10

# The settings a role may have under `roles:` in Relay's config.
ROLE_SETTING_KEYS = (
    "provider", "sandbox", "command",
    "model", "effort", "timeout_seconds", "permission_mode", "autocompact_pct",
)

# What reading a task's events raises when one payload is not the JSON
# object expected; only a hand-edited ledger holds such a row.
_EVENTS_UNREADABLE = (ValueError, RecursionError, TypeError, AttributeError)


def rating_line(phase: str) -> str:
    """What the prompt of a phase that rates its findings says about
    ratings; empty for any other phase. The role file defines the ratings
    and gives the verdict for each, so this names them and says no more."""
    if phase not in RATING_PHASES:
        return ""
    *earlier, last = (f"`{severity}`" for severity in report_reader.SEVERITIES)
    return (f"Rate every finding {', '.join(earlier)} or {last}, as your agent definition "
            f"defines them, and tag its origin `introduced`, `pre-existing` or `uncertain` against "
            f"the base. The highest rating among your `introduced` and `uncertain` findings "
            f"decides your verdict, except where your agent definition says otherwise.")


def _stopped_steps(task_id: str, config: dict | None) -> frozenset:
    """The steps whose role the time limit stopped; none when they cannot
    be read."""
    if config is None:
        return frozenset()
    try:
        return frozenset(stop["step"] for stop in read_time_limit_stops(task_id, config))
    except _EVENTS_UNREADABLE:
        return frozenset()


def build_prompt(phase: str, task_id: str, step: int, artifact_name: str,
                 state: dict | None = None, *, config: dict | None = None,
                 answers: tuple[str, ...] = ()) -> str:
    """Build the prompt to send to the agent. `answers` are the paths of
    the reports this round answers; `config` lets the reading list leave
    out a report written in a step the time limit stopped."""
    task_dir = settings.TASKS_DIR / task_id
    output_path = f"{task_dir}/{artifact_name}"
    reading = role_context.reading_list(
        task_dir, task_dir / "brief.md", artifact_name, answers=answers,
        full_history=phase in FULL_HISTORY_PHASES, stopped_steps=_stopped_steps(task_id, config))

    base = (
        f"You are executing phase '{phase}' for task '{task_id}'.\n\n"
        f"Follow your agent definition exactly.\n\n"
        f"{reading}\n\n"
        f"Write your handoff artifact to {output_path}.\n\n"
        f"IMPORTANT: Your artifact MUST begin with YAML frontmatter in this exact format:\n"
        f"---\n"
        f"task_id: {task_id}\n"
        f"phase: {phase}\n"
        f"step: {step}\n"
        f"date: {datetime.now().strftime('%Y-%m-%d')}\n"
        f"verdict: <your verdict>\n"
        f"---\n\n"
        f"Use the verdict values defined in your agent definition. "
        f"The orchestrator reads this frontmatter to route the workflow."
    )
    if rating_line(phase):
        base += f"\n\n{rating_line(phase)}"

    # Tell the agent where code work must happen: the checkout `relay start`
    # recorded, on the task's own branch.
    work_dir = _task_cwd(state) if state else None
    if work_dir:
        loc = (
            f"\n\nAll code changes for this task must be made in this working directory:\n"
            f"  {work_dir}\n"
        )
        branch = state.get("branch") if state else None
        if branch:
            loc += f"This is a dedicated git worktree on branch '{branch}'"
            loc += _based_on(state)
            loc += ". Do not edit the repo anywhere else.\n"
        base += loc

    base += _practices(phase, state)

    if phase == "ops" and state:
        addendum = _ops_addendum(state)
        if addendum:
            addendum_file, text = addendum
            base += (
                f"\n\n# Project-specific deploy context\n"
                f"The following is from the target repo's {addendum_file}:\n\n"
                f"{text}"
            )

    return base


def _based_on(state: dict) -> str:
    """What the location line says of the base: its name and the commit
    Relay confirmed for it, which every role reads the threat model at.
    The name is the owner's, shown through printable() all the same."""
    if not base_trust.has_base(state):
        return ""
    name = printable(state["base"], base_trust.NAME_LIMIT)
    commit = base_trust.trusted_commit(state)
    if commit is None:
        return f" (based on '{name}'; Relay has no confirmed commit for it)"
    return f" (based on '{name}' at {commit})"


def _committed_text(repo_path, commit: str, relative_path: str) -> str | None:
    """The UTF-8 text of the file at `relative_path` in `commit` (a commit
    id), or None when there is no such file there (a folder, a path out of
    the repo) or it is not UTF-8. Git reads the commit, never the working
    tree, so no checkout's branch can change it."""
    try:
        shown = subprocess.run(["git", "cat-file", "blob", f"{commit}:{relative_path}"],
                               cwd=repo_path, capture_output=True)
    except OSError:
        return None
    if shown.returncode != 0:
        return None
    try:
        return shown.stdout.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _practices(phase: str, state: dict | None) -> str:
    """The project's practices for this role (practices.py), read in the
    registered repo at the base commit Relay confirmed, like the Ops addendum."""
    commit = base_trust.trusted_commit(state) if state else None
    if commit is None or not state.get("repo") or not settings.REGISTRY_PATH:
        return ""
    repo_path = _resolve_repo_path(state["repo"])
    return practices.for_role(phase, repo_path, commit, _task_cwd(state)) if repo_path else ""


def _ops_addendum(state: dict) -> tuple[str, str] | None:
    """(file name, text) of the repo's Ops addendum: the file its
    `.relay.yaml` names as `ops_addendum`, both read in the registered repo
    at the base commit Relay confirmed for the task (base_trust.py), so a
    task's branch cannot plant either, wherever the task builds, and no ref
    of any name (a tag, a case twin of the base) can stand in for the base.
    None when there is none, the task has no confirmed base commit, or
    either file cannot be read safely.
    The text is pasted word for word: a prompt-injection surface
    docs/known-limits.md records."""
    base_commit = base_trust.trusted_commit(state)
    if base_commit is None or not state.get("repo") or not settings.REGISTRY_PATH:
        return None
    repo_path = _resolve_repo_path(state["repo"])
    if not repo_path:
        return None
    config_text = _committed_text(repo_path, base_commit, ".relay.yaml")
    if config_text is None:
        return None
    try:
        repo_config = load_yaml(config_text)
    except yaml.YAMLError:
        return None
    addendum_file = repo_config.get("ops_addendum") if isinstance(repo_config, dict) else None
    if not isinstance(addendum_file, str) or not addendum_file:
        return None
    text = _committed_text(repo_path, base_commit, addendum_file)
    return (addendum_file, text) if text is not None else None


def _earlier_builds(state: dict, step: int) -> int:
    """How many Builder steps the task's history has before `step`. A fix
    report is numbered by this, not by the count of automatic rounds, so the
    report after a send-back is named like any other fix."""
    return sum(1 for entry in state.get("history") or []
               if isinstance(entry, dict) and entry.get("phase") == "builder"
               and isinstance(entry.get("step"), int) and entry["step"] < step)


def artifact_name(phase: str, step: int, state: dict) -> str:
    """Generate artifact filename."""
    retries = state.get("retries", {})
    retry_count = retries.get(phase, 0)

    fix_number = _earlier_builds(state, step) if phase == "builder" else 0

    if fix_number > 0:
        return f"{step:02d}-builder-fix-{fix_number}.md"
    elif phase == "reviewer" and retry_count > 0:
        return f"{step:02d}-reviewer-pass-{retry_count + 1}.md"
    elif phase == "tester" and retry_count > 0:
        return f"{step:02d}-tester-pass-{retry_count + 1}.md"
    else:
        return f"{step:02d}-{phase}.md"


# ---------------------------------------------------------------------------
# The prompt a step was handed, kept so the step can be started again
# ---------------------------------------------------------------------------

PROMPTS_FOLDER = "prompts"


def prompt_path(task_id: str, step: int) -> Path:
    return settings.TASKS_DIR / task_id / PROMPTS_FOLDER / f"{step:02d}.md"


def keep_prompt(task_id: str, step: int | None, prompt: str) -> None:
    """Save what a step's role is told. A prompt is built from the ledger as
    it was when the step was handed out, so it cannot be worked out again
    later. Not being able to save it never stops the step."""
    if not isinstance(step, int):
        return
    path = prompt_path(task_id, step)
    try:
        path.parent.mkdir(exist_ok=True)
        if path.parent.is_symlink():
            raise OSError(f"{path.parent} is a link")
        # Written beside it and moved into place, so a link left there is replaced and never followed.
        descriptor, written = tempfile.mkstemp(dir=path.parent, prefix=".prompt-")
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(prompt)
        os.replace(written, path)
    except OSError as problem:
        print(f"  Relay could not save this step's prompt ({problem}); "
              f"`relay resume` will not be able to start it again.")


def kept_prompt(task_id: str, step: int) -> str | None:
    path = prompt_path(task_id, step)
    if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
        return None
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


# ---------------------------------------------------------------------------
# What a role runs with under --auto
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class LaunchSettings:
    """What one role runs with under --auto. `warnings` are the config
    values that were refused, one line each, for the caller to print."""
    model: str | None
    effort: str | None
    permission_mode: str
    timeout_seconds: int
    warnings: tuple[str, ...]
    # Where the time limit came from: the config key that set it, or
    # DEFAULT_LIMIT_SOURCE. Named when the limit stops the role.
    timeout_source: str = ""
    # Optional context percentage (1-100) passed via CLAUDE_AUTOCOMPACT_PCT_OVERRIDE.
    autocompact_pct: int | None = None
    # CLI provider that executes this role: claude (default), codex, agy, grok, custom.
    provider: str = providers.DEFAULT_PROVIDER
    # Sandbox mode for the provider (read-only, workspace-write, danger-full-access).
    sandbox: str | None = None
    # Argv template list when provider == "custom".
    custom_command: tuple[str, ...] | None = None
    # Non-None when this configuration cannot be launched safely (e.g., Codex Builder
    # without danger-full-access) and Relay must refuse instead of falling back.
    blocked_reason: str | None = None


def _is_whole_seconds(value) -> bool:
    # Python: bool is a kind of int, so it is ruled out by name.
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _is_autocompact_pct(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 100


def _is_custom_command(value) -> bool:
    return (isinstance(value, list) and len(value) > 0
            and all(isinstance(part, str) and part.strip() != "" for part in value)
            and providers.is_safe_custom_executable(value[0]))


def _own_settings(phase: str, config: dict, warnings: list[str]) -> dict:
    """This role's entry under `roles:`, after warning about every entry
    and key Relay does not know. {} when it has none."""
    roles = config.get("roles") or {}
    if not isinstance(roles, dict):
        warnings.append(f"Warning: roles must be a mapping of role names to settings "
                        f"(found {roles!r}); ignored.")
        return {}
    for name in roles:
        if name not in AGENT_NAMES:
            warnings.append(f"Warning: roles.{name} is not one of Relay's roles "
                            f"({', '.join(AGENT_NAMES)}); ignored.")
    own = roles.get(phase)
    if own is None:
        return {}
    if not isinstance(own, dict):
        warnings.append(f"Warning: roles.{phase} must be a mapping of settings "
                        f"(found {own!r}); ignored.")
        return {}
    for key in own:
        if key not in ROLE_SETTING_KEYS:
            warnings.append(f"Warning: roles.{phase}.{key} is not a setting Relay knows "
                            f"({', '.join(ROLE_SETTING_KEYS)}); ignored.")
    return own


def _first_valid(candidates: list[tuple[str, object]], is_valid, rule: str,
                 fallback, warnings: list[str]):
    """The first set candidate that is valid, else `fallback`. Each
    candidate is (its name in the config, its value); a value that is set
    but not valid is warned about and the next one is tried."""
    for position, (name, value) in enumerate(candidates):
        if value is None:
            continue
        if is_valid(value):
            return value
        later = next((later_value for _, later_value in candidates[position + 1:]
                      if later_value is not None and is_valid(later_value)), fallback)
        shown = "the default" if later is None else later
        warnings.append(f"Warning: {name} must be {rule} (found {value!r}). Using {shown}.")
    return fallback


DEFAULT_LIMIT_SOURCE = "Relay's default"


def _timeout_source(phase: str, own: dict, config: dict) -> str:
    """The config key the role's time limit came from, as launch_settings
    chooses it: the role's own, then the global one, then the default."""
    if _is_whole_seconds(own.get("timeout_seconds")):
        return f"roles.{phase}.timeout_seconds"
    if _is_whole_seconds(config.get("agent_timeout_seconds")):
        return "agent_timeout_seconds"
    return DEFAULT_LIMIT_SOURCE


def launch_settings(phase: str, config: dict) -> LaunchSettings:
    """The model, effort, permission mode and time limit `phase` runs with
    under --auto. A role's own value under `roles:` wins; an unset one falls
    back to the global value, and then to Claude's own default (model and
    effort) or Relay's (permission mode and time limit). Pure: refused
    values come back as warnings, nothing is printed."""
    warnings: list[str] = []
    own = _own_settings(phase, config, warnings)
    model = _first_valid(
        [(f"roles.{phase}.model", own.get("model")), ("model", config.get("model") or None)],
        lambda value: isinstance(value, str) and value.strip() != "", "a model name",
        None, warnings)
    effort = _first_valid(
        [(f"roles.{phase}.effort", own.get("effort")), ("effort", config.get("effort"))],
        lambda value: value in EFFORT_LEVELS, f"one of {', '.join(EFFORT_LEVELS)}",
        None, warnings)
    permission_mode = _first_valid(
        [(f"roles.{phase}.permission_mode", own.get("permission_mode"))],
        lambda value: value in PERMISSION_MODES, f"one of {', '.join(PERMISSION_MODES)}",
        DEFAULT_PERMISSION_MODES[phase], warnings)
    timeout_seconds = _first_valid(
        [(f"roles.{phase}.timeout_seconds", own.get("timeout_seconds")),
         (f"agent_timeout_seconds (for {phase})", config.get("agent_timeout_seconds"))],
        _is_whole_seconds, "a whole number of seconds above 0",
        settings.DEFAULT_AGENT_TIMEOUT_SECONDS, warnings)
    autocompact_pct = _first_valid(
        [(f"roles.{phase}.autocompact_pct", own.get("autocompact_pct")),
         ("autocompact_pct", config.get("autocompact_pct"))],
        _is_autocompact_pct, "a whole percentage from 1 to 100",
        None, warnings)
    provider = _first_valid(
        [(f"roles.{phase}.provider", own.get("provider")),
         ("provider", config.get("provider"))],
        lambda value: value in providers.PROVIDERS, f"one of {', '.join(providers.PROVIDERS)}",
        providers.DEFAULT_PROVIDER, warnings)
    sandbox = _first_valid(
        [(f"roles.{phase}.sandbox", own.get("sandbox")),
         ("sandbox", config.get("sandbox"))],
        lambda value: value in providers.SANDBOX_MODES,
        f"one of {', '.join(providers.SANDBOX_MODES)}",
        None, warnings)
    raw_command = _first_valid(
        [(f"roles.{phase}.command", own.get("command")),
         ("command", config.get("command"))],
        _is_custom_command, "a non-empty list of command strings",
        None, warnings)
    custom_command = tuple(raw_command) if raw_command is not None else None
    if provider == "custom" and custom_command is None:
        warnings.append(
            f"Warning: roles.{phase}.provider is 'custom' without a valid command list; "
            f"using {providers.DEFAULT_PROVIDER}.")
        provider = providers.DEFAULT_PROVIDER
    blocked_reason: str | None = None
    if provider == "codex" and phase == "builder" and sandbox != "danger-full-access":
        blocked_reason = (
            "Codex workspace-write blocks git commits required by Builder. "
            "Set roles.builder.sandbox: danger-full-access to allow Codex Builder, "
            "or choose another provider for builder in Relay's config."
        )
    if sandbox is not None and provider in ("claude", "grok", "custom"):
        warnings.append(
            f"Warning: roles.{phase}.sandbox ({sandbox!r}) is not enforced by provider "
            f"{provider!r}; ignored.")
        sandbox = None
    return LaunchSettings(model, effort, permission_mode, timeout_seconds, tuple(warnings),
                          _timeout_source(phase, own, config), autocompact_pct,
                          provider, sandbox, custom_command, blocked_reason)


def role_env(launch: LaunchSettings, base_env: dict[str, str] | None = None) -> dict[str, str] | None:
    """Process environment for a role subprocess, or None to inherit unchanged.
    What a role records did not come by way of the dashboard that started it,
    and non-Claude providers always receive RELAY_SESSION so any Relay command
    they invoke is marked as coming from an agent session, never an owner."""
    env = dict(os.environ if base_env is None else base_env)
    non_claude = launch.provider != providers.DEFAULT_PROVIDER
    if launch.autocompact_pct is None and "RELAY_VIA" not in env and not non_claude:
        return None
    env.pop("RELAY_VIA", None)
    if non_claude and not env.get("RELAY_SESSION", "").strip():
        env["RELAY_SESSION"] = f"Relay {launch.provider}"
    if launch.autocompact_pct is not None:
        env["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"] = str(launch.autocompact_pct)
    return env


def time_limit_note(launch: LaunchSettings) -> str:
    """What a role started under --auto is told of its limit. A role that
    does not know it can spend the whole time on checks and be stopped
    before it has written its report."""
    return (f"\n\nTIME LIMIT: Relay stops you {_minutes_or_seconds(launch.timeout_seconds, ' minutes', ' seconds')} "
            f"after you start, finished or not, and a step without a finished report has to be run again. "
            f"Do the checks that matter most first, and leave time to write the report. "
            f"When Relay's own test run for this commit is given above, use its result: run only tests it does "
            f"not cover or that you broke on purpose, not the whole suite again. "
            f"Say in the report what you did not get to.")


def claude_command(agent_name: str, prompt: str, launch: LaunchSettings) -> list[str]:
    """The `claude` command line for one role: the agent, the prompt with
    its time limit and the model, then the effort and the permission mode."""
    command = ["claude", "--agent", agent_name, "--print", prompt + time_limit_note(launch)]
    if launch.model:
        command += ["--model", launch.model]
    if launch.effort:
        command += ["--effort", launch.effort]
    return command + ["--permission-mode", launch.permission_mode]


def role_invocation(phase: str, agent_name: str, prompt: str, launch: LaunchSettings, *,
                    cwd: str | None = None, task_id: str | None = None) -> providers.PreparedInvocation:
    """Build the provider command and I/O plan for `phase` under --auto."""
    if launch.provider == providers.DEFAULT_PROVIDER:
        providers.resolve_artifact_path(prompt, task_id, strict_symlink=True)
        return providers.PreparedInvocation(
            provider=providers.DEFAULT_PROVIDER,
            command=claude_command(agent_name, prompt, launch),
            sandbox=None,
        )
    return providers.build_invocation(
        phase, agent_name, prompt + time_limit_note(launch), launch,
        cwd=cwd, task_id=task_id,
    )


def _minutes_or_seconds(seconds: int, minute_word: str, second_word: str) -> str:
    """`120 min` or `90 s` (or the words given for each): minutes when the
    limit is a whole number of them."""
    if seconds % 60 == 0:
        return f"{seconds // 60}{minute_word}"
    return f"{seconds}{second_word}"


def limit_in_words(seconds) -> str:
    """The limit as a sentence names it: "120-minute", or "90-second"; just
    "time" for a limit a hand-edited ledger left unreadable."""
    if not _is_whole_seconds(seconds):
        return "time"
    return _minutes_or_seconds(seconds, "-minute", "-second")


def _launch_line(phase: str, launch: LaunchSettings) -> str:
    compact = f", compact at {launch.autocompact_pct}%" if launch.autocompact_pct is not None else ""
    if launch.provider == providers.DEFAULT_PROVIDER and launch.sandbox is None:
        return (f"Invoking @{phase} automatically (model: {launch.model or 'default'}, "
                f"effort: {launch.effort or 'default'}, permission: {launch.permission_mode}, "
                f"limit {_minutes_or_seconds(launch.timeout_seconds, ' min', ' s')}{compact})...")
    eff_sandbox = providers.effective_sandbox(phase, launch.provider, launch.sandbox)
    sandbox_part = f", sandbox: {eff_sandbox}" if eff_sandbox else ""
    return (f"Invoking @{phase} automatically (provider: {launch.provider}{sandbox_part}, "
            f"model: {launch.model or 'default'}, effort: {launch.effort or 'default'}, "
            f"limit {_minutes_or_seconds(launch.timeout_seconds, ' min', ' s')}{compact})...")


# ---------------------------------------------------------------------------
# Running a role with a time limit
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RoleRun:
    """How a role's run ended: its exit code (None when it was stopped),
    whether the time limit stopped it, and how long it ran, in seconds."""
    returncode: int | None
    timed_out: bool
    ran_seconds: int


def _signal_group(group: int, signal_number: int) -> None:
    try:
        os.killpg(group, signal_number)
    except (ProcessLookupError, PermissionError):
        pass  # every process in the group has already gone; macOS says "not permitted" while one is still a zombie


def _stop_group(role: subprocess.Popen) -> None:
    """Stop the role's whole process group: TERM, a grace period, then KILL
    whatever is left, so a child that ignores TERM still goes once the
    role itself has exited."""
    _signal_group(role.pid, signal.SIGTERM)
    try:
        role.wait(timeout=STOP_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        pass
    _signal_group(role.pid, signal.SIGKILL)
    role.wait()


def _stop_group_whatever_comes(role: subprocess.Popen) -> None:
    """_stop_group with stop_signals.STOP_IGNORES_SIGNALS ignored from here on, so a
    signal during the grace cannot leave the role running. Inside
    stop_signals.raised(), whose end puts Relay's handlers back."""
    stop_signals.ignore_from_here()
    _stop_group(role)


def _prepare_io(stdin_text: str | None, capture_stdout: bool, capture_artifact: Path | None = None):
    """Open anonymous temp files for stdin/stdout when needed so subprocess
    I/O never deadlocks on OS pipe buffers and leaves nothing behind on disk.
    Any pre-existing file at `capture_artifact` is cleared before launching;
    if it is a symlink or cannot be removed, raise OSError to abort launch so
    a stale approval can never survive an empty or failed capture."""
    if capture_artifact is not None:
        if capture_artifact.is_symlink():
            raise OSError(f"refusing to use symlink artifact destination: {capture_artifact}")
        capture_artifact.unlink(missing_ok=True)
    stdin_file = None
    stdout_file = None
    if stdin_text is not None:
        stdin_file = tempfile.TemporaryFile(mode="w+b")
        stdin_file.write(stdin_text.encode("utf-8"))
        stdin_file.seek(0)
    if capture_stdout:
        stdout_file = tempfile.TemporaryFile(mode="w+b")
    return stdin_file, stdout_file


def _finish_io(stdin_file, stdout_file, returncode: int | None,
               capture_artifact: Path | None, provider_writes_artifact: bool) -> None:
    """Replay captured stdout to the terminal, write/normalize any captured
    artifact on exit 0, and close temp files."""
    captured_text: str | None = None
    try:
        if stdout_file is not None:
            stdout_file.seek(0)
            captured_text = stdout_file.read().decode("utf-8", errors="replace")
            if captured_text:
                sys.stdout.write(captured_text)
                sys.stdout.flush()
        if returncode == 0 and capture_artifact is not None:
            providers.finalize_captured_artifact(
                capture_artifact, captured_text,
                provider_writes_artifact=provider_writes_artifact,
            )
    finally:
        if stdin_file is not None:
            stdin_file.close()
        if stdout_file is not None:
            stdout_file.close()


def run_role(command: list[str], cwd: str | None, timeout_seconds: int, *,
             env: dict[str, str] | None = None, stdin_text: str | None = None,
             capture_artifact: Path | None = None,
             provider_writes_artifact: bool = False) -> RoleRun:
    """Run a role's command in a process group of its own and wait up to
    `timeout_seconds` for it. Past that, or on an interrupt (Ctrl-C now
    reaches Relay, not the role), the whole group is stopped. So it is
    when Relay gets SIGHUP or SIGTERM, which the role, in a session of
    its own, does not get: Relay then ends by that signal, as it would
    have without a role running."""
    started = time.monotonic()
    ending_signal = None
    capture_stdout = capture_artifact is not None and not provider_writes_artifact
    stdin_file, stdout_file = _prepare_io(stdin_text, capture_stdout, capture_artifact)
    popen_kwargs: dict = {"cwd": cwd, "env": env, "start_new_session": True}
    if stdin_file is not None:
        popen_kwargs["stdin"] = stdin_file
    if stdout_file is not None:
        popen_kwargs["stdout"] = stdout_file
    returncode = None
    try:
        with stop_signals.raised():
            role = subprocess.Popen(command, **popen_kwargs)
            try:
                returncode = role.wait(timeout=timeout_seconds)
            except subprocess.TimeoutExpired:
                _stop_group_whatever_comes(role)
                return RoleRun(None, True, int(time.monotonic() - started))
            except stop_signals.RelayStopped as stopped:
                _stop_group_whatever_comes(role)
                ending_signal = stopped.signal_number
            except BaseException:
                _stop_group_whatever_comes(role)
                raise
    finally:
        _finish_io(stdin_file, stdout_file, returncode, capture_artifact, provider_writes_artifact)
    if ending_signal is not None:
        os.kill(os.getpid(), ending_signal)  # with Relay's own handler back in place
        raise stop_signals.RelayStopped(ending_signal)  # reached only when that handler returns
    return RoleRun(returncode, False, int(time.monotonic() - started))


# How often run_roles_together looks at the roles it is waiting for.
POLL_SECONDS = 0.2


@dataclass(frozen=True)
class RoleLaunch:
    """One role to run beside another: its command, folder, time limit, and optional env/IO."""
    command: list[str]
    cwd: str | None
    timeout_seconds: int
    env: dict[str, str] | None = None
    stdin_text: str | None = None
    capture_artifact: Path | None = None
    provider_writes_artifact: bool = False


def _stop_groups_whatever_comes(roles: list[subprocess.Popen]) -> None:
    """Stop every role's process group, with stop_signals.STOP_IGNORES_SIGNALS ignored
    from here on, as _stop_group_whatever_comes does for one."""
    stop_signals.ignore_from_here()
    _stop_each_group(roles)


def _stop_each_group(roles: list[subprocess.Popen]) -> None:
    """Stop every role's group, going on to the next even when stopping
    one raises."""
    if not roles:
        return
    try:
        _stop_group(roles[0])
    finally:
        _stop_each_group(roles[1:])


def run_roles_together(launches: list[RoleLaunch]) -> list[RoleRun]:
    """Run several roles at once, each in a process group of its own, and
    wait for all of them. Each has its own time limit, counted from the
    shared start: one that runs past it is stopped with every process it
    started while the others go on. An interrupt, SIGHUP or SIGTERM stops
    them all, as run_role does for one. Returns one RoleRun per launch, in
    the order given."""
    started = time.monotonic()
    ending_signal = None
    roles: list[subprocess.Popen] = []
    runs: list[RoleRun | None] = [None] * len(launches)
    io_pairs = [
        _prepare_io(launch.stdin_text,
                    launch.capture_artifact is not None and not launch.provider_writes_artifact,
                    launch.capture_artifact)
        for launch in launches
    ]
    try:
        with stop_signals.raised():
            try:
                for launch, (stdin_file, stdout_file) in zip(launches, io_pairs):
                    popen_kwargs: dict = {"cwd": launch.cwd, "env": launch.env, "start_new_session": True}
                    if stdin_file is not None:
                        popen_kwargs["stdin"] = stdin_file
                    if stdout_file is not None:
                        popen_kwargs["stdout"] = stdout_file
                    roles.append(subprocess.Popen(launch.command, **popen_kwargs))
                while any(run is None for run in runs):
                    for index, role in enumerate(roles):
                        if runs[index] is not None:
                            continue
                        returncode = role.poll()
                        if returncode is not None:
                            runs[index] = RoleRun(returncode, False, int(time.monotonic() - started))
                        elif time.monotonic() - started >= launches[index].timeout_seconds:
                            _stop_group(role)
                            runs[index] = RoleRun(None, True, int(time.monotonic() - started))
                    if any(run is None for run in runs):
                        time.sleep(POLL_SECONDS)
            except stop_signals.RelayStopped as stopped:
                _stop_groups_whatever_comes(roles)
                ending_signal = stopped.signal_number
            except BaseException:
                _stop_groups_whatever_comes(roles)
                raise
    finally:
        for launch, (stdin_file, stdout_file), run in zip(launches, io_pairs, runs):
            _finish_io(stdin_file, stdout_file, run.returncode if run is not None else None,
                       launch.capture_artifact, launch.provider_writes_artifact)
    if ending_signal is not None:
        os.kill(os.getpid(), ending_signal)  # with Relay's own handler back in place
        raise stop_signals.RelayStopped(ending_signal)  # reached only when that handler returns
    return runs


def _hold_awake(phase: str, task_id: str, config: dict):
    """Keep the machine awake while `phase` runs, and say so. Returns the
    task folder the hold is kept in."""
    task_dir = settings.TASKS_DIR / task_id
    seconds = config.get("keep_awake_seconds", awake.DEFAULT_SECONDS)
    # Python: bool is a kind of int, so it is ruled out by name.
    if isinstance(seconds, bool) or not isinstance(seconds, int) or seconds < 0:
        print(f"  Warning: keep_awake_seconds must be a whole number of seconds, 0 or more "
              f"(found {seconds!r}). Using {awake.DEFAULT_SECONDS}.")
        seconds = awake.DEFAULT_SECONDS
    if awake.hold(task_dir, seconds):
        print(f"  Keeping this Mac awake for up to {seconds // 60} minutes while {phase} runs "
              f"(a closed lid still sleeps it).")
    return task_dir


def _announce_launch(phase: str, launch: LaunchSettings, cwd: str | None) -> None:
    for warning in launch.warnings:
        print(f"  {warning}")
    print(f"\n  {_launch_line(phase, launch)}")
    if cwd:
        print(f"  Working directory: {cwd}")


@dataclass(frozen=True)
class AlongsideRun:
    """How the role started beside the step's own role ended, and the limit
    and runner provenance it had."""
    run: RoleRun
    limit_seconds: int
    limit_source: str
    provider: str | None = None
    model: str | None = None
    sandbox: str | None = None


def _record_the_end(task_id: str, phase: str, step: int | None, run: RoleRun, config: dict, *,
                    launch: LaunchSettings | None = None,
                    invocation: providers.PreparedInvocation | None = None) -> None:
    """The ledger's record that a role Relay started has ended. One the
    time limit stopped has a record of its own (time_limit_stop)."""
    if step is None or run.timed_out or not settings._sqlite_enabled(config):
        return
    provider = invocation.provider if invocation is not None else (launch.provider if launch else None)
    model = launch.model if launch is not None else None
    sandbox = invocation.sandbox if invocation is not None else (launch.sandbox if launch else None)
    db.record_role_ended(settings.get_db_connection(), task_id, phase=phase, step=step,
                         exit_code=run.returncode, ran_seconds=int(run.ran_seconds),
                         provider=provider, model=model, sandbox=sandbox)


def invoke_agent_with_another(phase: str, task_id: str, prompt: str, config: dict, *,
                              other_phase: str, other_prompt: str, cwd: str | None = None,
                              step: int | None = None) -> tuple[int, AlongsideRun | None]:
    """Under --auto, run the step's role and `other_phase` at the same
    time, in the same folder. The step's role is handled as invoke_agent
    handles it: its time limit blocks the task, and a failed start stops
    Relay. The other role never blocks the task: how it ended is returned
    for the caller to record. Returns (the exit code, the other role's
    run), or (1, None) when a role has no role file and nothing was started."""
    agent_name, other_name = AGENT_NAMES.get(phase), AGENT_NAMES.get(other_phase)
    if agent_name is None or other_name is None:
        missing = phase if agent_name is None else other_phase
        print(f"\n  Relay cannot start {missing} automatically: no role file is named for it. "
              f"Nothing was started.")
        return 1, None
    keep_prompt(task_id, step, prompt)
    launch, other_launch = launch_settings(phase, config), launch_settings(other_phase, config)
    for blocked in (launch.blocked_reason, other_launch.blocked_reason):
        if blocked:
            print(f"\n  Relay refused to start: {blocked} Nothing was started.")
            return 1, None
    task_dir = _hold_awake(phase, task_id, config)
    _announce_launch(phase, launch, cwd)
    _announce_launch(other_phase, other_launch, None)
    try:
        inv = role_invocation(phase, agent_name, prompt, launch, cwd=cwd, task_id=task_id)
        other_inv = role_invocation(other_phase, other_name, other_prompt, other_launch, cwd=cwd, task_id=task_id)
        run, other_run = run_roles_together([
            RoleLaunch(inv.command, cwd, launch.timeout_seconds, role_env(launch),
                       stdin_text=inv.stdin_text, capture_artifact=inv.capture_artifact,
                       provider_writes_artifact=inv.provider_writes_artifact),
            RoleLaunch(other_inv.command, cwd, other_launch.timeout_seconds, role_env(other_launch),
                       stdin_text=other_inv.stdin_text, capture_artifact=other_inv.capture_artifact,
                       provider_writes_artifact=other_inv.provider_writes_artifact)])
    except OSError as problem:
        print(f"\n  Relay could not prepare the role launch ({problem}). Nothing was started.")
        return 1, None
    finally:
        awake.release(task_dir)
    _record_the_end(task_id, phase, step, run, config, launch=launch, invocation=inv)
    alongside = AlongsideRun(
        other_run, other_launch.timeout_seconds, other_launch.timeout_source,
        provider=other_inv.provider, model=other_launch.model, sandbox=other_inv.sandbox,
    )
    if run.timed_out:
        return _stop_after_time_limit(phase, task_id, step, run, launch.timeout_seconds, config,
                                      limit_source=launch.timeout_source), alongside
    if run.returncode != 0:
        return _stop_after_a_failed_agent(phase, agent_name, task_id, run.returncode,
                                          provider=inv.provider), alongside
    return 0, alongside


def invoke_agent(phase: str, task_id: str, prompt: str, config: dict,
                 auto: bool = False, cwd: str | None = None, then_run: str | None = None,
                 step: int | None = None):
    """Invoke a role agent either automatically or by printing the command.

    When cwd is set (the task's worktree), the agent subprocess runs there, so code work lands on the relay branch rather than in whatever
    directory relay happened to be invoked from. `then_run` is the command
    printed for after the agent has finished, in manual mode: `relay next`
    unless the caller says otherwise. `step` is the step the role runs
    for, which a time-limit stop records.

    Returns the exit code: 1 when an automatic run cannot start the role,
    the provider exits non-zero, or the role runs past its time limit, else 0.
    The caller passes it on.
    """
    agent_name = AGENT_NAMES.get(phase)
    if auto and agent_name is None:
        print(f"\n  Relay cannot start {phase} automatically: no role file is named for it. "
              f"Nothing was started.")
        return 1
    keep_prompt(task_id, step, prompt)

    # The phase may run for a long time with nobody at the keyboard. In manual
    # mode Relay exits now and the agent runs elsewhere, so the hold is left
    # in place for the next relay command (or its own time limit) to end.
    task_dir = _hold_awake(phase, task_id, config)

    if auto:
        launch = launch_settings(phase, config)
        if launch.blocked_reason:
            awake.release(task_dir)
            print(f"\n  Relay refused to start {phase}: {launch.blocked_reason} Nothing was started.")
            return 1
        _announce_launch(phase, launch, cwd)
        try:
            inv = role_invocation(phase, agent_name, prompt, launch, cwd=cwd, task_id=task_id)
            env = role_env(launch)
            extra: dict = {}
            if env is not None:
                extra["env"] = env
            if inv.stdin_text is not None:
                extra["stdin_text"] = inv.stdin_text
            if inv.capture_artifact is not None:
                extra["capture_artifact"] = inv.capture_artifact
                extra["provider_writes_artifact"] = inv.provider_writes_artifact
            run = run_role(inv.command, cwd, launch.timeout_seconds, **extra)
        except OSError as problem:
            print(f"\n  Relay could not prepare the role launch ({problem}). Nothing was started.")
            return 1
        finally:
            awake.release(task_dir)
        _record_the_end(task_id, phase, step, run, config, launch=launch, invocation=inv)
        if run.timed_out:
            return _stop_after_time_limit(phase, task_id, step, run, launch.timeout_seconds, config,
                                          limit_source=launch.timeout_source)
        if run.returncode != 0:
            return _stop_after_a_failed_agent(phase, agent_name, task_id, run.returncode,
                                              provider=inv.provider)
    else:
        print(f"\n  Run this in Claude Code:\n")
        print(f"    @{phase} {prompt}\n")
        if cwd:
            print(f"  Working directory: {cwd}")
        print(f"  Then run: {then_run or f'relay next {task_id}'}")

    return 0


# ---------------------------------------------------------------------------
# When a role stops without finishing
# ---------------------------------------------------------------------------

def time_limit_stop_lines(task_id: str, phase: str, limit_seconds: int) -> list[str]:
    """What Relay says about a role the time limit stopped, and the
    owner's ways on: start it again, or abort. `relay next` prints the
    same lines again for as long as the stop stands."""
    agent_name = AGENT_NAMES.get(phase, str(phase).capitalize())
    return [f"The {agent_name} role ran past its {limit_in_words(limit_seconds)} limit and was "
            f"stopped. Relay stopped here; nothing moved past this step.",
            f"To start it again: {settings._CLI_CMD} override {task_id} {phase} --auto",
            f"To abort: {settings._CLI_CMD} abort {task_id}"]


def time_limit_diagnosis(phase: str, ran_seconds, limit_seconds, limit_source: str | None) -> str:
    """One line on a time-limit stop: how long the role ran against which
    limit, and the setting that raises it."""
    agent_name = AGENT_NAMES.get(phase, str(phase).capitalize())
    ran = (f"{ran_seconds} s" if isinstance(ran_seconds, int) and not isinstance(ran_seconds, bool)
           and ran_seconds >= 0 else "an unknown time")
    limit = f"{limit_seconds} s" if _is_whole_seconds(limit_seconds) else "an unreadable limit"
    line = f"Time limit: {agent_name} ran {ran} against a limit of {limit}"
    if not limit_source:
        return line + "."
    if limit_source == DEFAULT_LIMIT_SOURCE:
        return (f"{line} ({DEFAULT_LIMIT_SOURCE}). To give it longer, set "
                f"roles.{phase}.timeout_seconds in Relay's config.")
    return f"{line} (set by {limit_source} in Relay's config). Raise it to give the role longer."


def _stop_after_time_limit(phase: str, task_id: str, step: int | None, run: RoleRun,
                           limit_seconds: int, config: dict, *,
                           limit_source: str | None = None) -> int:
    """Block the task, record the stop and say so, when a role ran past its
    limit. The task is saved as blocked first: should Relay die before the
    event is written, the task reads as paused, never as running for good.
    A blocked task is refused by `relay next` before any report is read, so
    whatever the stopped role left is never routed on. Returns 1."""
    state = run_state.load_run_state(task_id, config)
    if state is not None:
        state["status"] = "blocked"
        state["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        run_state.save_run_state(task_id, state, config)
    recorded = settings._sqlite_enabled(config)
    if recorded:
        db.record_time_limit_stop(
            settings.get_db_connection(), task_id, phase=phase,
            step=step if step is not None else arbiter.latest_step((state or {}).get("history")),
            limit_seconds=limit_seconds, ran_seconds=run.ran_seconds, limit_source=limit_source)
    print()
    for line in time_limit_stop_lines(task_id, phase, limit_seconds):
        print(f"  {line}")
    print(f"  {time_limit_diagnosis(phase, run.ran_seconds, limit_seconds, limit_source)}")
    if not recorded:
        print("  The files backend keeps no events, so this stop is not recorded.")
    return 1


def read_time_limit_stops(task_id: str, config: dict) -> list[dict]:
    """Every time the time limit stopped one of the task's roles, oldest
    first. The files backend keeps no events, so it has none."""
    if not settings._sqlite_enabled(config):
        return []
    stops = []
    for event in db.get_events(settings.get_db_connection(), task_id):
        if event["event_type"] != db.EVENT_TIME_LIMIT_STOP:
            continue
        payload = event.get("payload") or {}
        stops.append({"phase": event["phase"], "step": event["step"],
                      "limit_seconds": payload.get("limit_seconds"),
                      "ran_seconds": payload.get("ran_seconds"),
                      "limit_source": payload.get("limit_source"),
                      "stopped_at": event["timestamp"]})
    return stops


def _stop_after_a_failed_agent(phase: str, agent_name: str, task_id: str, exit_code: int, *,
                               provider: str = providers.DEFAULT_PROVIDER) -> int:
    """Say Relay stops, and return its exit code 1, when the role runner
    exited non-zero. The exit code cannot tell a role that never started
    from one that failed part way, so the line says both. The step stays
    recorded as dispatched, with no report."""
    print(f"\n  The {agent_name} role did not start or did not finish: {provider} exited with code "
          f"{exit_code}. Relay stopped here; nothing moved past this step.")
    if phase in settings.PIPELINE_ORDER or phase == settings.ARBITER:
        print(f"  To hand it the same step again: {settings._CLI_CMD} run {task_id}")
    else:
        print(f"  To see where the task stands: {settings._CLI_CMD} status {task_id}")
    return 1

