"""Test counts from what a test tool prints, for a project that names no
JUnit report.

Relay looks for the summaries of tools it knows, over the whole of a run's
output, and adds them up. It never guesses: output with no summary it knows
gives no counts, and so does a summary that starts and never ends, or that names an outcome Relay
does not know. A summary is only text, so a program that prints one can be counted by it. The
project's test command decides that, as it decides what the tests are.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

# A summary is one short line. A longer line is not one.
MAX_LINE = 400
_COLOR = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_NAMES = ("tests", "failures", "errors", "skipped")

# Words in "3 passed, 1 failed" lists, by what they add to.
_PASSED = {"passed", "xpassed", "pass", "passing", "succeeded"}
_FAILED = {"failed", "fail", "failing", "failure", "failures", "invalid", "cancelled"}
_ERRORS = {"error", "errors"}
_SKIPPED = {"skipped", "skip", "skips", "xfailed", "todo", "pending", "ignored", "excluded", "incomplete", "risky"}
# Words that say nothing about how many tests ran.
_ASIDE = {"warning", "warnings", "deselected", "rerun", "reruns", "total", "tests", "subtests passed",
          "subtests skipped", "filtered out", "measured", "assertions", "steps"}
_FAILED_ASIDE = {"subtests failed"}
_OUTCOMES = _PASSED | _FAILED | _ERRORS | _SKIPPED


class _Counter:
    """What the summaries read so far add up to."""

    def __init__(self) -> None:
        self.found = False
        self.unfinished = False
        self.unknown = False  # a summary held an outcome this reader does not know
        self.counts = dict.fromkeys(_NAMES, 0)

    def add(self, passed: int = 0, failures: int = 0, errors: int = 0, skipped: int = 0,
            tests: int | None = None) -> None:
        self.found = True
        self.counts["failures"] += failures
        self.counts["errors"] += errors
        self.counts["skipped"] += skipped
        self.counts["tests"] += passed + failures + errors + skipped if tests is None else tests

    def add_words(self, pairs: list[tuple[int, str]]) -> bool:
        """Add a list such as [(3, "passed"), (1, "failed")]. False, adding
        nothing, when it holds a word no summary uses."""
        sums = {"passed": 0, "failures": 0, "errors": 0, "skipped": 0}
        for number, word in pairs:
            for name, words in (("passed", _PASSED), ("failures", _FAILED | _FAILED_ASIDE), ("errors", _ERRORS),
                                ("skipped", _SKIPPED)):
                if word in words:
                    sums[name] += number
                    break
            else:
                if word not in _ASIDE:
                    # Among words it knows it is a summary; alone it is prose.
                    self.unknown |= any(known in _OUTCOMES for _, known in pairs)
                    return False
        self.add(**sums)
        return True

    def end(self) -> None:
        """The output is over."""


def _pairs(text: str, separator: str) -> list[tuple[int, str]] | None:
    """"3 passed, 1 failed" as [(3, "passed"), (1, "failed")], or None."""
    pairs = []
    for part in text.split(separator):
        found = re.fullmatch(r"(\d+) ([a-z][a-z ]*)", part.strip())
        if not found:
            return None
        pairs.append((int(found[1]), found[2]))
    return pairs


def _numbers(found: re.Match) -> list[int]:
    return [int(group or 0) for group in found.groups()]


# --- One reader for each tool. Each is handed every line, in order. ---

_PYTEST = re.compile(r"(?:=+ )?(\d+ [a-z][a-z0-9 ,]*?) in [\d.]+s(?: \([^()]*\))?(?: =+)?")
_PYTEST_NONE = re.compile(r"(?:=+ )?no tests (?:ran|collected)(?: \([^()]*\))? in [\d.]+s(?: \([^()]*\))?(?: =+)?")


class _Pytest(_Counter):
    def read(self, line: str) -> None:
        if _PYTEST_NONE.fullmatch(line):
            self.add()
        elif found := _PYTEST.fullmatch(line):
            pairs = _pairs(found[1], ",")
            if pairs:
                self.add_words(pairs)


class _Unittest(_Counter):
    """"Ran 5 tests in 0.1s", and then "OK (skipped=1)" or "FAILED (failures=1)"."""
    _ran = None

    def read(self, line: str) -> None:
        if found := re.fullmatch(r"Ran (\d+) tests? in [\d.]+s", line):
            self._ran = int(found[1])
            self.found = self.unfinished = True
        elif self._ran is not None and (found := re.fullmatch(r"(OK|FAILED|NO TESTS RAN)(?: \((.*)\))?", line)):
            named = dict(re.findall(r"([a-z][a-z ]*)=(\d+)", found[2] or ""))
            failures = int(named.get("failures", 0)) + int(named.get("unexpected successes", 0))
            errors = int(named.get("errors", 0))
            if found[1] == "FAILED" and not failures + errors:
                errors = 1
            # An error in a class's set-up is an error with no test counted for it.
            self.add(tests=max(self._ran, failures + errors), failures=failures, errors=errors,
                     skipped=int(named.get("skipped", 0)) + int(named.get("expected failures", 0)))
            self.unknown |= bool(set(named) - {"failures", "errors", "skipped", "expected failures",
                                               "unexpected successes"})
            self._ran, self.unfinished = None, False


class _FilesThenTests(_Counter):
    """A tool that prints a line for the test files and then one for the
    tests. A file that would not load has no tests, so it shows only in the
    first. It stays an error when no line with tests follows."""
    _broken_files = 0

    def files(self, broken: int) -> None:
        self.end()
        self._broken_files = broken

    def end(self) -> None:
        if self._broken_files:
            self.add(errors=self._broken_files)
        self._broken_files = 0


class _Jest(_FilesThenTests):
    """Jest's "Test Suites:" and "Tests:" lines."""

    def read(self, line: str) -> None:
        found = re.fullmatch(r"(Test Suites|Tests): +(\d+ .*\d+ total)", line)
        if not found:
            return
        numbers = {word: number for number, word in _pairs(found[2], ",") or []}
        self.unknown |= bool(set(numbers) - {"failed", "skipped", "todo", "passed", "total"}) or not numbers
        if found[1] == "Test Suites":
            self.files(broken=numbers.get("failed", 0))
        elif numbers:
            failed = numbers.get("failed", 0)
            self.add(tests=numbers["total"], failures=failed, errors=0 if failed else self._broken_files,
                     skipped=sum(numbers.get(word, 0) for word in ("skipped", "todo")))
            self._broken_files = 0


class _Vitest(_FilesThenTests):
    """Vitest's "Tests" line, after its "Test Files" line and before "Errors"."""

    def read(self, line: str) -> None:
        if found := re.fullmatch(r"Errors  (\d+) errors?", line):
            self.add(errors=int(found[1]))
            return
        found = re.fullmatch(r"(Test Files|Tests)  (?:no tests|(\d+ .+) \((\d+)\))", line)
        if not found:
            return
        pairs = _pairs(found[2], "|") if found[2] else []
        self.unknown |= pairs is None
        failed = sum(number for number, word in pairs or [] if word == "failed")
        if found[1] == "Test Files":
            self.files(broken=failed)
        elif pairs is not None and self.add_words(pairs):
            if failed:  # the failed tests are what the failed files are about
                self._broken_files = 0
            self.end()


class _Lines(_Counter):
    """Tools that put each number on a line of its own: Mocha, Bun, and
    Node's own runner."""

    def read(self, line: str) -> None:
        if found := re.fullmatch(r"(\d+) (passing)(?: \([^()]*\))?|(\d+) (failing|pending)", line):
            self.add_words([(int(found[1] or found[3]), found[2] or found[4])])
        elif found := re.fullmatch(r"(\d+) (pass|fail|skip|todo)", line):
            self.add_words([(int(found[1]), found[2])])
        elif found := re.fullmatch(r"(?:ℹ|#) (pass|fail|cancelled|skipped|todo) (\d+)", line):
            self.add_words([(int(found[2]), found[1])])


class _Go(_Counter):
    """`go test -v`: one line for each test. Without -v Go prints no tests,
    and a package that would not build prints only a FAIL line."""

    def read(self, line: str) -> None:
        if found := re.match(r"--- (PASS|FAIL|SKIP): \S", line):
            word = {"PASS": "passed", "FAIL": "failed", "SKIP": "skipped"}[found[1]]
            self.add_words([(1, word)])
        elif re.match(r"FAIL\t\S+", line) and not self.counts["failures"]:
            self.add(errors=1)


_DOTNET = re.compile(r"(?:Passed!|Failed!|Skipped!) +- Failed: +(\d+), Passed: +(\d+), Skipped: +(\d+), Total: +(\d+)\b.*")
_DOTNET_SUMMARY = re.compile(r"Test summary: total: (\d+), failed: (\d+), succeeded: (\d+), skipped: (\d+)\b.*")


class _Dotnet(_Counter):
    """One line for each test project, or one summary for them all. When
    both are printed they are the same tests, so the first kind seen counts."""
    _kind = None

    def read(self, line: str) -> None:
        for kind, pattern in (("project", _DOTNET), ("summary", _DOTNET_SUMMARY)):
            found = pattern.fullmatch(line)
            if not found or self._kind not in (None, kind):
                continue
            self._kind = kind
            numbers = _numbers(found)
            failed, skipped, total = ((numbers[0], numbers[2], numbers[3]) if kind == "project"
                                      else (numbers[1], numbers[3], numbers[0]))
            self.add(tests=total, failures=failed, skipped=skipped)


class _Swift(_Counter):
    """XCTest prints a line for each suite and one for all of them, which is
    the one that counts. Swift Testing prints one line for the whole run."""
    _whole_run = False

    def read(self, line: str) -> None:
        if line.startswith("Test Suite '"):
            self._whole_run = bool(re.match(r"Test Suite '(?:All|Selected) tests' (?:passed|failed)", line))
        elif self._whole_run and (found := re.match(
                r"Executed (\d+) tests?, with (?:(\d+) tests? skipped and )?(\d+) failures?", line)):
            tests, skipped, failures = _numbers(found)
            # One test can fail more than once.
            self.add(tests=tests, skipped=skipped, failures=min(failures, max(tests - skipped, 1)))
            self._whole_run = False
        elif found := re.search(r"Test run with (\d+) tests?(?: in \d+ suites?)? (passed|failed) after", line):
            tests = int(found[1])
            self.add(tests=tests, failures=1 if found[2] == "failed" else 0)


_ONE_LINE = (
    # cargo test: a line for each binary
    re.compile(r"test result: (?:ok|FAILED)\. (?P<passed>\d+) passed; (?P<failures>\d+) failed; "
               r"(?P<skipped>\d+) ignored; .*"),
    # ExUnit
    re.compile(r"(?:(?P<more>\d+) (?:doctests?|properties|property), )?(?P<tests>\d+) tests?, "
               r"(?P<failures>\d+) failures?(?:, (?P<errors>\d+) invalid)?(?:, (?P<skipped>\d+) skipped)?"
               r"(?:, (?P<excluded>\d+) excluded| \(\d+ excluded\))?"),
    # Minitest
    re.compile(r"(?P<tests>\d+) (?:runs|tests), \d+ assertions, (?P<failures>\d+) failures, "
               r"(?P<errors>\d+) errors, (?P<skipped>\d+) skips"),
    # RSpec
    re.compile(r"(?P<tests>\d+) examples?, (?P<failures>\d+) failures?(?:, (?P<skipped>\d+) pending)?"
               r"(?:, (?P<errors>\d+) errors? occurred outside of examples)?"),
    # PHPUnit
    re.compile(r"OK \((?P<tests>\d+) tests?, \d+ assertions?\)"),
    # Maven's total. The line for each class goes on with the time it took.
    re.compile(r"(?:\[(?:INFO|WARNING|ERROR)\] )?Tests run: (?P<tests>\d+), Failures: (?P<failures>\d+), "
               r"Errors: (?P<errors>\d+), Skipped: (?P<skipped>\d+)"),
    # Deno
    re.compile(r"(?:ok|FAILED) \| (?P<passed>\d+) passed(?: \(\d+ steps?\))? \| (?P<failures>\d+) failed"
               r"(?: \(\d+ steps?\))?(?: \| (?P<skipped>\d+) ignored)?.* \([^()]*\)"),
)


class _OneLine(_Counter):
    """Tools whose whole summary is one line."""

    def read(self, line: str) -> None:
        for pattern in _ONE_LINE:
            found = pattern.fullmatch(line)
            if found:
                numbers = {name: int(value or 0) for name, value in found.groupdict().items()}
                if "tests" in numbers:
                    numbers["tests"] += numbers.pop("more", 0)
                # ", 2 excluded" are among the tests; "(2 excluded)" are not.
                if "excluded" in numbers:
                    numbers["skipped"] += numbers.pop("excluded")
                self.add(**numbers)
                return


class _PhpUnit(_Counter):
    """PHPUnit's "Tests: 3, Assertions: 0, Skipped: 3." A run that is all
    green prints "OK (3 tests, 5 assertions)" instead (_ONE_LINE)."""
    _NOT_RUN = {"Skipped", "Incomplete", "Risky"}
    _NOTICES = {"Warnings", "Deprecations", "Notices", "PHPUnit Warnings", "PHPUnit Deprecations", "PHPUnit Notices"}

    def read(self, line: str) -> None:
        if not (found := re.fullmatch(r"Tests: (\d+), Assertions: (\d+)((?:, [^,:]+: \d+)*)\.", line)):
            return
        numbers = {name: int(number) for name, number in re.findall(r", ([^,:]+): (\d+)", found[3])}
        self.unknown |= bool(set(numbers) - {"Errors", "Failures"} - self._NOT_RUN - self._NOTICES)
        # Older versions count a test that could not be run as a warning.
        not_run = self._NOT_RUN | (set() if int(found[2]) else {"Warnings"})
        tests, errors, failures = int(found[1]), numbers.get("Errors", 0), numbers.get("Failures", 0)
        self.add(tests=tests, errors=errors, failures=failures,
                 skipped=min(tests, sum(numbers.get(name, 0) for name in not_run)))


_READERS = (_Pytest, _Unittest, _Jest, _Vitest, _Lines, _Go, _Dotnet, _Swift, _PhpUnit, _OneLine)


def counts_in(lines: Iterable[str]) -> dict | None:
    """{"tests", "failures", "errors", "skipped"} from every summary in the
    lines, added up, or None when there is none or one was cut short."""
    readers = [reader() for reader in _READERS]
    for line in lines:
        if len(line) > MAX_LINE:
            continue
        line = _COLOR.sub("", line).strip()
        if line:
            for reader in readers:
                reader.read(line)
    for reader in readers:
        reader.end()
    if any(reader.unknown for reader in readers):
        return None
    found = [reader for reader in readers if reader.found]
    if not found or any(reader.unfinished for reader in found):
        return None
    return {name: sum(reader.counts[name] for reader in found) for name in _NAMES}


def _lines_of(path: Path) -> Iterable[str]:
    """The file's lines, holding no more than the start of a long one."""
    with open(path, encoding="utf-8", errors="replace", newline="\n") as output:
        starts_a_line = True
        while piece := output.readline(MAX_LINE + 1):
            if starts_a_line:
                yield piece
            starts_a_line = piece.endswith("\n")


def counts_in_file(path: Path) -> dict | None:
    """The same, from a file of saved output, however large it is."""
    try:
        return counts_in(_lines_of(path))
    except OSError:
        return None
