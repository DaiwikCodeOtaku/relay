"""Worktrees and optional external-session inspection for the Relay dashboard.

Strictly read-only. Worktrees are enumerated via `git worktree list --porcelain`
across registered repositories in `registry.yaml`, linked to Relay tasks by
`worktree_path`. External Claude Code session discovery is OFF by default
(`show_external_sessions: false`) and always disabled in demo mode.
"""
from __future__ import annotations

import json
import os
import shlex
import sqlite3
import subprocess
import time
from pathlib import Path

import audit_ledger
import registry
import settings
from printable import printable

GIT_TIMEOUT_SECONDS = 8
MAX_WORKTREES_PER_REPO = 50
MAX_EXTERNAL_SESSIONS = 20
SESSION_TAIL_BYTES = 256 * 1024
SESSION_WINDOW_SECONDS = 24 * 60 * 60


def _home_as_tilde(path: Path | str) -> str:
    text, home = str(path), str(Path.home())
    return "~" + text[len(home):] if text == home or text.startswith(home + os.sep) else text


def _run_git(folder: Path, *args: str) -> str | None:
    cmd = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "core.quotePath=false",
           "-C", str(folder), *args]
    try:
        done = subprocess.run(cmd, env=audit_ledger.git_environment(), stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=GIT_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 0:
        return None
    return done.stdout.decode("utf-8", errors="replace")


def _parse_porcelain(text: str) -> list[dict]:
    entries: list[dict] = []
    current: dict | None = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            if current is not None:
                entries.append(current)
                current = None
            continue
        if line.startswith("worktree "):
            if current is not None:
                entries.append(current)
            current = {"path": line.removeprefix("worktree ").strip(), "head": None,
                       "branch": None, "detached": False, "bare": False, "prunable": False}
        elif current is not None:
            if line.startswith("HEAD "):
                current["head"] = line.removeprefix("HEAD ").strip()[:12]
            elif line.startswith("branch "):
                ref = line.removeprefix("branch ").strip()
                current["branch"] = ref.removeprefix("refs/heads/")
            elif line == "detached":
                current["detached"] = True
            elif line == "bare":
                current["bare"] = True
            elif line.startswith("prunable"):
                current["prunable"] = True
    if current is not None:
        entries.append(current)
    return entries


def _has_git_filters(folder: Path) -> bool:
    """True when git config defines any clean/smudge/process filter that
    `git status` could execute against branch-controlled files, or when git
    config cannot be read cleanly (fail closed)."""
    cmd = ["git", "--no-optional-locks", "-C", str(folder),
           "config", "--get-regexp", r"^filter\..*\.(clean|process|smudge)$"]
    try:
        done = subprocess.run(cmd, env=audit_ledger.git_environment(), stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=GIT_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired):
        return True
    # `git config --get-regexp` exits 1 strictly when no matching keys exist.
    return done.returncode != 1


def _dirty_count(folder: Path) -> int | None:
    if not folder.is_dir() or _has_git_filters(folder):
        return None
    status = _run_git(folder, "-c", "core.hooksPath=/dev/null", "status", "--porcelain")
    if status is None:
        return None
    return sum(1 for line in status.splitlines() if line.strip())


def task_by_worktree() -> dict[str, dict]:
    """Map resolved worktree path -> latest Relay task dict from the read-only ledger.
    Called briefly while holding the ledger lock; git worktree commands run outside."""
    mapping: dict[str, dict] = {}
    try:
        conn = settings.get_db_connection()
        rows = conn.execute(
            "SELECT task_id, repo, status, current_phase, worktree_path, updated "
            "FROM tasks WHERE worktree_path IS NOT NULL ORDER BY updated ASC"
        ).fetchall()
    except sqlite3.Error:
        return mapping
    for row in rows:
        raw_path = row["worktree_path"]
        if not raw_path:
            continue
        try:
            key = str(Path(raw_path).resolve())
        except OSError:
            key = str(raw_path)
        mapping[key] = {
            "id": row["task_id"],
            "repo": row["repo"],
            "status": row["status"],
            "phase": row["current_phase"],
        }
    return mapping


def worktrees(linked: dict[str, dict] | None = None) -> dict:
    """All git worktrees across every registered Relay repository."""
    try:
        projects = registry.projects()
    except registry.RegistryError as problem:
        return {"repos": [], "problem": str(problem)}

    if linked is None:
        linked = task_by_worktree()
    repos_out: list[dict] = []
    for alias, repo_path in sorted(projects.items()):
        repo_path = Path(repo_path).expanduser()
        if not repo_path.is_dir():
            repos_out.append({"alias": alias, "path": _home_as_tilde(repo_path),
                              "worktrees": [], "problem": "folder is gone"})
            continue
        raw = _run_git(repo_path, "worktree", "list", "--porcelain")
        if raw is None:
            repos_out.append({"alias": alias, "path": _home_as_tilde(repo_path),
                              "worktrees": [], "problem": "not a readable git repository"})
            continue
        try:
            canonical_root = str(repo_path.resolve())
        except OSError:
            canonical_root = str(repo_path)
        items: list[dict] = []
        for idx, entry in enumerate(_parse_porcelain(raw)[:MAX_WORKTREES_PER_REPO]):
            wt_path = Path(entry["path"])
            try:
                resolved = str(wt_path.resolve())
            except OSError:
                resolved = entry["path"]
            is_main = idx == 0 or resolved == canonical_root
            exists = wt_path.is_dir()
            dirty = _dirty_count(wt_path) if exists and not entry["bare"] else None
            task = linked.get(resolved)
            # Only offer a targeted per-worktree remove command for an existing,
            # clean, non-main, closed/unlinked worktree (never repo-wide `prune`).
            cleanup = None
            if not is_main and exists and dirty == 0 and (not task or task["status"] in ("completed", "abandoned")):
                cleanup = f"git -C {shlex.quote(str(repo_path))} worktree remove {shlex.quote(str(wt_path))}"
            items.append({
                "path": _home_as_tilde(wt_path),
                "branch": printable(entry["branch"], 120) if entry["branch"] else ("detached" if entry["detached"] else "bare"),
                "head": entry["head"],
                "is_main": is_main,
                "exists": exists,
                "dirty": dirty,
                "task": task,
                "cleanup": cleanup,
            })
        repos_out.append({"alias": alias, "path": _home_as_tilde(repo_path),
                          "worktrees": items, "problem": None})
    return {"repos": repos_out, "problem": None}


def external_sessions(config: dict | None) -> dict:
    """Optional read-only summary of recent local Claude Code sessions.
    Disabled unless config sets boolean `show_external_sessions: true`, and always off in demo."""
    if os.environ.get("RELAY_DEMO") or (config or {}).get("show_external_sessions") is not True:
        return {"enabled": False, "sessions": []}
    claude_dir = Path.home() / ".claude"
    if claude_dir.is_symlink():
        return {"enabled": True, "sessions": []}
    projects_dir = claude_dir / "projects"
    if not projects_dir.is_dir() or projects_dir.is_symlink():
        return {"enabled": True, "sessions": []}

    now = time.time()
    candidates: list[tuple[float, Path]] = []
    try:
        for folder in projects_dir.iterdir():
            if not folder.is_dir() or folder.is_symlink():
                continue
            for item in folder.glob("*.jsonl"):
                if item.is_symlink() or not item.is_file():
                    continue
                try:
                    mtime = item.stat().st_mtime
                except OSError:
                    continue
                if now - mtime <= SESSION_WINDOW_SECONDS:
                    candidates.append((mtime, item))
    except OSError:
        return {"enabled": True, "sessions": []}

    candidates.sort(key=lambda pair: pair[0], reverse=True)
    sessions_out: list[dict] = []
    for mtime, path in candidates[:MAX_EXTERNAL_SESSIONS]:
        info = _summarize_session_tail(path, now - mtime)
        if info is not None:
            sessions_out.append(info)
    return {"enabled": True, "sessions": sessions_out}


def _summarize_session_tail(path: Path, age_seconds: float) -> dict | None:
    try:
        size = path.stat().st_size
        with open(path, "rb") as handle:
            if size > SESSION_TAIL_BYTES:
                handle.seek(size - SESSION_TAIL_BYTES)
            raw = handle.read(SESSION_TAIL_BYTES)
    except OSError:
        return None
    lines = raw.decode("utf-8", errors="replace").splitlines()
    if size > SESSION_TAIL_BYTES and lines:
        lines = lines[1:]
    tab = path.stem[:12]
    cwd = None
    waiting = False
    status = ""
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        if cwd is None and isinstance(row.get("cwd"), str):
            cwd = _home_as_tilde(row["cwd"])
        msg = row.get("message")
        if isinstance(msg, dict) and isinstance(msg.get("content"), list):
            for block in msg["content"]:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use" and block.get("name") == "AskUserQuestion":
                    waiting = True
                if not status and block.get("type") == "text" and isinstance(block.get("text"), str):
                    text = block["text"].strip()
                    if text:
                        first_line = text.splitlines()[0]
                        if first_line.startswith("[TAB:") and "]" in first_line:
                            tab = first_line[5:first_line.index("]")].strip()[:32]
                            rest = text.splitlines()[1:]
                            status = next((ln.strip() for ln in rest if ln.strip()), "")[:140]
                        else:
                            status = first_line[:140]
        if status and cwd:
            break
    return {
        "id": path.stem,
        "tab": printable(tab, 32),
        "folder": printable(cwd, 120) if cwd else None,
        "minutes": max(0, int(age_seconds // 60)),
        "waiting": waiting,
        "busy": age_seconds < 45 and not waiting,
        "status": printable(status, 140) if status else None,
    }
