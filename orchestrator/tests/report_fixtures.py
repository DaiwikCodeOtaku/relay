"""The findings section a scripted role puts in its report, so that a
report a test writes says what a real one must."""

HEAD = "## Rated findings\n\n| # | Severity | Origin | Finding | Place |\n| --- | --- | --- | --- | --- |\n"
CLEAN = ("approved", "pass", "secure")
WITH_A_MEDIUM = ("approved_with_warnings", "pass_with_concerns", "findings")
WITH_A_HIGH = ("changes_requested", "fail", "critical-findings")


def row(severity: str, text: str, origin: str = "introduced", number: int = 1) -> str:
    return f"| {number} | {severity} | {origin} | {text} | app.py:{number} |\n"


def findings_for(verdict: str) -> str:
    """The section that goes with a verdict: `None.` for a clean one, one
    finding for the others, nothing for a verdict of a role that rates none."""
    if verdict in CLEAN:
        return "\n## Rated findings\n\nNone.\n"
    if verdict in WITH_A_MEDIUM:
        return "\n" + HEAD + row("medium", "The empty case is not covered.")
    if verdict in WITH_A_HIGH:
        return "\n" + HEAD + row("high", "The input is not checked.")
    return ""
