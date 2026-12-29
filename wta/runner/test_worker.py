"""The test worker: runs approved generated tests with pytest in a separate process.

`runner.run_worker` starts it as `python -u -X utf8 -m wta.runner.test_worker` in the run folder, with the short
environment allow-list, and writes the job (a `TestRunJob` as JSON) to its standard input. The worker:

1. checks the job again: the base address must be on the approved origin, and every node id must name a test of
   a spec in the run folder; a job that fails is answered with a summary that carries the error;
2. keeps standard output for the protocol only: it moves its own standard output to the error stream (which
   the runner writes to worker.log), so nothing the tests print can be read as a progress or result line;
3. disables plugin autoload, sets the approved origin and runs pytest with the fixed plugins and options.
   Only an approved form feedback selection adds its observer. The results plugin sends progress and RESULT.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Callable, TextIO, Union

import pytest

from wta.models import TestRunJob
from wta.runner import results_plugin
from wta.runner.form_feedback import FormFeedback
from wta.runner.runner import RESULT_PREFIX
from wta.runner.test_runner import APPROVED_ORIGIN_ENV, AUTOLOAD_ENV, node_id_problems, origin_problems

PytestMain = Callable[..., Union[int, pytest.ExitCode]]


def pytest_arguments(job: TestRunJob, run_dir: Path) -> list[str]:
    """The pytest command line: only the Playwright plugin and the results plugin, the run folder as root and
    the only place conftest files are read from, then the node ids."""
    arguments = [
        "-p", "pytest_playwright.pytest_playwright", "-p", "wta.runner.results_plugin", "-p", "no:cacheprovider",
        "-c", str(run_dir / "pytest.ini"), "--rootdir", str(run_dir), "--confcutdir", str(run_dir),
        "--base-url", job.base_url, "--browser", "chromium",
    ]
    if job.headed:
        arguments.append("--headed")
    arguments += ["--output", str(run_dir / "pw-output"), *job.node_ids]
    return arguments


def pytest_environment(job: TestRunJob) -> dict[str, str]:
    """The two variables the worker adds to its own environment before pytest starts."""
    return {AUTOLOAD_ENV: "1", APPROVED_ORIGIN_ENV: job.approved_origin}


def _spec_paths(run_dir: Path) -> set[str]:
    return {f"specs/{path.name}" for path in (run_dir / "specs").glob("*.py")}


def _answer(channel: TextIO, path: Path) -> None:
    channel.write(f"{RESULT_PREFIX}{path}\n")
    channel.flush()


def run(job_json: str, channel: TextIO, pytest_main: PytestMain = pytest.main, log: TextIO = sys.stderr) -> int:
    """Run one job. Returns 0 when a summary was written and announced on `channel`, 2 when the job could not
    even be read or its run folder is missing (the runner then reports a worker that stopped without a result)."""
    try:
        job = TestRunJob.model_validate_json(job_json)
    except ValueError as error:
        print(f"could not read the job: {str(error).splitlines()[0]}", file=log, flush=True)
        return 2
    run_dir = Path(job.run_dir)
    if not (run_dir / "pytest.ini").is_file():
        print(f"the run folder is not ready: {run_dir}", file=log, flush=True)
        return 2
    problems = origin_problems(job.base_url, job.approved_origin) + node_id_problems(job.node_ids, _spec_paths(run_dir))
    if any(node not in job.node_ids or not texts or not all(text.strip() for text in texts)
           for node, texts in job.form_feedback.items()):
        problems.append("invalid form feedback check for the selected tests")
    if problems:
        _answer(channel, results_plugin.write_summary(run_dir, None, [], [], error="; ".join(problems)))
        return 0

    arguments = pytest_arguments(job, run_dir)
    os.chdir(run_dir)
    os.environ.update(pytest_environment(job))
    print(f"pytest arguments: {' '.join(arguments)}", file=log, flush=True)
    print(f"environment names: {', '.join(sorted(os.environ))}", file=log, flush=True)
    results_plugin.set_channel(channel)
    options = {"plugins": [FormFeedback(job.form_feedback)]} if job.form_feedback else {}
    exit_code = pytest_main(arguments, **options)
    summary = run_dir / "results" / results_plugin.SUMMARY_NAME
    if not summary.is_file():  # pytest stopped before the plugin could write one, for example on a usage error
        _answer(channel, results_plugin.write_summary(run_dir, int(exit_code), [], []))
    return 0


def open_channel() -> TextIO:  # pragma: no cover (needs a real worker process)
    """Keep the real standard output as the protocol channel and send everything else printed to the error stream."""
    protocol = os.dup(1)
    os.dup2(2, 1)
    return os.fdopen(protocol, "w", encoding="utf-8", newline="\n", buffering=1)


def main() -> int:  # pragma: no cover (needs a real worker process)
    job_json = sys.stdin.read()
    channel = open_channel()
    try:
        return run(job_json, channel)
    finally:
        channel.close()


if __name__ == "__main__":  # pragma: no cover (needs a real worker process)
    sys.exit(main())
