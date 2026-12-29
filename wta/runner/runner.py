"""The isolated browser runner.

`run_inspection` starts the inspection worker in a separate process, passes it the job, relays its
progress lines and returns the finished `Inspection`. The worker process is kept apart from the app:

- its environment is a short allow-list (no API key or other secret can reach it);
- its working folder is the job's artifacts folder;
- it has a hard time limit, after which the whole process tree (Python, the Playwright driver and
  every Chromium process) is killed, so no browser is left behind.

The function never raises for a page problem: an unreachable page, a crash or a time-out all come
back as an Inspection with status "failed" and `error` set.

Phase 2 reuses `run_worker` for approved test runs, with another worker module.
"""

from __future__ import annotations

import os
import queue
import signal
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Callable, Optional

from wta.config import SCREENSHOT_FORM_PRIVACY_ENV
from wta.models import Inspection, InspectionJob, ProgressLine

APP_ROOT = Path(__file__).resolve().parents[2]
ON_WINDOWS = sys.platform == "win32"
WORKER_MODULE = "wta.inspector.worker"
# The only environment variables the worker gets. The last four hold no secret: they
# tell a visible browser on a Linux desktop where the screen is, and are simply absent on Windows.
ENVIRONMENT_ALLOW_LIST = ["PATH", "SYSTEMROOT", "TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA", "PLAYWRIGHT_BROWSERS_PATH",
                          "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR"]
PROGRESS_PREFIX = "PROGRESS "
RESULT_PREFIX = "RESULT "
# Time allowed for the reader thread to finish after the process ends.
READER_GRACE_S = 5
# How long the run waits, after the worker ends, for the listener to store the last progress lines.
RELAY_GRACE_S = 60

ProgressCallback = Callable[[ProgressLine], None]


def now_iso() -> str:
    """The current UTC time in ISO 8601 with milliseconds, for example 2026-11-12T12:30:00.123Z."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def python_executable() -> str:
    """The app's own virtual environment Python (plain `python` on this machine is too old), else the
    Python running the app, as on a CI machine that installs into its own interpreter."""
    venv_python = APP_ROOT / ".venv" / ("Scripts/python.exe" if ON_WINDOWS else "bin/python")
    if venv_python.exists():
        return str(venv_python)
    return sys.executable


def worker_environment() -> dict[str, str]:
    """Pass only the allow-listed variables and fixed Python and Playwright settings."""
    environment = {name: os.environ[name] for name in ENVIRONMENT_ALLOW_LIST if name in os.environ}
    environment["PYTHONPATH"] = str(APP_ROOT)  # the worker runs in the artifacts folder, not in the app
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    # Playwright route.fetch runs in Node, so use the platform trust store as Chromium does.
    environment["NODE_USE_SYSTEM_CA"] = "1"
    if os.environ.get(SCREENSHOT_FORM_PRIVACY_ENV) == "off":
        environment[SCREENSHOT_FORM_PRIVACY_ENV] = "off"
    return environment


def tell(on_progress: Optional[ProgressCallback], line: ProgressLine) -> None:
    """Pass one progress line to the listener. A listener that fails must not stop the run."""
    if on_progress is None:
        return
    try:
        on_progress(line)
    except Exception:
        pass


def kill_tree(process: subprocess.Popen) -> None:
    """Kill the worker and every process it started (the Playwright driver and Chromium)."""
    if process.poll() is not None:
        return
    if ON_WINDOWS:
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(process.pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            shell=False,
            check=False,
        )
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()


@dataclass
class WorkerOutcome:
    """What one worker run produced."""

    result_path: Optional[Path] = None
    timed_out: bool = False
    exit_code: Optional[int] = None
    pid: Optional[int] = None
    progress: list[ProgressLine] = field(default_factory=list)


def _read_output(process: subprocess.Popen, outcome: WorkerOutcome, relayed: "queue.Queue[Optional[ProgressLine]]") -> None:
    """Read the worker's standard output line by line (runs in a background thread).

    Progress lines are handed to the relay thread instead of the listener, so a slow listener (a
    busy database) never holds up the RESULT line. The output pipe is closed when the worker's
    output ends, so no file handle is left open.
    """
    assert process.stdout is not None
    try:
        with process.stdout:
            for line in process.stdout:
                line = line.rstrip("\r\n")
                if line.startswith(PROGRESS_PREFIX):
                    try:
                        progress = ProgressLine.model_validate_json(line[len(PROGRESS_PREFIX):])
                    except ValueError:
                        continue  # a malformed line is ignored, never shown as page data
                    outcome.progress.append(progress)
                    relayed.put(progress)
                elif line.startswith(RESULT_PREFIX):
                    outcome.result_path = Path(line[len(RESULT_PREFIX):].strip())
    finally:
        relayed.put(None)


def _relay(relayed: "queue.Queue[Optional[ProgressLine]]", on_progress: Optional[ProgressCallback]) -> None:
    """Pass the progress lines to the listener in order, until the end mark (runs in a background thread)."""
    while True:
        line = relayed.get()
        if line is None:
            return
        tell(on_progress, line)


def send_job(stdin: IO[str], job_json: str) -> None:
    """Write the job to the worker's standard input and close it.

    A worker that ended before reading its job makes the write or the close fail; that is not an
    error here, because the worker's exit code and missing result tell the rest.
    """
    try:
        stdin.write(job_json)
        stdin.close()
    except OSError:
        try:
            stdin.close()
        except OSError:
            pass


def run_worker(
    module: str,
    job_json: str,
    working_dir: Path,
    timeout_s: float,
    on_progress: Optional[ProgressCallback] = None,
) -> WorkerOutcome:
    """Start `python -m <module>` in `working_dir`, send it the job and wait at most `timeout_s`."""
    working_dir.mkdir(parents=True, exist_ok=True)
    log_file = open(working_dir / "worker.log", "w", encoding="utf-8")
    creation_flags = subprocess.CREATE_NO_WINDOW if ON_WINDOWS else 0
    try:
        process = subprocess.Popen(
            [python_executable(), "-u", "-X", "utf8", "-m", module],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=log_file,
            cwd=str(working_dir),
            env=worker_environment(),
            encoding="utf-8",
            shell=False,
            creationflags=creation_flags,
            start_new_session=not ON_WINDOWS,
        )
        outcome = WorkerOutcome(pid=process.pid)
        tell(on_progress, ProgressLine(step="launching", message=f"Started the browser worker (pid {process.pid})", at=now_iso()))
        relayed: queue.Queue[Optional[ProgressLine]] = queue.Queue()
        reader = threading.Thread(target=_read_output, args=(process, outcome, relayed), daemon=True)
        relay = threading.Thread(target=_relay, args=(relayed, on_progress), daemon=True)
        reader.start()
        relay.start()
        assert process.stdin is not None
        send_job(process.stdin, job_json)
        try:
            process.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            outcome.timed_out = True
            kill_tree(process)
        reader.join(timeout=READER_GRACE_S)
        if reader.is_alive():
            relayed.put(None)  # a leftover child holds the output open: relay what was read, then stop
        relay.join(timeout=RELAY_GRACE_S)
        outcome.exit_code = process.returncode
        return outcome
    finally:
        log_file.close()


def _failed(job: InspectionJob, started_at: str, error: str) -> Inspection:
    return Inspection(
        inspection_id=job.inspection_id,
        url=job.url,
        started_at=started_at,
        finished_at=now_iso(),
        scope=job.scope,
        status="failed",
        error=error,
        inspection_pass=job.inspection_pass,
        parent_inspection_id=job.parent_inspection_id,
        approved_origin=job.approved_origin,
    )


def _inside(path: Path, folder: Path) -> bool:
    try:
        path.resolve().relative_to(folder.resolve())
    except ValueError:
        return False
    return True


def _write(inspection: Inspection, artifacts: Path) -> None:
    """Write the runner's own failed result where the worker would have written it."""
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / "inspection.json").write_text(inspection.model_dump_json(indent=2), encoding="utf-8")


def _inspection_from(job: InspectionJob, started_at: str, artifacts: Path, outcome: WorkerOutcome) -> Inspection:
    """The Inspection the worker wrote, or a failed one that says why there is none."""
    if outcome.timed_out:
        inspection = _failed(
            job, started_at, f"timed out after {job.timeout_s} s; the worker and its browser were stopped"
        )
        _write(inspection, artifacts)
        return inspection
    path = outcome.result_path
    if path is None or not path.is_file() or not _inside(path, artifacts):
        inspection = _failed(
            job,
            started_at,
            f"the browser worker stopped without a result (exit code {outcome.exit_code}); see worker.log",
        )
        _write(inspection, artifacts)
        return inspection
    try:
        return Inspection.model_validate_json(path.read_text(encoding="utf-8"))
    except ValueError as error:
        inspection = _failed(job, started_at, f"the browser worker wrote a result that cannot be read: {error}")
        _write(inspection, artifacts)
        return inspection


def run_inspection(job: InspectionJob, on_progress: Optional[ProgressCallback] = None) -> Inspection:
    """Run one inspection in the isolated worker. Blocking; returns a done or failed Inspection.

    `on_progress` is called from a background thread for every progress line.
    """
    started_at = now_iso()
    artifacts = Path(job.artifacts_dir).resolve()
    try:
        outcome = run_worker(WORKER_MODULE, job.model_dump_json(), artifacts, job.timeout_s, on_progress)
    except OSError as error:
        outcome = WorkerOutcome()
        inspection = _failed(job, started_at, f"could not start the browser worker: {error}")
        _write(inspection, artifacts)
    else:
        inspection = _inspection_from(job, started_at, artifacts, outcome)

    worker_said_failed = any(line.step == "failed" for line in outcome.progress)
    if inspection.status == "failed" and not worker_said_failed:
        tell(on_progress, ProgressLine(step="failed", message=inspection.error or "the inspection failed", at=now_iso()))
    return inspection
