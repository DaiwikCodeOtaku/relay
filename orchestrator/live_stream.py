"""Live role output tail and hung-process detection for Relay.

Reads the latest live log file for a running task (either a per-step log under
`<task_dir>/live/` or a detached `relay run` log under `RELAY_HOME/logs/`),
strictly read-only, symlink-safe, and bounded to the trailing bytes so large
outputs never bloat memory or HTTP responses.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

import install_layout
import running
import settings

DEFAULT_STALE_OUTPUT_MINUTES = 10
MAX_TAIL_BYTES = 32 * 1024
LIVE_SUBDIR = "live"


def _valid_stale_minutes(config: dict | None) -> int:
    value = (config or {}).get("stale_output_minutes", DEFAULT_STALE_OUTPUT_MINUTES)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return DEFAULT_STALE_OUTPUT_MINUTES
    return value


def _safe_regular_file(path: Path) -> bool:
    try:
        return not path.is_symlink() and not path.parent.is_symlink() and path.is_file()
    except OSError:
        return False


def latest_log_file(task_id: str) -> Path | None:
    """Most recently modified live log file for `task_id`, or None."""
    if not running._is_plain_name(task_id):
        return None
    candidates: list[tuple[int, Path]] = []

    live_dir = settings.TASKS_DIR / task_id / LIVE_SUBDIR
    if live_dir.is_dir() and not live_dir.is_symlink():
        try:
            for item in live_dir.glob("*.log"):
                if _safe_regular_file(item):
                    candidates.append((item.stat().st_mtime_ns, item))
        except OSError:
            pass

    logs_dir = settings.RELAY_HOME / "logs"
    if logs_dir.is_dir() and not logs_dir.is_symlink():
        prefix = f"run-{task_id}-"
        try:
            for item in logs_dir.glob(f"{prefix}*.log"):
                if _safe_regular_file(item):
                    candidates.append((item.stat().st_mtime_ns, item))
        except OSError:
            pass

    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0])
    return candidates[-1][1]


def read_log_tail(path: Path | None, max_bytes: int = MAX_TAIL_BYTES) -> tuple[str, bool, float | None]:
    """(tail_text, truncated, mtime_epoch) for `path`, or ('', False, None)."""
    if path is None or not _safe_regular_file(path):
        return "", False, None
    try:
        info = path.stat()
        size = info.st_size
        truncated = size > max_bytes
        with open(path, "rb") as handle:
            if truncated:
                handle.seek(size - max_bytes)
            raw = handle.read(max_bytes)
        text = raw.decode("utf-8", errors="replace")
        if truncated and "\n" in text:
            text = text.split("\n", 1)[1]
        return text, truncated, info.st_mtime
    except OSError:
        return "", False, None


def live_status(task_id: str, config: dict | None = None, *,
                process: running.Process | None = None,
                now: datetime | None = None) -> dict:
    """Live runtime snapshot and log tail for `task_id`."""
    current_time = now or datetime.now(timezone.utc)
    stale_minutes = _valid_stale_minutes(config)
    log_path = latest_log_file(task_id)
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

    if log_mtime is not None:
        log_dt = datetime.fromtimestamp(log_mtime, tz=timezone.utc)
        if started_dt is not None and log_dt < started_dt:
            # Log belongs to an earlier run; count silence from this run's start.
            idle = elapsed
        else:
            idle = max(0, int((current_time - log_dt).total_seconds()))
    else:
        idle = elapsed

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


def hung_info(task_id: str, process: running.Process | None, config: dict | None = None, *,
              now: datetime | None = None) -> tuple[bool, int | None]:
    """(is_hung, idle_seconds) without reading log file bytes (fast for overview)."""
    if process is None:
        return False, None
    current_time = now or datetime.now(timezone.utc)
    stale_minutes = _valid_stale_minutes(config)
    started_dt = install_layout.parse_utc(process.started_at)
    elapsed = max(0, int((current_time - started_dt).total_seconds())) if started_dt else None
    log_path = latest_log_file(task_id)
    idle = elapsed
    if log_path is not None:
        try:
            log_dt = datetime.fromtimestamp(log_path.stat().st_mtime, tz=timezone.utc)
            if started_dt is None or log_dt >= started_dt:
                idle = max(0, int((current_time - log_dt).total_seconds()))
        except OSError:
            pass
    return bool(idle is not None and idle >= stale_minutes * 60), idle
