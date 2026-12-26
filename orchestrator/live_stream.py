"""Live role output tail and hung-process detection for Relay.

Reads the latest live log file for a running task (either a per-step log under
`<task_dir>/live/` or a detached `relay run` log under `RELAY_HOME/logs/`),
strictly read-only, symlink-safe, and bounded to the trailing bytes so large
outputs never bloat memory or HTTP responses.
"""
from __future__ import annotations

import os
import re
import stat
from datetime import datetime, timezone
from pathlib import Path

import install_layout
import running
import settings

DEFAULT_STALE_OUTPUT_MINUTES = 10
MAX_TAIL_BYTES = 32 * 1024
LIVE_SUBDIR = "live"
_DETACHED_TS_RE = r"\d{8}-\d{6}-\d{6}\.log"


def _valid_stale_minutes(config: dict | None) -> int:
    value = (config or {}).get("stale_output_minutes", DEFAULT_STALE_OUTPUT_MINUTES)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return DEFAULT_STALE_OUTPUT_MINUTES
    return value


def _no_symlinks_under(base: Path, target: Path) -> bool:
    """True when `base` and every path component down to `target` (inclusive)
    exists without traversing any symlink."""
    try:
        if base.is_symlink():
            return False
        rel = target.relative_to(base)
    except ValueError:
        return False
    current = base
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            return False
    return True


def _safe_regular_file(base: Path, path: Path) -> bool:
    try:
        return _no_symlinks_under(base, path) and path.is_file()
    except OSError:
        return False


def latest_log_file(task_id: str) -> Path | None:
    """Most recently modified live log file for `task_id`, or None."""
    if not running._is_plain_name(task_id):
        return None
    candidates: list[tuple[int, Path]] = []

    task_dir = settings.TASKS_DIR / task_id
    live_dir = task_dir / LIVE_SUBDIR
    if _no_symlinks_under(settings.TASKS_DIR, live_dir) and live_dir.is_dir():
        try:
            for item in live_dir.glob("*.log"):
                if _safe_regular_file(settings.TASKS_DIR, item):
                    candidates.append((item.stat().st_mtime_ns, item))
        except OSError:
            pass

    logs_dir = settings.RELAY_HOME / "logs"
    detached_re = re.compile(rf"^run-{re.escape(task_id)}-{_DETACHED_TS_RE}$")
    if _no_symlinks_under(settings.RELAY_HOME, logs_dir) and logs_dir.is_dir():
        try:
            for item in logs_dir.iterdir():
                if detached_re.match(item.name) and _safe_regular_file(settings.RELAY_HOME, item):
                    candidates.append((item.stat().st_mtime_ns, item))
        except OSError:
            pass

    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0])
    return candidates[-1][1]


def log_for_process(task_id: str, process: running.Process | None) -> Path | None:
    """Log file bound to `process` when running, or latest finished log when idle.
    A running process with no bound `log_file` (e.g. a foreground terminal
    `relay run`) has no live log and returns None so older logs are never
    mistaken for the current invocation."""
    if not running._is_plain_name(task_id):
        return None
    if process is None:
        return latest_log_file(task_id)
    if not process.log_file:
        return None
    detached_re = re.compile(rf"^run-{re.escape(task_id)}-{_DETACHED_TS_RE}$")
    if not detached_re.match(process.log_file):
        return None
    logs_dir = settings.RELAY_HOME / "logs"
    candidate = logs_dir / process.log_file
    if _safe_regular_file(settings.RELAY_HOME, candidate):
        return candidate
    return None


def _base_for(path: Path) -> Path | None:
    """Enclosing Relay root (`RELAY_HOME` preferred so `tasks` itself is checked)."""
    if settings.RELAY_HOME in path.parents:
        return settings.RELAY_HOME
    if settings.TASKS_DIR in path.parents:
        return settings.TASKS_DIR
    return None


def _open_regular_under(base: Path, target: Path) -> int | None:
    """Open `target` under `base` for reading without following symlinks on `base`
    or any intermediate or final component."""
    try:
        rel = target.relative_to(base)
    except ValueError:
        return None
    if not rel.parts:
        return None
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    odir = getattr(os, "O_DIRECTORY", 0)
    nonblock = getattr(os, "O_NONBLOCK", 0)
    try:
        dir_fd = os.open(base, os.O_RDONLY | odir | nofollow)
    except OSError:
        return None
    try:
        for part in rel.parts[:-1]:
            next_fd = os.open(part, os.O_RDONLY | odir | nofollow, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = next_fd
        return os.open(rel.parts[-1], os.O_RDONLY | nofollow | nonblock, dir_fd=dir_fd)
    except OSError:
        return None
    finally:
        os.close(dir_fd)


def read_log_tail(path: Path | None, max_bytes: int = MAX_TAIL_BYTES) -> tuple[str, bool, float | None]:
    """(tail_text, truncated, mtime_epoch) for `path`, or ('', False, None).
    Walks every directory component with O_NOFOLLOW and verifies S_ISREG on the
    open descriptor to avoid symlink TOCTOU races."""
    if path is None:
        return "", False, None
    base = _base_for(path)
    if base is None:
        return "", False, None
    fd = _open_regular_under(base, path)
    if fd is None:
        return "", False, None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return "", False, None
        size = info.st_size
        truncated = size > max_bytes
        if truncated:
            os.lseek(fd, size - max_bytes, os.SEEK_SET)
        chunks: list[bytes] = []
        remaining = max_bytes
        while remaining > 0:
            part = os.read(fd, remaining)
            if not part:
                break
            chunks.append(part)
            remaining -= len(part)
        raw = b"".join(chunks)
        text = raw.decode("utf-8", errors="replace")
        if truncated and "\n" in text:
            text = text.split("\n", 1)[1]
        return text, truncated, info.st_mtime
    except OSError:
        return "", False, None
    finally:
        os.close(fd)


def live_status(task_id: str, config: dict | None = None, *,
                process: running.Process | None = None,
                now: datetime | None = None) -> dict:
    """Live runtime snapshot and log tail for `task_id`."""
    current_time = now or datetime.now(timezone.utc)
    stale_minutes = _valid_stale_minutes(config)
    log_path = log_for_process(task_id, process)
    tail_text, truncated, log_mtime = read_log_tail(log_path)

    if process is None:
        return {
            "running": False,
            "pid": None,
            "started_at": None,
            "elapsed_seconds": None,
            "idle_seconds": None,
            "hung": False,
            "stale_minutes": stale_minutes,
            "log_name": log_path.name if log_path else None,
            "log_tail": tail_text,
            "truncated": truncated,
        }

    started_dt = install_layout.parse_utc(process.started_at)
    elapsed = max(0, int((current_time - started_dt).total_seconds())) if started_dt else None

    # Only judge output silence when this running invocation has a bound live log.
    idle: int | None = None
    if log_mtime is not None:
        log_dt = datetime.fromtimestamp(log_mtime, tz=timezone.utc)
        idle = max(0, int((current_time - log_dt).total_seconds()))

    hung = bool(idle is not None and idle >= stale_minutes * 60)
    return {
        "running": True,
        "pid": process.pid,
        "started_at": process.started_at,
        "elapsed_seconds": elapsed,
        "idle_seconds": idle,
        "hung": hung,
        "stale_minutes": stale_minutes,
        "log_name": log_path.name if log_path else None,
        "log_tail": tail_text,
        "truncated": truncated,
    }


def timedelta_grace():
    from datetime import timedelta
    return timedelta(seconds=2)


def hung_info(task_id: str, process: running.Process | None, config: dict | None = None, *,
              now: datetime | None = None) -> tuple[bool, int | None]:
    """(is_hung, idle_seconds) without reading log file bytes (fast for overview)."""
    if process is None:
        return False, None
    current_time = now or datetime.now(timezone.utc)
    stale_minutes = _valid_stale_minutes(config)
    log_path = log_for_process(task_id, process)
    if log_path is None:
        return False, None
    base = _base_for(log_path)
    fd = _open_regular_under(base, log_path) if base is not None else None
    if fd is None:
        return False, None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return False, None
        log_dt = datetime.fromtimestamp(info.st_mtime, tz=timezone.utc)
    except OSError:
        return False, None
    finally:
        os.close(fd)
    idle = max(0, int((current_time - log_dt).total_seconds()))
    return bool(idle >= stale_minutes * 60), idle
