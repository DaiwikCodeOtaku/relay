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
import stat
import subprocess
import time
from pathlib import Path

import audit_ledger
import registry
import release_record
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


def _git_env() -> dict[str, str]:
    """Isolated git environment that ignores system (/etc/gitconfig) and global
    (~/.gitconfig) config so host-level filters such as Git LFS never execute
    during read-only inspection or mask clean worktrees."""
    return {**audit_ledger.git_environment(), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}


def _run_git(folder: Path, *args: str) -> str | None:
    cmd = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "core.quotePath=false",
           "-C", str(folder), *args]
    try:
        done = subprocess.run(cmd, env=_git_env(), stdin=subprocess.DEVNULL,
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
        done = subprocess.run(cmd, env=_git_env(), stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=GIT_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired):
        return True
    # `git config --get-regexp` exits 1 strictly when no matching keys exist.
    return done.returncode != 1


def _dirty_count(folder: Path) -> int | None:
    if not folder.is_dir() or _has_git_filters(folder):
        return None
    status = _run_git(folder, "-c", "core.hooksPath=/dev/null",
                      "status", "--porcelain", "--ignore-submodules=all")
    if status is None:
        return None
    return sum(1 for line in status.splitlines() if line.strip())


def task_by_worktree() -> dict[str, dict] | None:
    """Map resolved worktree path -> latest Relay task dict from the read-only ledger,
    or None if the ledger query failed. Active tasks always take precedence over closed
    tasks sharing the same path even when timestamps tie.
    Called briefly while holding the ledger lock; git worktree commands run outside."""
    mapping: dict[str, dict] = {}
    try:
        conn = settings.get_db_connection()
        rows = conn.execute(
            "SELECT task_id, repo, status, current_phase, worktree_path, updated "
            "FROM tasks WHERE worktree_path IS NOT NULL "
            "ORDER BY CASE WHEN status IN ('completed', 'abandoned') THEN 0 ELSE 1 END ASC, "
            "updated ASC, task_id ASC"
        ).fetchall()
        closes = release_record.closes(conn, {row["task_id"]: row["status"] for row in rows})
    except sqlite3.Error:
        return None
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
            "status_words": closes[row["task_id"]].short_words,
            "phase": row["current_phase"],
        }
    return mapping


_UNSET = object()


def worktrees(linked: dict[str, dict] | None | object = _UNSET) -> dict:
    """All git worktrees across every registered Relay repository."""
    try:
        projects = registry.projects()
    except registry.RegistryError as problem:
        return {"repos": [], "problem": str(problem)}

    if linked is _UNSET:
        linked = task_by_worktree()
    ledger_ok = linked is not None
    task_map = linked if ledger_ok else {}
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
            task = task_map.get(resolved)
            # Only offer a targeted per-worktree remove command when the ledger
            # lookup succeeded and the worktree is existing, clean, non-main,
            # and unlinked or closed (never repo-wide `prune`).
            cleanup = None
            if (ledger_ok and not is_main and exists and not entry["bare"]
                    and dirty == 0 and (not task or task["status"] in release_record.CLOSED_STATUSES)):
                cleanup = f"git -C {shlex.quote(str(repo_path))} worktree remove {shlex.quote(str(wt_path))}"
            items.append({
                "path": _home_as_tilde(wt_path),
                "branch": printable(entry["branch"], 120) if entry["branch"] else ("detached" if entry["detached"] else "bare"),
                "head": entry["head"],
                "is_main": is_main,
                "bare": bool(entry["bare"]),
                "exists": exists,
                "dirty": dirty,
                "task": task,
                "cleanup": cleanup,
            })
        repos_out.append({"alias": alias, "path": _home_as_tilde(repo_path),
                          "worktrees": items, "problem": None})
    problem = None if ledger_ok else "Could not read Relay's ledger to match tasks; cleanup commands are hidden."
    return {"repos": repos_out, "problem": problem}


def external_sessions(config: dict | None) -> dict:
    """Optional read-only summary of recent local Claude Code sessions.
    Disabled unless config sets boolean `show_external_sessions: true`, and always off in demo.
    Walks ~/.claude/projects via O_NOFOLLOW dir_fd so symlinks and TOCTOU swaps
    cannot redirect reads outside ~/.claude/projects."""
    if os.environ.get("RELAY_DEMO") or (config or {}).get("show_external_sessions") is not True:
        return {"enabled": False, "sessions": []}
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    odir = getattr(os, "O_DIRECTORY", 0)
    nonblock = getattr(os, "O_NONBLOCK", 0)

    home_fd = claude_fd = projects_fd = None
    try:
        home_fd = os.open(Path.home(), os.O_RDONLY | odir)
        claude_fd = os.open(".claude", os.O_RDONLY | odir | nofollow, dir_fd=home_fd)
        projects_fd = os.open("projects", os.O_RDONLY | odir | nofollow, dir_fd=claude_fd)
    except OSError:
        for fd in (projects_fd, claude_fd, home_fd):
            if fd is not None:
                os.close(fd)
        return {"enabled": True, "sessions": []}

    now = time.time()
    candidates: list[tuple[float, str, str]] = []
    try:
        for folder_name in os.listdir(projects_fd):
            try:
                folder_fd = os.open(folder_name, os.O_RDONLY | odir | nofollow, dir_fd=projects_fd)
            except OSError:
                continue
            try:
                for file_name in os.listdir(folder_fd):
                    if not file_name.endswith(".jsonl"):
                        continue
                    try:
                        st = os.lstat(file_name, dir_fd=folder_fd)
                    except OSError:
                        continue
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    if now - st.st_mtime <= SESSION_WINDOW_SECONDS:
                        candidates.append((st.st_mtime, folder_name, file_name))
            except OSError:
                pass
            finally:
                os.close(folder_fd)

        candidates.sort(key=lambda item: item[0], reverse=True)
        sessions_out: list[dict] = []
        for _mtime, folder_name, file_name in candidates[:MAX_EXTERNAL_SESSIONS]:
            try:
                folder_fd = os.open(folder_name, os.O_RDONLY | odir | nofollow, dir_fd=projects_fd)
            except OSError:
                continue
            try:
                file_fd = os.open(file_name, os.O_RDONLY | nofollow | nonblock, dir_fd=folder_fd)
            except OSError:
                os.close(folder_fd)
                continue
            try:
                info = _summarize_session_fd(file_fd, Path(file_name).stem, now)
                if info is not None:
                    sessions_out.append(info)
            finally:
                os.close(file_fd)
                os.close(folder_fd)
        return {"enabled": True, "sessions": sessions_out}
    except OSError:
        return {"enabled": True, "sessions": []}
    finally:
        for fd in (projects_fd, claude_fd, home_fd):
            if fd is not None:
                os.close(fd)


def _summarize_session_fd(fd: int, stem: str, now: float) -> dict | None:
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        size = st.st_size
        if size > SESSION_TAIL_BYTES:
            os.lseek(fd, size - SESSION_TAIL_BYTES, os.SEEK_SET)
        chunks: list[bytes] = []
        remaining = SESSION_TAIL_BYTES
        while remaining > 0:
            part = os.read(fd, remaining)
            if not part:
                break
            chunks.append(part)
            remaining -= len(part)
        raw = b"".join(chunks)
    except OSError:
        return None
    age_seconds = max(0.0, now - st.st_mtime)
    lines = raw.decode("utf-8", errors="replace").splitlines()
    if size > SESSION_TAIL_BYTES and lines:
        lines = lines[1:]
    tab = stem[:12]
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
        "id": stem,
        "tab": printable(tab, 32),
        "folder": printable(cwd, 120) if cwd else None,
        "minutes": max(0, int(age_seconds // 60)),
        "waiting": waiting,
        "busy": age_seconds < 45 and not waiting,
        "status": printable(status, 140) if status else None,
    }
