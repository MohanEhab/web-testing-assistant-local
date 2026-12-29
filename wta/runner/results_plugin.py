"""The pytest plugin that records a test run's results inside the test worker.

The worker loads it with `-p wta.runner.results_plugin`. For each test it writes `results/<slug>.json`, and at
the end `results/summary.json`; it sends progress lines (collecting, test_started, test_finished, done) and the
final `RESULT <path>` line on the worker's protocol channel, which is not the standard output the tests print to.

A result carries what the tester needs to judge a failure without reading a traceback: the outcome, Playwright's
expected and actual values when the failure was an expectation, the line of the spec that failed, and the
screenshots and trace the run folder's conftest saved. Everything a result names is relative to the run folder;
the launcher checks it and rewrites it relative to the data folder.

The worker imports this module before pytest loads it as a plugin, so pytest could not rewrite its asserts and
would warn about it. The mark PYTEST_DONT_REWRITE tells pytest not to try; the module uses no assert statements.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Generator, Iterable, Optional, TextIO

import pytest

from wta.models import ProgressLine
from wta.runner.runner import PROGRESS_PREFIX, RESULT_PREFIX, now_iso
from wta.runner.test_runner import SUMMARY_NAME, case_id_from, normalise_nodeid, spec_path_of

# The user property the conftest stores its notes under (blocked requests, missing screenshots or traces).
NOTES_PROPERTY = "wta_notes"
EVENTS_PROPERTY = "wta_browser_events"
NOTES_LIMIT = 20
MESSAGE_LIMIT = 4000
VALUE_LIMIT = 500
COLLECTION_ERROR_LIMIT = 2000
# Keep room for the workspace, run ID and screenshot suffix under Windows path limits.
# Only the human-readable prefix is shortened. IDs and the hash still use the full name.
SLUG_LIMIT = 40
CUT_MARK = "[cut]"

ACTUAL_MARK = "\nActual value: "
LOG_MARKS = (" \nCall log:\n", " \nAria snapshot:\n")
ARIA_MARK = "\nAria snapshot:"
ERROR_MARK = "\nError: "
# "Locator expected to have text 'Log in'", "Page URL expected to be '...'", "Locator expected not to be checked".
EXPECTATION = re.compile(r"(?s)[A-Z][A-Za-z ]*? expected (not )?to (.*)")


@dataclass(frozen=True)
class Phase:
    """One phase (setup, call or teardown) of one test as pytest reported it."""

    when: str
    outcome: str
    duration_s: float
    text: str = ""


@dataclass(frozen=True)
class Failure:
    """The first exception a test raised: its phase, type, text and traceback frames (file, 1-based line)."""

    when: str
    type_name: str
    text: str
    frames: tuple[tuple[str, int], ...]


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - len(CUT_MARK)] + CUT_MARK


# --- Messages ---------------------------------------------------------------------------------------------


def parse_assertion(text: str) -> tuple[Optional[str], Optional[str]]:
    """The expected and actual values of a failed Playwright expectation, or (None, None).

    Playwright's message is "<what> expected [not] to <condition> ['<value>']", then "Actual value: <value>",
    then an optional "Error: ..." line, the call log and an aria snapshot.
    """
    text = text.removeprefix("AssertionError: ")
    at = text.find(ACTUAL_MARK)
    if at < 0:
        return None, None
    head, rest = text[:at], text[at + len(ACTUAL_MARK):]
    match = EXPECTATION.fullmatch(head)
    if match is None:
        return None, None
    ends = [rest.find(mark) for mark in LOG_MARKS if mark in rest]
    rest = rest[:min(ends)] if ends else rest.removesuffix(" ")
    actual, _, error = rest.partition(ERROR_MARK)
    if actual == "None" and error:
        actual = error.strip()  # nothing matched: the error says why ("element(s) not found")
    negated, condition = match.group(1), match.group(2)
    quote = condition.find(" '")
    if quote >= 0 and condition.endswith("'"):
        expected = condition[quote + 2:-1]
    else:
        expected = condition.removeprefix("be ")
    if negated:
        expected = f"not {expected}" if expected else "not an empty string"
    return _value(expected), _value(actual)


def _value(text: str) -> str:
    return text if len(text) <= VALUE_LIMIT else text[:VALUE_LIMIT - 1] + "…"


def clean_message(type_name: str, text: str) -> str:
    """The failure message the tester reads: the exception type and text with the call log, without the long aria
    snapshot of the page, cut to MESSAGE_LIMIT characters."""
    text = text.split(ARIA_MARK, 1)[0]
    return _cut(f"{type_name}: {text}".rstrip(), MESSAGE_LIMIT)


# --- Names ------------------------------------------------------------------------------------------------


def slug(nodeid: str) -> str:
    """A file name for a test: a readable part made of [A-Za-z0-9_] only, then 8 hex characters of a hash of
    the whole node id, so two node ids that read alike never share a file."""
    nodeid = normalise_nodeid(nodeid)
    readable = re.sub(r"[^A-Za-z0-9_]+", "_", nodeid).strip("_")[:SLUG_LIMIT] or "test"
    return f"{readable}-{hashlib.sha256(nodeid.encode('utf-8')).hexdigest()[:8]}"


# --- One result -------------------------------------------------------------------------------------------


def outcome_of(phases: list[Phase]) -> str:
    """failed when the test body failed; error when anything else did not pass or the body never ran."""
    if any(phase.when == "call" and phase.outcome == "failed" for phase in phases):
        return "failed"
    if not any(phase.when == "call" for phase in phases) or any(phase.outcome != "passed" for phase in phases):
        return "error"
    return "passed"


def duration_of(phases: list[Phase]) -> int:
    """The time of the test body in milliseconds; when it never ran, the time of the phases that did."""
    calls = [phase.duration_s for phase in phases if phase.when == "call"]
    return round((calls[0] if calls else sum(phase.duration_s for phase in phases)) * 1000)


def spec_location(frames: Iterable[tuple[str, int]], spec_file: Path) -> Optional[int]:
    """The line of the last traceback frame inside the spec file: the spec's own line that failed."""
    target = os.path.normcase(os.path.realpath(spec_file))
    line = None
    for path, number in frames:
        if os.path.normcase(os.path.realpath(path)) == target:
            line = number
    return line


def source_line(path: Path, line: int) -> str:
    """The text of one line of a file, stripped; "" when it cannot be read."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return lines[line - 1].strip() if 1 <= line <= len(lines) else ""


def notes_from(user_properties: Iterable[tuple[str, Any]]) -> list[str]:
    """The notes the conftest stored on a test."""
    notes: list[str] = []
    for name, value in user_properties:
        if name == NOTES_PROPERTY and isinstance(value, list):
            notes.extend(str(note) for note in value)
    return notes


def failure_from(call: pytest.CallInfo[Any]) -> Optional[Failure]:
    """The exception of one phase, or None when it raised none or only skipped the test."""
    excinfo = call.excinfo
    if excinfo is None or excinfo.errisinstance(pytest.skip.Exception):
        return None
    frames = tuple((str(entry.path), entry.lineno + 1) for entry in excinfo.traceback)
    return Failure(when=call.when, type_name=excinfo.typename, text=str(excinfo.value), frames=frames)


def build_result(nodeid: str, phases: list[Phase], failure: Optional[Failure], notes: list[str],
                 run_dir: Path) -> dict[str, Any]:
    """The result of one test, as written to results/<slug>.json (no run id; paths relative to the run folder)."""
    nodeid = normalise_nodeid(nodeid)
    name = slug(nodeid)
    spec_path = spec_path_of(nodeid)
    outcome = outcome_of(phases)
    message, expected, actual, failing_line, failing_source = "", None, None, None, ""
    if failure is not None:
        message = clean_message(failure.type_name, failure.text)
        if failure.when == "call":
            expected, actual = parse_assertion(failure.text)
        failing_line = spec_location(failure.frames, run_dir / spec_path)
        if failing_line is not None:
            failing_source = source_line(run_dir / spec_path, failing_line)
    elif outcome == "error":
        texts = [phase.text for phase in phases if phase.outcome != "passed" and phase.text]
        message = texts[0] if texts else "the test did not run"
    if notes:
        shown = notes[:NOTES_LIMIT]
        if len(notes) > NOTES_LIMIT:
            shown.append(f"and {len(notes) - NOTES_LIMIT} more blocked or missing items")
        message = "\n".join([message, *shown] if message else shown)
    files = [f"screenshots/{name}-failure.png", f"screenshots/{name}-end.png"]
    trace = f"traces/{name}.zip"
    return {
        "nodeid": nodeid,
        "case_id": case_id_from(nodeid),
        "spec_path": spec_path,
        "outcome": outcome,
        "duration_ms": duration_of(phases),
        "message": message,
        "expected": expected,
        "actual": actual,
        "failing_line": failing_line,
        "failing_source": failing_source,
        "screenshot_paths": [path for path in files if (run_dir / path).is_file()],
        "trace_path": trace if (run_dir / trace).is_file() else None,
    }


# --- The protocol -----------------------------------------------------------------------------------------


def progress_line(step: str, message: str) -> str:
    """One progress line in the runner's protocol."""
    return PROGRESS_PREFIX + ProgressLine(step=step, message=message, at=now_iso()).model_dump_json() + "\n"


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")


def write_summary(run_dir: Path, exit_code: Optional[int], collection_errors: list[str], results: list[dict[str, Any]],
                  error: Optional[str] = None) -> Path:
    """Write results/summary.json and return its path."""
    path = run_dir / "results" / SUMMARY_NAME
    _write_json(path, {"exit_code": exit_code, "collection_errors": collection_errors, "results": results,
                       "error": error})
    return path


class ResultsRecorder:
    """The plugin object: collects each test's phases and first failure, and writes the results."""

    def __init__(self, run_dir: Path, channel: TextIO) -> None:
        self.run_dir = Path(run_dir)
        self.channel = channel
        self.results: list[dict[str, Any]] = []
        self.collection_errors: list[str] = []
        self._phases: dict[str, list[Phase]] = {}
        self._failures: dict[str, Failure] = {}

    def _send(self, text: str) -> None:
        self.channel.write(text)
        self.channel.flush()

    def _progress(self, step: str, message: str) -> None:
        self._send(progress_line(step, message))

    def pytest_collection_finish(self, session: Any) -> None:
        count = len(session.items)
        self._progress("collecting", f"Found {count} test{'' if count == 1 else 's'}")

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        if report.failed:
            where = report.nodeid or "collection"
            self.collection_errors.append(_cut(f"{where}: {report.longrepr}", COLLECTION_ERROR_LIMIT))

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_call(self, item: Any) -> None:
        self._progress("test_started", f"Running {normalise_nodeid(item.nodeid)}")

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self, item: Any, call: pytest.CallInfo[Any]) -> Generator[None, Any, None]:
        if item.nodeid not in self._failures:
            failure = failure_from(call)
            if failure is not None:
                self._failures[item.nodeid] = failure
        yield

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        text = ""
        if report.skipped:
            reason = report.longrepr[2] if isinstance(report.longrepr, tuple) else report.longrepr
            text = f"skipped: {reason}"
        self._phases.setdefault(report.nodeid, []).append(
            Phase(when=report.when, outcome=report.outcome, duration_s=report.duration, text=text))

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_protocol(self, item: Any, nextitem: Any) -> Generator[None, Any, None]:
        yield
        result = build_result(item.nodeid, self._phases.pop(item.nodeid, []), self._failures.pop(item.nodeid, None),
                              notes_from(item.user_properties), self.run_dir)
        for name, events in item.user_properties:
            if name == EVENTS_PROPERTY and isinstance(events, list):
                result["browser_events"] = [kind for kind in ("click", "invalid", "submit") if kind in events]
        _write_json(self.run_dir / "results" / f"{slug(item.nodeid)}.json", result)
        self.results.append(result)
        self._progress("test_finished", f"{result['nodeid']}: {result['outcome']}")

    def pytest_sessionfinish(self, session: Any, exitstatus: int) -> None:
        path = write_summary(self.run_dir, int(exitstatus), self.collection_errors, self.results)
        counts = {outcome: sum(1 for result in self.results if result["outcome"] == outcome)
                  for outcome in ("passed", "failed", "error")}
        self._progress("done", f"{counts['passed']} passed, {counts['failed']} failed, {counts['error']} errors")
        self._send(f"{RESULT_PREFIX}{path}\n")


# The worker's protocol channel; standard output when the plugin is loaded some other way.
_channel: Optional[TextIO] = None


def set_channel(stream: Optional[TextIO]) -> None:
    """Tell the plugin where to send its progress and result lines (called by the worker before pytest starts)."""
    global _channel
    _channel = stream


def pytest_configure(config: Any) -> None:
    config.pluginmanager.register(ResultsRecorder(config.rootpath, _channel if _channel is not None else sys.stdout),
                                  "wta-results-recorder")
