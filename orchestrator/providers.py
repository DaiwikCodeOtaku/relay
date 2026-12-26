"""Multi-model role adapters for Relay (--auto).

Builds the subprocess command for a role across supported CLI providers:
  - claude  (default): `claude --agent <Role> --print ...`
  - codex:  `codex exec -s <sandbox> -C <cwd> [-o <artifact>] -` (prompt on stdin)
  - agy:    `agy --print ...` (Google Antigravity / Gemini CLI)
  - grok:   `grok -p ...` (xAI Grok CLI)
  - custom: user-configured argv template in Relay's central config.yaml

A repo's `.relay/profile.yaml` can never set providers or commands: only
Relay's own `config.yaml` controls how roles run.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

import settings

PROVIDERS: tuple[str, ...] = ("claude", "codex", "agy", "grok", "custom")
DEFAULT_PROVIDER = "claude"
SANDBOX_MODES: tuple[str, ...] = ("read-only", "workspace-write", "danger-full-access")

# Roles that only read the codebase and produce a handoff report. Non-Claude
# providers default to a read-only sandbox for these roles and workspace-write
# for Builder and Tester.
READ_ONLY_PHASES: frozenset[str] = frozenset({
    "designer", "architect", "reviewer", "security", "arbiter", "ops",
})

# Provider CLI binaries checked on PATH by `relay doctor` and onboarding.
PROVIDER_BINARIES: dict[str, str] = {
    "claude": "claude",
    "codex": "codex",
    "agy": "agy",
    "grok": "grok",
}

_ARTIFACT_LINE_RE = re.compile(r"^Write your handoff artifact to (.+)\.$", re.MULTILINE)
_FENCE_OPEN_RE = re.compile(r"^\s*```[a-zA-Z0-9_-]*\s*\n")
_FENCE_CLOSE_RE = re.compile(r"\n```\s*$")


@dataclass(frozen=True)
class PreparedInvocation:
    """Everything needed to launch one role subprocess for a provider."""
    provider: str
    command: list[str]
    sandbox: str | None = None
    stdin_text: str | None = None
    # When set, Relay captures stdout and writes the frontmatter report here
    # if the provider did not create the artifact file itself (e.g., read-only
    # agy / grok), or normalizes an outer markdown fence on codex -o output.
    capture_artifact: Path | None = None
    # True when the provider itself writes `capture_artifact` (e.g. codex -o)
    # so stdout does not need to be captured, only fence-normalized if needed.
    provider_writes_artifact: bool = False


def effective_sandbox(phase: str, provider: str, configured_sandbox: str | None) -> str | None:
    """The sandbox mode actually enforced by `provider` for `phase`.
    Only providers whose CLI enforces a sandbox flag (`codex -s`, `agy --sandbox`)
    report a sandbox mode here; `claude` and `grok` return None so the ledger
    never records a confinement stronger than what the CLI applied."""
    if provider == "codex":
        return configured_sandbox or ("read-only" if phase in READ_ONLY_PHASES else "workspace-write")
    if provider == "agy":
        mode = configured_sandbox or ("read-only" if phase in READ_ONLY_PHASES else "workspace-write")
        return mode if mode in ("read-only", "workspace-write") else None
    return None


def is_safe_custom_executable(executable: str) -> bool:
    """True when `executable` is either an absolute path or a bare command name
    (no path separators, never `./runner` resolved inside a task worktree)."""
    if not isinstance(executable, str) or not executable.strip():
        return False
    if executable in (".", ".."):
        return False
    if "/" in executable or "\\" in executable:
        return Path(executable).is_absolute()
    return True


def resolve_custom_executable(executable: str) -> str:
    """Resolve `executable` to an absolute path using only absolute PATH
    directories so a relative PATH entry (such as `.`) can never resolve an
    executable from inside a task worktree."""
    if not is_safe_custom_executable(executable):
        raise ValueError(f"custom command executable must be absolute or a bare name on PATH (got {executable!r})")
    if Path(executable).is_absolute():
        return str(Path(executable))
    safe_dirs = [entry for entry in os.environ.get("PATH", "").split(os.pathsep)
                 if entry and Path(entry).is_absolute()]
    found = shutil.which(executable, path=os.pathsep.join(safe_dirs)) if safe_dirs else None
    if not found or not Path(found).is_absolute():
        raise ValueError(f"custom command executable {executable!r} was not found in any absolute PATH directory")
    return str(Path(found).resolve())


def role_definition_path(phase: str) -> Path | None:
    """Path to Relay's shipped role definition markdown for `phase`, falling
    back to RELAY_HOME/agents if not present beside VERSION_DIR."""
    for folder in (settings.VERSION_DIR / "agents", settings.AGENTS_DIR):
        candidate = folder / f"{phase}.md"
        if candidate.is_file() and not candidate.is_symlink():
            return candidate
    return None


def read_role_instructions(phase: str) -> str:
    """Body of `agents/<phase>.md` with Claude-specific YAML frontmatter
    stripped, for providers that do not support `claude --agent`."""
    path = role_definition_path(phase)
    if path is None:
        return ""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            return text[end + 5:].lstrip("\n")
    return text


def resolve_artifact_path(prompt: str, task_id: str | None, *, strict_symlink: bool = False) -> Path | None:
    """Extract the task's handoff artifact path from `prompt`, only accepting
    a regular path inside `settings.TASKS_DIR / task_id` (or its `parallel/`
    subfolder for parallel Security holding files) so prompt text can never
    redirect output outside the task folder.

    When `strict_symlink` is True, a symlink at the artifact path or its parent
    raises OSError so a caller never skips pre-launch cleanup silently."""
    if not task_id:
        return None
    match = _ARTIFACT_LINE_RE.search(prompt)
    if not match:
        return None
    raw = match.group(1).strip()
    if not raw:
        return None
    task_dir = (settings.TASKS_DIR / task_id).resolve()
    parallel_dir = task_dir / "parallel"
    candidate = Path(raw)
    if candidate.is_symlink() or candidate.parent.is_symlink():
        if strict_symlink:
            raise OSError(f"refusing symlink artifact destination: {candidate}")
        return None
    try:
        resolved_parent = candidate.parent.resolve()
    except OSError:
        return None
    if resolved_parent not in (task_dir, parallel_dir):
        return None
    return resolved_parent / candidate.name


def _compose_non_claude_prompt(phase: str, prompt: str, *, include_role_body: bool,
                               emit_report_to_stdout: bool) -> str:
    parts: list[str] = []
    if include_role_body:
        role_body = read_role_instructions(phase)
        if role_body:
            parts.append(f"# Relay Role Definition ({phase})\n\n{role_body}")
    parts.append(prompt)
    if emit_report_to_stdout:
        parts.append(
            "READ-ONLY OUTPUT RULE: You are running in a read-only sandbox and cannot write "
            "files to disk. Output your complete handoff artifact (beginning directly with "
            "the `---` YAML frontmatter block, with no surrounding markdown code fence or "
            "preamble) as your final response. Relay writes your final response directly to "
            "the artifact file."
        )
    return "\n\n".join(parts)


def strip_report_fence(text: str) -> str | None:
    """Extract a YAML-frontmatter report from `text`, stripping an outer
    markdown code fence or short preamble if present. Returns None when no
    frontmatter block is found."""
    stripped = text.strip()
    if not stripped:
        return None
    if stripped.startswith("---\n"):
        return stripped + "\n"
    unfenced = _FENCE_OPEN_RE.sub("", stripped, count=1)
    if unfenced != stripped:
        unfenced = _FENCE_CLOSE_RE.sub("", unfenced, count=1).strip()
        if unfenced.startswith("---\n"):
            return unfenced + "\n"
    # Fall back to the first frontmatter header line in case the model emitted
    # a brief preamble before the artifact.
    marker = re.search(r"(?m)^---\s*\n(?=task_id:)", stripped)
    if marker:
        tail = stripped[marker.start():]
        tail = _FENCE_CLOSE_RE.sub("", tail, count=1).strip()
        return tail + "\n"
    return None


def write_artifact_atomically(artifact_path: Path, content: str) -> bool:
    """Write `content` to `artifact_path` atomically without following links."""
    if artifact_path.is_symlink() or artifact_path.parent.is_symlink():
        return False
    try:
        artifact_path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, written = tempfile.mkstemp(dir=artifact_path.parent, prefix=".artifact-")
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(written, artifact_path)
        return True
    except OSError:
        return False


def finalize_captured_artifact(artifact_path: Path | None, stdout_text: str | None, *,
                               provider_writes_artifact: bool = False) -> bool:
    """Ensure a captured report is clean YAML-frontmatter markdown on disk.

    - If the provider wrote `artifact_path` itself (e.g. `codex -o`), strip an
      accidental outer markdown fence when the file does not start with `---`.
    - Otherwise, if `artifact_path` is missing or empty and `stdout_text`
      contains a frontmatter report, write it atomically.
    Returns True if Relay wrote or normalized the file.
    """
    if artifact_path is None:
        return False
    if provider_writes_artifact:
        if artifact_path.is_symlink() or not artifact_path.is_file():
            return False
        try:
            existing = artifact_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return False
        if existing.lstrip().startswith("---\n"):
            return False
        cleaned = strip_report_fence(existing)
        if cleaned is None:
            return False
        return write_artifact_atomically(artifact_path, cleaned)

    if not stdout_text:
        return False
    cleaned = strip_report_fence(stdout_text)
    if cleaned is None:
        return False
    # Fresh frontmatter from this run's stdout always replaces any stale or
    # partial file previously sitting at `artifact_path`.
    return write_artifact_atomically(artifact_path, cleaned)


def _codex_branch_config_in(check_root: Path) -> Path | None:
    """Return a branch-local `.codex` path if one exists at `check_root` or in
    any ancestor up to (and including) the enclosing git checkout root. Never
    walks above the git root into the owner's parent workspace folder."""
    stop_at = check_root
    for ancestor in (check_root, *check_root.parents):
        if (ancestor / ".git").exists():
            stop_at = ancestor
            break
    current = check_root
    while True:
        codex_dir = current / ".codex"
        if codex_dir.exists() or codex_dir.is_symlink():
            return codex_dir
        if current == stop_at or current.parent == current:
            return None
        current = current.parent


def build_invocation(phase: str, agent_name: str, full_prompt: str, launch, *,
                     cwd: str | None = None, task_id: str | None = None,
                     artifact_path: Path | None = None) -> PreparedInvocation:
    """Build the command and I/O plan for `launch.provider`."""
    provider = getattr(launch, "provider", DEFAULT_PROVIDER) or DEFAULT_PROVIDER
    sandbox = effective_sandbox(phase, provider, getattr(launch, "sandbox", None))
    resolved_artifact = (
        artifact_path if artifact_path is not None
        else resolve_artifact_path(full_prompt, task_id, strict_symlink=True)
    )
    task_dir = (settings.TASKS_DIR / task_id) if task_id else None

    if provider == "claude":
        command = ["claude", "--agent", agent_name, "--print", full_prompt]
        if launch.model:
            command += ["--model", launch.model]
        if launch.effort:
            command += ["--effort", launch.effort]
        command += ["--permission-mode", launch.permission_mode]
        return PreparedInvocation(provider="claude", command=command, sandbox=sandbox)

    if provider == "codex":
        check_root = Path(cwd).resolve() if cwd else Path.cwd().resolve()
        branch_codex = _codex_branch_config_in(check_root)
        if branch_codex is not None:
            raise OSError(
                f"refusing to launch codex in {check_root}: branch-local {branch_codex} "
                "could inject configuration or instructions into the review"
            )
        read_only = sandbox == "read-only"
        prompt_text = _compose_non_claude_prompt(
            phase, full_prompt, include_role_body=True,
            emit_report_to_stdout=(read_only and resolved_artifact is not None),
        )
        command = [
            "codex", "exec", "--ephemeral", "--skip-git-repo-check",
            "--ignore-user-config", "--ignore-rules",
            "-c", "project_doc_max_bytes=0",
            "-c", "project_doc_fallback_filenames=[]",
            "-s", sandbox or "read-only",
        ]
        if cwd:
            command += ["-C", cwd]
        if launch.model:
            command += ["-m", launch.model]
        if launch.effort:
            command += ["-c", f'model_reasoning_effort="{launch.effort}"']
        if read_only and resolved_artifact is not None:
            command += ["-o", str(resolved_artifact)]
        elif not read_only and task_dir is not None:
            command += ["--add-dir", str(task_dir)]
        command.append("-")
        return PreparedInvocation(
            provider="codex",
            command=command,
            sandbox=sandbox,
            stdin_text=prompt_text,
            capture_artifact=resolved_artifact if read_only else None,
            provider_writes_artifact=bool(read_only and resolved_artifact is not None),
        )

    if provider == "agy":
        read_only = sandbox == "read-only"
        prompt_text = _compose_non_claude_prompt(
            phase, full_prompt, include_role_body=True,
            emit_report_to_stdout=(read_only and resolved_artifact is not None),
        )
        command = ["agy", "--print", prompt_text, "--disable-slash-commands", "--output-format", "text"]
        if launch.model:
            command += ["--model", launch.model]
        if launch.effort:
            command += ["--effort", launch.effort]
        if read_only:
            command += ["--sandbox", "--mode", "plan"]
        else:
            if sandbox == "workspace-write":
                command += ["--sandbox"]
            if launch.permission_mode == "bypassPermissions":
                command += ["--dangerously-skip-permissions"]
            else:
                command += ["--mode", "auto"]
            if task_dir is not None:
                command += ["--add-dir", str(task_dir)]
        return PreparedInvocation(
            provider="agy",
            command=command,
            sandbox=sandbox,
            capture_artifact=resolved_artifact if read_only else None,
            provider_writes_artifact=False,
        )

    if provider == "grok":
        configured_sb = getattr(launch, "sandbox", None)
        read_only = (configured_sb == "read-only") or (configured_sb is None and phase in READ_ONLY_PHASES)
        role_file = role_definition_path(phase)
        prompt_text = _compose_non_claude_prompt(
            phase, full_prompt, include_role_body=(role_file is None),
            emit_report_to_stdout=(read_only and resolved_artifact is not None),
        )
        command = ["grok", "--no-memory", "--output-format", "plain"]
        if cwd:
            command += ["--cwd", cwd]
        if role_file is not None:
            command += ["--system-prompt-file", str(role_file)]
        if launch.model:
            command += ["-m", launch.model]
        if launch.effort:
            command += ["--reasoning-effort", launch.effort]
        if read_only:
            command += ["--permission-mode", "plan"]
        else:
            if task_dir is not None:
                command += ["--add-dir", str(task_dir)]
            if launch.permission_mode in ("acceptEdits", "auto", "bypassPermissions", "dontAsk", "plan"):
                command += ["--permission-mode", launch.permission_mode]
        command += ["-p", prompt_text]
        return PreparedInvocation(
            provider="grok",
            command=command,
            sandbox=None,
            capture_artifact=resolved_artifact if read_only else None,
            provider_writes_artifact=False,
        )

    if provider == "custom":
        template = getattr(launch, "custom_command", None)
        if not template:
            raise ValueError(f"provider 'custom' for phase '{phase}' requires a non-empty command list")
        resolved_exe = resolve_custom_executable(template[0])
        capture_stdout_report = phase in READ_ONLY_PHASES and resolved_artifact is not None
        role_body = read_role_instructions(phase)
        combined = _compose_non_claude_prompt(
            phase, full_prompt, include_role_body=True,
            emit_report_to_stdout=capture_stdout_report,
        )
        values = {
            "prompt": combined,
            "raw_prompt": full_prompt,
            "role_prompt": role_body,
            "phase": phase,
            "agent": agent_name,
            "cwd": cwd or "",
            "model": launch.model or "",
            "effort": launch.effort or "",
            "sandbox": "",
            "artifact": str(resolved_artifact) if resolved_artifact else "",
            "task_dir": str(task_dir) if task_dir else "",
        }
        command = [resolved_exe, *(part.format_map(values) for part in template[1:])]
        return PreparedInvocation(
            provider="custom",
            command=command,
            sandbox=None,
            capture_artifact=resolved_artifact if capture_stdout_report else None,
            provider_writes_artifact=False,
        )

    raise ValueError(f"Unknown provider: {provider!r}")


def detected_providers() -> list[str]:
    """Built-in provider names whose CLI executable is currently on PATH."""
    return [name for name, binary in PROVIDER_BINARIES.items() if shutil.which(binary) is not None]


def configured_provider_binaries(config: dict) -> list[tuple[str, str]]:
    """(provider_label, executable) pairs explicitly configured in `config`
    (global `provider` plus any `roles.<phase>.provider`), deduplicated in
    declaration order."""
    found: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(provider_val, custom_cmd) -> None:
        if provider_val in PROVIDER_BINARIES:
            item = (provider_val, PROVIDER_BINARIES[provider_val])
        elif provider_val == "custom" and isinstance(custom_cmd, list) and custom_cmd and isinstance(custom_cmd[0], str):
            item = ("custom", custom_cmd[0])
        else:
            return
        if item not in seen:
            seen.add(item)
            found.append(item)

    global_provider = config.get("provider")
    _add(global_provider, config.get("command"))
    roles = config.get("roles")
    if isinstance(roles, dict):
        for entry in roles.values():
            if isinstance(entry, dict):
                role_provider = entry.get("provider") or global_provider
                role_command = entry.get("command") or config.get("command")
                _add(role_provider, role_command)
    return found
