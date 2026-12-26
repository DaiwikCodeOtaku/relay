"""`relay hub`: optional terminal coordinator banner and launcher for Relay.

100% opt-in. Users who prefer plain `relay` commands or the web dashboard
never need to run `relay hub`.

Sub-modes:
  relay hub --banner-only     Print the Relay banner, detected AI CLI fleet,
                              and waiting/open task counts, then exit 0.
  relay hub --install-setup   Copy Relay's optional `/relay-setup` multi-choice
                              Claude Code slash command into ~/.claude/commands/.
  relay hub [--dash]          Print the banner and open Claude Code in Hub
                              coordinator mode (optionally starting the local
                              dashboard beside it).
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

import providers
import read_api
import settings
from version import VERSION

BANNER = (
    "█▀▀▄ █▀▀ █   █▀▀█ █  █",
    "█▄▄▀ █▀▀ █   █▄▄█ █▄▄█",
    "▀  ▀ ▀▀▀ ▀▀▀ ▀  ▀ ▄▄▄█",
)

HUB_SYSTEM_PROMPT = (
    "You are running inside Relay Hub mode (`relay hub`). "
    "Help the owner coordinate work across their registered projects using `relay` commands "
    "(`relay waiting`, `relay list`, `relay card <task>`, `relay new`, `relay run`, `relay dashboard`). "
    "Relay is the source of truth for gates, tests, and approvals. Never bypass gates, push, merge, "
    "or deploy without the owner's explicit confirmation."
)


def _supports_color() -> bool:
    return sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def _counts() -> tuple[int, int, int] | None:
    """(total_tasks, waiting_count, open_count) from the read-only ledger, or None."""
    config = settings.load_config()
    if not settings._sqlite_enabled(config):
        return None
    try:
        settings.use_read_only_ledger()
        tasks = read_api.list_payload(config).get("tasks") or []
        total = len(tasks)
        waiting = sum(1 for t in tasks if t.get("waiting"))
        active = sum(1 for t in tasks if t.get("status") in ("in_progress", "blocked") and not t.get("waiting"))
        return total, waiting, active
    except Exception:  # noqa: BLE001
        return None
    finally:
        settings.close_ledger()


def format_banner() -> str:
    color = _supports_color()
    orange = "\033[38;5;208m\033[1m" if color else ""
    green = "\033[32m" if color else ""
    dim = "\033[2m" if color else ""
    reset = "\033[0m" if color else ""

    lines = [f"{orange}{row}{reset}" for row in BANNER]
    lines.append(f"{dim}HUB v{VERSION}  ({settings.RELAY_HOME}){reset}")
    detected = set(providers.detected_providers())
    fleet_parts = []
    for name in ("claude", "codex", "agy", "grok"):
        if name in detected:
            fleet_parts.append(f"{green}● {name}{reset}")
        else:
            fleet_parts.append(f"{dim}○ {name}{reset}")
    lines.append("Fleet: " + "  ".join(fleet_parts))
    counts = _counts()
    if counts is not None:
        total, waiting, active = counts
        lines.append(f"Tasks: {total} total, {waiting} waiting on you, {active} in flight")
    lines.append(f"{dim}Tip: `relay dashboard` for the web UI, `relay waiting` for CLI gates{reset}")
    return "\n".join(lines)


def install_setup_command(*, force: bool = False, home: Path | None = None) -> tuple[int, str]:
    """Copy Relay's optional `/relay-setup` slash command into ~/.claude/commands/."""
    source = settings.VERSION_DIR / "commands" / "relay-setup.md"
    if not source.is_file() or source.is_symlink():
        return 1, f"Setup command template not found at {source}."
    target_dir = (home or Path.home()) / ".claude" / "commands"
    if target_dir.is_symlink():
        return 1, f"Refusing to write into symlink directory {target_dir}."
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / "relay-setup.md"
    if target.is_symlink():
        return 1, f"Refusing to overwrite symlink {target}."
    if target.exists() and not force:
        return 1, f"{target} already exists. Pass --force to replace it."
    shutil.copyfile(source, target)
    return 0, f"Installed /relay-setup to {target}. Run `/relay-setup --dry-run` inside Claude Code to try it."


def run_hub(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="relay hub",
        description="Optional terminal Hub banner and coordinator launcher for Relay.",
    )
    parser.add_argument("--banner-only", action="store_true",
                        help="Print the Relay Hub banner, fleet status, and task counts, then exit.")
    parser.add_argument("--install-setup", action="store_true",
                        help="Install the optional /relay-setup multi-choice wizard into ~/.claude/commands/.")
    parser.add_argument("--force", action="store_true",
                        help="With --install-setup: replace an existing ~/.claude/commands/relay-setup.md.")
    parser.add_argument("--dash", action="store_true",
                        help="Start `relay dashboard` in the background before opening Claude Code.")
    args, extra = parser.parse_known_args(argv)

    if args.install_setup:
        code, message = install_setup_command(force=args.force)
        print(message)
        return code

    print(format_banner())
    if args.banner_only:
        return 0

    claude = shutil.which("claude")
    if claude is None:
        print("\nClaude Code (`claude`) is not on PATH. You can still use `relay` commands directly "
              "or run `relay dashboard`.", file=sys.stderr)
        return 1

    dash_proc = None
    if args.dash:
        relay_script = Path(__file__).resolve().parent / "relay.py"
        dash_proc = subprocess.Popen([sys.executable, str(relay_script), "dashboard"],
                                     start_new_session=True)

    cmd = [claude, "--append-system-prompt", HUB_SYSTEM_PROMPT]
    plugin_dir = Path.home() / ".local" / "share" / "relay-hub-plugin"
    if plugin_dir.is_dir() and not plugin_dir.is_symlink() and (plugin_dir / "plugin.json").is_file():
        cmd += ["--plugin-dir", str(plugin_dir)]
    cmd += extra
    try:
        return subprocess.call(cmd)
    finally:
        if dash_proc is not None and dash_proc.poll() is None:
            dash_proc.terminate()
