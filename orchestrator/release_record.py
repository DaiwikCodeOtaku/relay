"""How a closed task was closed, from what the ledger recorded with the
close: proven, closed by the owner without proof, aborted, or not known.

A close counts as verified only through the event written with that very
close. A task an older Relay closed has none, and one closed by hand in the
database has none, so both read as not known. Relay does not guess which.
"""

from dataclasses import dataclass

import db
import session_seen
import settings

COMPLETED = "completed"
CLOSED_UNVERIFIED = "closed_unverified"
ABANDONED = "abandoned"
CLOSED_STATUSES = ("completed", "abandoned")

UNKNOWN_WORDS = "verification unknown: closed before this check, or by an older Relay still running"
NOT_VERIFIED_WORDS = "closed, not verified"


@dataclass(frozen=True)
class Close:
    """`status` is the task's status as every view shows it. `verified` is
    True for a close with its proof, False for one the owner made without,
    and None when there is nothing to say (open, aborted, or not known)."""
    status: str
    verified: bool | None = None
    details: dict | None = None

    @property
    def reason(self) -> str | None:
        """Why the owner closed it without proof, in the owner's words."""
        reason = (self.details or {}).get("reason") if self.status == CLOSED_UNVERIFIED else None
        return reason if isinstance(reason, str) and reason.strip() else None

    @property
    def missing(self) -> list[str]:
        """What was missing when it was closed without proof."""
        found = (self.details or {}).get("missing")
        return [line for line in found if isinstance(line, str)] if isinstance(found, list) else []

    @property
    def words(self) -> str:
        if self.status == CLOSED_UNVERIFIED:
            return NOT_VERIFIED_WORDS
        if self.status == COMPLETED:
            return COMPLETED if self.verified else f"{COMPLETED}, {UNKNOWN_WORDS}"
        return self.status

    @property
    def short_words(self) -> str:
        """For a list's narrow column: what was closed without proof, or
        with none on record, never reads as a plain "completed"."""
        if self.status == CLOSED_UNVERIFIED:
            return NOT_VERIFIED_WORDS
        return f"{COMPLETED} (unknown)" if self.status == COMPLETED and not self.verified else self.status

    def lines(self) -> list[str]:
        """What the views say under the status of a closed task."""
        details = self.details or {}
        if self.status == CLOSED_UNVERIFIED:
            return ([f"Why: {self.reason or 'the reason could not be read'}"]
                    + [f"Missing: {line}" for line in self.missing]
                    + [f"Closed {session_seen.in_words(details.get('session'))}"])
        if self.status != COMPLETED or not self.verified:
            return []
        said = [f"Verified on commit {str(details.get('commit') or '?')[:12]}, closed "
                f"{session_seen.in_words(details.get('session'))}"]
        moved_past = details.get("moved_past")
        for finding in moved_past if isinstance(moved_past, list) else []:
            if isinstance(finding, dict):
                said.append(f"Moved past: {finding.get('phase')}, {finding.get('severity')}: {finding.get('text')}")
        return said

    def as_record(self) -> dict | None:
        """The close as the JSON read API gives it; None for a task that is open."""
        if self.status not in (COMPLETED, CLOSED_UNVERIFIED, ABANDONED):
            return None
        details = self.details or {}
        return {"verified": self.verified, "words": self.words, "reason": self.reason, "missing": self.missing,
                "commit": details.get("commit") if self.verified else None,
                "moved_past": details.get("moved_past") or [] if self.verified else [],
                "session": details.get("session")}


def _close_of(status: str, details: dict | None, moved_since: bool) -> Close:
    decision = (details or {}).get("decision")
    if status == "abandoned" and decision == db.RELEASE_UNVERIFIED:
        return Close(CLOSED_UNVERIFIED, False, details)
    if status == "completed" and decision == db.RELEASE_COMPLETED and not moved_since:
        return Close(COMPLETED, True, details)
    return Close(status)


def closes(conn, statuses: dict[str, str]) -> dict[str, Close]:
    """The close of each of these tasks ({task: status}), from one read."""
    found = db.release_events(conn)
    return {task: _close_of(status, *found.get(task, (None, False))) for task, status in statuses.items()}


def of_task(task_id: str, state: dict, config: dict) -> Close:
    """The close of one task, on either backend. The files backend keeps no
    events: a close without proof is a key of its run.yaml."""
    status = str(state.get("status"))
    if settings._sqlite_enabled(config):
        return closes(settings.get_db_connection(), {task_id: status})[task_id]
    marker = state.get(db.UNVERIFIED_KEY)
    if status == "abandoned" and marker is not None:
        return Close(CLOSED_UNVERIFIED, False, marker if isinstance(marker, dict) else {})
    return Close(status)
