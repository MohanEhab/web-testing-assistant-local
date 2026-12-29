"""Running the tester-approved generated tests in a separate process.

`run_tests` writes the approved code bundle into the run's own folder (`data/runs/<run_id>/`), starts the test
worker (`python -m wta.runner.test_worker`) through `runner.run_worker`, and turns what the worker wrote into a
`TestRunOutcome`. The worker gets the same short environment allow-list as the inspection worker, so no key can
reach the generated code, and it has a hard time limit after which its whole process tree, browser included, is
killed.

`run_tests` never raises. A job that fails its checks, a worker that cannot start, a time-out, a crash or a result
that cannot be trusted all come back as an outcome with status "failed" or "timed_out" and `error` set.

The launcher only trusts what is inside the run folder: the worker's result file and every screenshot or trace a
result names must be inside it, or the run's results are refused. The paths it hands back are relative to the
data folder (`runs/<run_id>/...`), the form `config.resolve_data_path` accepts.

This module also holds the small helpers the worker and its pytest plugin share with the launcher (node ids,
case ids, origin and node-id checks, the environment variable names), so the app process never imports pytest.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field

from wta import config
from wta.codeshape import BASE_PAGE_SOURCE
from wta.inspector.findings import origin_of
from wta.models import CodeBundle, ProgressLine, TestResult, TestRunJob, TestRunOutcome
from wta.runner.runner import ProgressCallback, WorkerOutcome, _inside, now_iso, run_worker, tell

TEST_WORKER_MODULE = "wta.runner.test_worker"

# The worker's time limit: a minute to start the browser, then 45 seconds per test, never more than ten minutes.
TIMEOUT_CAP_S = 600
TIMEOUT_BASE_S = 60
TIMEOUT_PER_TEST_S = 45

# The fixed files of a run folder. `pythonpath = .` lets the specs import `pages.<name>` and `wta_base`.
PYTEST_INI = "[pytest]\npythonpath = .\n"
CONFTEST_SOURCE = Path(__file__).with_name("run_conftest.py")
# Names a generated file may never take: pytest would load a conftest.py or __init__.py as code of its own,
# and wta_base.py is the fixed base page every page object imports.
RESERVED_NAMES = frozenset({"conftest.py", "__init__.py", "wta_base.py"})
FILE_PATTERNS = {
    "page_object": re.compile(r"pages/[a-z][a-z0-9_]*_page\.py"),
    "spec": re.compile(r"specs/test_[a-z0-9_]+\.py"),
}
ROLE_NAMES = {"page_object": "page object", "spec": "spec"}
RUN_SUBFOLDERS = ("pages", "specs", "results", "screenshots", "traces")
SUMMARY_NAME = "summary.json"

# A node id the launcher accepts: one test function of one generated spec, without the browser suffix.
NODE_ID = re.compile(r"(specs/test_[a-z0-9_]+\.py)::test_[A-Za-z0-9_]+")
BROWSER_SUFFIX = "[chromium]"
CASE_ID = re.compile(r"test_(c[0-9]{2})(?:_|$)")

# Set by the worker in its own environment before pytest starts. The run folder's conftest reads the approved
# origin from it; the other stops pytest from loading any installed plugin it was not told to load.
APPROVED_ORIGIN_ENV = "WTA_APPROVED_ORIGIN"
AUTOLOAD_ENV = "PYTEST_DISABLE_PLUGIN_AUTOLOAD"

EXIT_CODE_MEANINGS = {
    2: "interrupted, for example by an error while collecting the tests",
    3: "internal error",
    4: "usage error, for example a test that was not found",
    5: "no tests were collected",
}
COLLECTION_ERRORS_SHOWN = 5
NO_RESULT = "the test worker reported no result for this test"
TIMED_OUT_BEFORE = "the run timed out before this test finished"

# The clock the browser time is measured with; a module name so a test can replace it.
clock = time.monotonic


class WorkerSummary(BaseModel):
    """What the worker writes to results/summary.json. Each result is checked as a TestResult afterwards."""

    model_config = ConfigDict(extra="forbid")

    exit_code: Optional[int]
    collection_errors: list[str] = Field(default_factory=list)
    results: list[dict[str, Any]] = Field(default_factory=list)
    error: Optional[str] = None


class _OutsideRunFolder(Exception):
    """A result names a file outside the run folder."""


# --- Helpers shared with the worker and its plugin -------------------------------------------------------


def normalise_nodeid(nodeid: str) -> str:
    """The node id without the browser suffix pytest-playwright adds ("...::test_c01[chromium]")."""
    return nodeid.removesuffix(BROWSER_SUFFIX)


def case_id_from(nodeid: str) -> Optional[str]:
    """The test case id in a test name such as test_c01_sign_in ("c01"), or None."""
    match = CASE_ID.match(normalise_nodeid(nodeid).rsplit("::", 1)[-1])
    return match.group(1) if match else None


def spec_path_of(nodeid: str) -> str:
    """The spec file part of a node id, for example specs/test_login.py."""
    return nodeid.split("::", 1)[0]


def origin_problems(base_url: str, approved_origin: str) -> list[str]:
    """The base address must be a web address on the approved origin, which must itself be set."""
    try:
        origin = origin_of(base_url)
    except ValueError:  # for example a port number out of range
        origin = ""
    if approved_origin and origin == approved_origin:
        return []
    return [f"the base address {base_url!r} is not on the approved origin {approved_origin!r}"]


def node_id_problems(node_ids: list[str], spec_paths: set[str]) -> list[str]:
    """Each node id must name one test function of a spec in the run, once."""
    if not node_ids:
        return ["no tests were chosen to run"]
    problems: list[str] = []
    seen: set[str] = set()
    for node_id in node_ids:
        match = NODE_ID.fullmatch(node_id)
        if match is None:
            problems.append(f"not a test of a generated spec: {node_id!r}")
        elif match.group(1) not in spec_paths:
            problems.append(f"{node_id}: {match.group(1)} is not in the run folder")
        elif node_id in seen:
            problems.append(f"{node_id} is listed twice")
        seen.add(node_id)
    return problems


def run_timeout_s(test_count: int) -> int:
    """The worker's time limit in seconds for a run of `test_count` tests."""
    return min(TIMEOUT_CAP_S, TIMEOUT_BASE_S + TIMEOUT_PER_TEST_S * test_count)


def job_timeout_s(job: TestRunJob) -> int:
    """The time limit for this job: the job's own `timeout_s` when it is positive, but never more than
    `run_timeout_s` allows, so a caller may shorten a run but never lengthen it."""
    limit = run_timeout_s(len(job.node_ids))
    return min(job.timeout_s, limit) if job.timeout_s > 0 else limit


# --- The run folder -------------------------------------------------------------------------------------


def bundle_problems(bundle: CodeBundle, run_dir: Path) -> list[str]:
    """Why the bundle's files may not be written into the run folder; empty when they may.

    The model already checks the names, but this is the last step before the files become code that pytest
    imports, so the launcher checks again: a reserved name, a name that does not fit its role, a path listed
    twice and a path that resolves outside the run folder are all refused.
    """
    problems: list[str] = []
    seen: set[str] = set()
    for item in bundle.files:
        path = item.path
        name = path.replace("\\", "/").rsplit("/", 1)[-1]
        pattern = FILE_PATTERNS.get(item.role)
        if name.lower() in RESERVED_NAMES:
            problems.append(f"a generated file may not be named {name} ({path})")
        elif pattern is None or not pattern.fullmatch(path):
            problems.append(f"{path!r} is not an allowed path for a {ROLE_NAMES.get(item.role, repr(item.role))} file")
        elif path in seen:
            problems.append(f"{path} appears more than once")
        elif not _inside(run_dir / path, run_dir):
            problems.append(f"{path} would be written outside the run folder")
        seen.add(path)
    return problems


def _write_text(path: Path, text: str) -> None:
    """Write text as UTF-8 with the line ends it has (LF), also on Windows."""
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def prepare_run_folder(run_dir: Path, bundle: CodeBundle) -> None:
    """Write the fixed files and the bundle into a new, empty run folder.

    Raises ValueError, before writing anything, when the bundle has a file that may not be written or when the
    folder is already in use.
    """
    problems = bundle_problems(bundle, run_dir)
    if problems:
        raise ValueError("; ".join(problems))
    if run_dir.exists() and (not run_dir.is_dir() or any(run_dir.iterdir())):
        raise ValueError("the run folder is already in use")
    run_dir.mkdir(parents=True, exist_ok=True)
    for name in RUN_SUBFOLDERS:
        (run_dir / name).mkdir(exist_ok=True)
    _write_text(run_dir / "pytest.ini", PYTEST_INI)
    # Read as text, so a checkout with CRLF line ends still gives the run an LF copy like every other file.
    _write_text(run_dir / "conftest.py", CONFTEST_SOURCE.read_text(encoding="utf-8"))
    _write_text(run_dir / "wta_base.py", BASE_PAGE_SOURCE)
    _write_text(run_dir / "pages" / "__init__.py", "")
    for item in bundle.files:
        _write_text(run_dir / item.path, item.text)


# --- Reading what the worker wrote ---------------------------------------------------------------------


def _data_path(run_dir: Path, run_id: str, relative: str) -> Optional[str]:
    """A path from a result, relative to the run folder, as a path relative to the data folder.

    Raises _OutsideRunFolder for a path that is absolute or leads outside the run folder. Returns None for a file
    that does not exist, so a missing screenshot is simply not listed.
    """
    if PureWindowsPath(relative).anchor or PurePosixPath(relative).is_absolute():
        raise _OutsideRunFolder(repr(relative))
    target = run_dir / relative
    if not _inside(target, run_dir):
        raise _OutsideRunFolder(repr(relative))
    if not target.is_file():
        return None
    return f"runs/{run_id}/{target.resolve().relative_to(run_dir.resolve()).as_posix()}"


def _result(job: TestRunJob, run_dir: Path, item: Any) -> TestResult:
    """One result as the plugin wrote it, checked, with its file paths made relative to the data folder.

    The run id, case id and spec path are set here, not taken from the worker: results are matched to the
    requested tests by node id, so the case and spec shown with a result must be the ones its node id names.
    """
    if not isinstance(item, dict):
        raise ValueError("a result is not an object")
    result = TestResult.model_validate({**item, "run_id": job.run_id})
    shots = [_data_path(run_dir, job.run_id, path) for path in result.screenshot_paths]
    trace = _data_path(run_dir, job.run_id, result.trace_path) if result.trace_path else None
    return result.model_copy(update={"case_id": case_id_from(result.nodeid), "spec_path": spec_path_of(result.nodeid),
                                     "screenshot_paths": [path for path in shots if path], "trace_path": trace})


def _missing(job: TestRunJob, node_id: str, message: str) -> TestResult:
    return TestResult(run_id=job.run_id, nodeid=node_id, case_id=case_id_from(node_id), spec_path=spec_path_of(node_id),
                      outcome="error", duration_ms=0, message=message)


def _complete(job: TestRunJob, results: list[TestResult], missing_message: str) -> list[TestResult]:
    """One result per requested test, in the requested order; the first result for a test wins, and results for
    tests that were not requested are dropped."""
    found: dict[str, TestResult] = {}
    for result in results:
        found.setdefault(normalise_nodeid(result.nodeid), result)
    return [found.get(node_id) or _missing(job, node_id, missing_message) for node_id in job.node_ids]


def _partial_results(job: TestRunJob, run_dir: Path) -> list[TestResult]:
    """The per-test result files a timed-out worker managed to write; one that cannot be read is skipped."""
    results: list[TestResult] = []
    for path in sorted((run_dir / "results").glob("*.json")):
        if path.name == SUMMARY_NAME:
            continue
        try:
            results.append(_result(job, run_dir, json.loads(path.read_text(encoding="utf-8"))))
        except (ValueError, OSError, _OutsideRunFolder):
            continue
    return results


def _first_line(error: BaseException) -> str:
    text = str(error).strip()
    return text.splitlines()[0] if text else type(error).__name__


def _failed(error: str, browser_ms: int = 0, results: Optional[list[TestResult]] = None) -> TestRunOutcome:
    return TestRunOutcome(status="failed", results=results or [], browser_ms=browser_ms, error=error)


def _outcome_from(job: TestRunJob, run_dir: Path, worker: WorkerOutcome, timeout_s: int, browser_ms: int) -> TestRunOutcome:
    if worker.timed_out:
        return TestRunOutcome(status="timed_out", browser_ms=browser_ms,
                              results=_complete(job, _partial_results(job, run_dir), TIMED_OUT_BEFORE),
                              error=f"timed out after {timeout_s} s; the worker and its browser were stopped")
    stopped = f"the test worker stopped without a result (exit code {worker.exit_code}); see worker.log"
    path = worker.result_path
    if path is None:
        return _failed(stopped, browser_ms)
    if not _inside(path, run_dir):
        return _failed("the test worker named a result file outside the run folder; its results were refused", browser_ms)
    if not path.is_file():
        return _failed(stopped, browser_ms)
    try:
        summary = WorkerSummary.model_validate_json(path.read_text(encoding="utf-8"))
        results = [_result(job, run_dir, item) for item in summary.results]
    except _OutsideRunFolder as error:
        return _failed(f"a result names a file outside the run folder: {error}; the run's results were refused", browser_ms)
    except (ValueError, OSError) as error:
        return _failed(f"the test worker wrote a result that cannot be read: {_first_line(error)}", browser_ms)
    if summary.error:
        return _failed(f"the test worker refused the job: {summary.error}", browser_ms)
    if summary.exit_code not in (0, 1):
        meaning = EXIT_CODE_MEANINGS.get(summary.exit_code, "unknown") if summary.exit_code is not None else "unknown"
        details = "".join(f"; {text}" for text in summary.collection_errors[:COLLECTION_ERRORS_SHOWN])
        return _failed(f"pytest stopped with exit code {summary.exit_code} ({meaning}){details}; see worker.log",
                       browser_ms, _complete(job, results, NO_RESULT))
    return TestRunOutcome(status="done", results=_complete(job, results, NO_RESULT), browser_ms=browser_ms)


# --- The run --------------------------------------------------------------------------------------------


def _run(job: TestRunJob, bundle: CodeBundle,
         on_progress: Optional[ProgressCallback]) -> tuple[TestRunOutcome, Optional[WorkerOutcome]]:
    try:
        run_dir = config.run_dir(job.run_id)
    except ValueError as error:
        return _failed(f"the run could not be prepared: {error}"), None
    problems: list[str] = []
    if Path(job.run_dir).resolve() != run_dir.resolve():
        problems.append("the job's run folder is not the run's own folder in the data folder")
    problems += origin_problems(job.base_url, job.approved_origin)
    problems += node_id_problems(job.node_ids, {item.path for item in bundle.files if item.role == "spec"})
    if problems:
        return _failed("the run could not be prepared: " + "; ".join(problems)), None
    try:
        prepare_run_folder(run_dir, bundle)
    except ValueError as error:
        return _failed(f"the run could not be prepared: {error}"), None

    timeout_s = job_timeout_s(job)
    started = clock()
    try:
        worker = run_worker(TEST_WORKER_MODULE, job.model_dump_json(), run_dir, timeout_s, on_progress)
    except OSError as error:
        return _failed(f"could not start the test worker: {error}"), None
    browser_ms = max(0, round((clock() - started) * 1000))
    return _outcome_from(job, run_dir, worker, timeout_s, browser_ms), worker


def run_tests(job: TestRunJob, bundle: CodeBundle, on_progress: Optional[ProgressCallback] = None) -> TestRunOutcome:
    """Run the approved tests of `bundle` named in `job` and return the outcome. Never raises.

    The listener gets the worker's progress lines (collecting, test_started, test_finished, done) and, when the
    run did not finish, one "failed" line with the error, unless the worker already sent one.
    """
    worker: Optional[WorkerOutcome] = None
    try:
        outcome, worker = _run(job, bundle, on_progress)
    except Exception as error:  # the run must always end with an outcome the app can store
        outcome = _failed(f"the test run stopped unexpectedly: {type(error).__name__}: {error}")
    if outcome.status != "done" and not (worker and any(line.step == "failed" for line in worker.progress)):
        tell(on_progress, ProgressLine(step="failed", message=outcome.error or outcome.status, at=now_iso()))
    return outcome
