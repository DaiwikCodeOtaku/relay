"""How many tests ran, read from what the test tool prints when the
project names no report (summary_counts.py), and what a run is without it."""

import json

import pytest

import commands
import evidence
import summary_counts
from tests.evidence_gate_fixtures import project  # noqa: F401  (a fixture)
from tests.git_fixtures import commit_all, git, write_profile
from tests.walk_fixtures import config  # noqa: F401  (a fixture)

# (tool, its output, tests, failures, errors, skipped). Copied from each tool's own output.
KNOWN = [
    ("pytest", "===== 3 passed, 1 skipped, 2 warnings in 0.12s =====", 4, 0, 0, 1),
    ("pytest -q", "3 failed, 5 passed, 1 error in 2.01s", 9, 3, 1, 0),
    ("pytest, long run", "==== 1 failed, 2837 passed, 2 skipped, 1 warning in 351.22s (0:05:51) ====", 2840, 1, 0, 2),
    ("pytest, nothing", "===== no tests ran in 0.01s =====", 0, 0, 0, 0),
    ("unittest", "Ran 5 tests in 0.001s\n\nOK (skipped=1)", 5, 0, 0, 1),
    ("unittest fails", "Ran 5 tests in 0.001s\n\nFAILED (failures=1, errors=2)", 5, 1, 2, 0),
    ("jest", "Test Suites: 2 passed, 2 total\nTests:       1 failed, 1 skipped, 5 passed, 7 total", 7, 1, 0, 1),
    ("jest, a file that would not load",
     "Test Suites: 1 failed, 1 passed, 2 total\nTests:       5 passed, 5 total", 5, 0, 1, 0),
    ("jest, only a file that would not load, after a good run",
     "Test Suites: 1 passed, 1 total\nTests:       1 passed, 1 total\n"
     "Test Suites: 1 failed, 1 total\nTests:       0 total", 2, 0, 1, 0),
    ("jest, the same before a good run",
     "Test Suites: 1 failed, 1 total\nTests:       0 total\n"
     "Test Suites: 1 passed, 1 total\nTests:       1 passed, 1 total", 2, 0, 1, 0),
    ("jest, no line for the tests",
     "Test Suites: 1 passed, 1 total\nTests:       1 passed, 1 total\nTest Suites: 1 failed, 1 total", 2, 0, 1, 0),
    ("vitest, only a file that would not load, after a good run",
     " Test Files  1 passed (1)\n      Tests  1 passed (1)\n Test Files  1 failed (1)\n      Tests  no tests", 2, 0, 1, 0),
    ("vitest, no line for the tests",
     " Test Files  1 passed (1)\n      Tests  1 passed (1)\n Test Files  1 failed (1)", 2, 0, 1, 0),
    ("vitest", " Test Files  1 passed (1)\n      Tests  4 passed | 1 skipped (5)", 5, 0, 0, 1),
    ("mocha", "  5 passing (12ms)\n  1 pending\n  2 failing", 8, 2, 0, 1),
    ("node --test", "ℹ tests 3\nℹ pass 2\nℹ fail 1\nℹ cancelled 0\nℹ skipped 0\nℹ todo 0", 3, 1, 0, 0),
    ("go test -v", "=== RUN   TestA\n--- PASS: TestA (0.00s)\n=== RUN   TestB\n--- FAIL: TestB (0.00s)\nFAIL", 2, 1, 0, 0),
    ("cargo test", "test result: ok. 4 passed; 0 failed; 1 ignored; 0 measured; 0 filtered out; finished in 0.00s\n"
                   "test result: ok. 2 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out", 7, 0, 0, 1),
    ("dotnet test", "Passed!  - Failed:     0, Passed:     7, Skipped:     1, Total:     8, Duration: 12 ms - A.dll", 8, 0, 0, 1),
    ("minitest", "5 runs, 9 assertions, 1 failures, 0 errors, 0 skips", 5, 1, 0, 0),
    ("rspec", "10 examples, 2 failures, 1 pending", 10, 2, 0, 1),
    ("phpunit", "OK (4 tests, 9 assertions)", 4, 0, 0, 0),
    ("phpunit, all skipped", "Tests: 3, Assertions: 0, Skipped: 3.", 3, 0, 0, 3),
    ("phpunit, unfinished tests", "Tests: 5, Assertions: 4, Errors: 1, Failures: 1, Skipped: 1, Incomplete: 1.", 5, 1, 1, 2),
    ("phpunit, tests that could not run", "Tests: 1, Assertions: 0, Warnings: 1.", 1, 0, 0, 1),
    ("phpunit, notices", "Tests: 3, Assertions: 7, Warnings: 4, Deprecations: 9.", 3, 0, 0, 0),
    ("maven", "[INFO] Tests run: 6, Failures: 0, Errors: 1, Skipped: 1", 6, 0, 1, 1),
    ("xctest", "Test Suite 'All tests' passed at 2026-01-01 10:00:00.000.\n"
               "\t Executed 3 tests, with 1 failure (0 unexpected) in 0.002 (0.003) seconds", 3, 1, 0, 0),
    ("mix test", "3 doctests, 12 tests, 1 failure", 15, 1, 0, 0),
    ("deno test", "ok | 5 passed | 0 failed (12ms)", 5, 0, 0, 0),
    ("in color", "\x1b[32m===== \x1b[1m3 passed\x1b[0m\x1b[32m in 0.10s =====\x1b[0m", 3, 0, 0, 0),
]


@pytest.mark.parametrize("output, tests, failures, errors, skipped",
                         [case[1:] for case in KNOWN], ids=[case[0] for case in KNOWN])
def test_known_summaries_count(output, tests, failures, errors, skipped):
    assert summary_counts.counts_in(output.splitlines()) == {
        "tests": tests, "failures": failures, "errors": errors, "skipped": skipped}


@pytest.mark.parametrize("output", [
    "", "All good!", "passed", "3 things passed inspection", "I think 12 tests passed today",
    "Tests: many passed, some total", "Ran 5 tests in 0.001s", "Ran five tests in 0.1s\nOK",
    "PASS", "ok  \texample.com/pkg\t0.003s", "x" * 5000 + " 3 passed in 0.1s", "\x00\xff\x00", "3 passed",
    "-3 passed in 0.1s", "99999999999999999999 cats in 0.1s"])
def test_what_is_no_summary_gives_no_count(output):
    """Prose, half a summary, a line far too long, and bytes that are not
    text: never a guess, and never a crash."""
    assert summary_counts.counts_in(output.splitlines()) is None


@pytest.mark.parametrize("output", [
    "Tests: 3, Assertions: 3, Quarantined: 3.", "3 passed, 2 quarantined in 0.10s",
    "Ran 3 tests in 0.1s\n\nOK (quarantined=3)", "Tests:  3 quarantined, 3 total",
    "      Tests  3 passed | 1 quarantined (4)",
    "3 passed in 0.10s\nTests: 3, Assertions: 3, Quarantined: 3."])
def test_an_outcome_relay_does_not_know_gives_no_count(output):
    assert summary_counts.counts_in(output.splitlines()) is None


def test_prose_beside_a_summary_does_not_spoil_it():
    assert summary_counts.counts_in(["12 files compiled in 0.4s", "3 passed in 0.10s"])["tests"] == 3


def test_a_file_that_is_not_there_or_not_text_gives_no_count(tmp_path):
    assert summary_counts.counts_in_file(tmp_path / "gone") is None
    (tmp_path / "bytes").write_bytes(bytes(range(256)) * 200)
    assert summary_counts.counts_in_file(tmp_path / "bytes") is None


def test_a_summary_before_a_very_long_log_still_counts(tmp_path):
    """The saved log is cut to its end; the count is read before that."""
    log = tmp_path / "log"
    log.write_text("===== 3 passed in 0.10s =====\n" + "noise\n" * 600_000)
    assert summary_counts.counts_in_file(log)["tests"] == 3


# --- what a run is -----------------------------------------------------------

def run_of(tmp_path, script: str, extra: str = "") -> dict:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / ".gitignore").write_text("*.xml\n")
    (repo / "check.sh").write_text(script)
    write_profile(repo, "sh check.sh", extra)
    commit_all(repo, "start")
    return evidence.run_tests(repo, tmp_path / "log.txt").to_record()


def test_a_known_summary_makes_a_run_proof(tmp_path):
    run = run_of(tmp_path, "echo '==== 3 passed, 1 skipped in 0.12s ===='\n")
    assert (run["outcome"], run["tests_run"], run["counts_source"]) == ("passed", 3, "output")
    assert evidence.is_proof(run)


def test_a_failure_in_the_summary_beats_exit_zero(tmp_path):
    run = run_of(tmp_path, "echo '==== 3 passed, 1 failed in 0.12s ===='\nexit 0\n")
    assert run["outcome"] == "failed" and not evidence.is_proof(run)


def test_a_missing_report_fails_whatever_the_console_says(tmp_path):
    run = run_of(tmp_path, "echo '==== 3 passed in 0.12s ===='\n", "test_report: out.xml\n")
    assert run["outcome"] == "failed" and not evidence.is_proof(run)


@pytest.mark.parametrize("totals", [
    'tests="2" failures="3" errors="0" skipped="0"', 'tests="2" failures="0" errors="0" skipped="3"',
    'tests="-1" failures="0" errors="0" skipped="0"', 'tests="0" failures="0" errors="0" skipped="0"',
    'tests="2" failures="1" errors="1" skipped="1"'])
def test_impossible_totals_are_not_a_pass(tmp_path, totals):
    run = run_of(tmp_path, f"echo '<testsuite {totals}/>' > out.xml\n", "test_report: out.xml\n")
    assert run["outcome"] == "failed" and not evidence.is_proof(run)


CLEAN_SUITE = '<testsuite tests="2" failures="0" errors="0" skipped="0"/>'


@pytest.mark.parametrize("root, bad", [('errors="1"', 1), ('failures="1"', 1), ('tests="2" failures="1" errors="1"', 2)])
def test_a_failure_declared_only_on_the_wrapper_is_not_a_pass(tmp_path, root, bad):
    run = run_of(tmp_path, f"echo '<testsuites {root}>{CLEAN_SUITE}</testsuites>' > out.xml\n", "test_report: out.xml\n")
    assert run["counts"]["failures"] + run["counts"]["errors"] == bad
    assert run["outcome"] == "failed" and not evidence.is_proof(run)


@pytest.mark.parametrize("report", [
    '<testsuites><testsuite tests="1" failures="0" errors="0" skipped="0" disabled="1">'
    '<testcase name="a" status="notrun"/></testsuite></testsuites>',
    '<testsuite tests="1" failures="0" errors="0" skipped="0" disabled="1"/>',
    '<testsuite tests="1" failures="0" errors="0"><testcase name="a" status="notrun"/></testsuite>',
    '<testsuite tests="2" failures="0" errors="0" skipped="1" disabled="1"/>',
    '<testsuites tests="1" disabled="1"><testsuite tests="1" failures="0" errors="0"/></testsuites>'])
def test_tests_that_were_all_disabled_did_not_run(tmp_path, report):
    run = run_of(tmp_path, f"echo '{report}' > out.xml\n", "test_report: out.xml\n")
    assert (run["outcome"], run["tests_run"]) == ("failed", 0) and not evidence.is_proof(run)


@pytest.mark.parametrize("root", ["", 'tests="4" failures="1" errors="1" skipped="1"', 'name="all" time="0.1"'])
def test_a_wrappers_totals_are_not_added_to_its_suites(tmp_path, root):
    report = tmp_path / "out.xml"
    report.write_text(f'<testsuites {root}><testsuite tests="2" failures="1" errors="0" skipped="0"/>'
                      '<testsuite tests="2" failures="0" errors="1" skipped="1"/></testsuites>')
    assert evidence.parse_junit_report(report) == {"tests": 4, "failures": 1, "errors": 1, "skipped": 1}


@pytest.mark.parametrize("report", ["", "<testsuite", "[]", "\\000\\377", '<a tests="3"/>',
                                    '<testsuite tests="three" failures="0"/>'])
def test_a_report_that_is_not_one_is_not_a_pass(tmp_path, report):
    run = run_of(tmp_path, f"printf '{report}' > out.xml\n", "test_report: out.xml\n")
    assert run["outcome"] == "failed" and not evidence.is_proof(run)


def test_an_old_report_is_kept_and_not_counted(tmp_path):
    """A report left by an earlier run is not this run's: it does not count,
    and Relay does not move, change or delete it."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / ".gitignore").write_text("*.xml\n")
    write_profile(repo, "true", "test_report: out.xml\n")
    commit_all(repo, "start")
    old = '<testsuite tests="9" failures="0" errors="0" skipped="0"/>'
    (repo / "out.xml").write_text(old)
    run = evidence.run_tests(repo, tmp_path / "log.txt").to_record()
    assert run["outcome"] == "failed" and not evidence.is_proof(run)
    assert (repo / "out.xml").read_text() == old
    assert sorted(path.name for path in repo.iterdir()) == [".git", ".gitignore", ".relay", "out.xml"]


def test_no_count_stops_for_the_owner(project, config):
    """A clean exit with no count is not proof and not the Builder's fault:
    the owner is told what to add, and nothing goes on."""
    write_profile(project.repo, "echo All good")
    commit_all(project.repo, "no report")
    project.start(risky="no").built()
    run = project.events("test_run")[-1]["payload"]
    assert (run["outcome"], run["tests_run"]) == ("not_counted", None)
    for _ in range(3):
        project.next()
    gate = project.status["gate"]
    assert (gate["state"], project.phase, project.steps.count("builder")) == ("waiting_on_owner", "builder", 1)
    assert "JUnit" in json.dumps(gate)
    assert commands.cmd_override("task", "done", config) == 1
    assert not project.closed
