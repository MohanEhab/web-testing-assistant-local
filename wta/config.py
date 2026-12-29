"""Where the app keeps its files, and where its web server listens.

The data folder holds the SQLite database and one artifacts folder per inspection. It is
`app/data/` by default; the environment variable WTA_DATA_DIR moves it (the tests point it at a
temporary folder). The data paths are functions, not constants, so a change to WTA_DATA_DIR takes
effect at once.
"""

from __future__ import annotations

import os
import re
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Optional

# The app folder: the folder that holds the `wta` package, `web/` and `data/`.
APP_DIR = Path(__file__).resolve().parent.parent

# The server-rendered web interface: Jinja2 templates and static files.
WEB_DIR = APP_DIR / "web"
TEMPLATES_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"

# The web server listens on the local machine only, never on 0.0.0.0.
HOST = "127.0.0.1"
PORT = 8000

DATA_DIR_ENV = "WTA_DATA_DIR"
SCREENSHOT_FORM_PRIVACY_ENV = "WTA_SCREENSHOT_FORM_PRIVACY"
DATABASE_FILE_NAME = "wta.sqlite3"

# A test run's id: "run_" + UTC timestamp + "_" + 4 random lower-case hex characters, the same shape as an
# inspection id (see services._new_inspection_id), for example "run_20261207T101500Z_a1f0". ASCII digits only.
_RUN_ID = re.compile(r"run_[0-9]{8}T[0-9]{6}Z_[0-9a-f]{4}")


def screenshot_form_privacy() -> bool:
    """The inspection worker honors only an explicit 'off' override."""
    return os.environ.get(SCREENSHOT_FORM_PRIVACY_ENV) != "off"


def data_dir() -> Path:
    """The data folder: WTA_DATA_DIR when it is set, else `app/data/`."""
    override = os.environ.get(DATA_DIR_ENV, "").strip()
    if override:
        return Path(override).resolve()
    return APP_DIR / "data"


def db_path() -> Path:
    """The SQLite database file."""
    return data_dir() / DATABASE_FILE_NAME


def artifacts_dir() -> Path:
    """The folder that holds one sub-folder per inspection."""
    return data_dir() / "artifacts"


def inspection_artifacts_dir(inspection_id: str) -> Path:
    """The folder for one inspection's inspection.json, screenshot.png and page.html."""
    return artifacts_dir() / inspection_id


def runs_dir() -> Path:
    """The folder that holds one sub-folder per test run."""
    return data_dir() / "runs"


def run_dir(run_id: str) -> Path:
    """The folder for one test run: its generated code, the fixed base page, logs, screenshots and traces.

    Raises ValueError for anything that is not exactly a run id, so a run id can never lead outside the runs
    folder (for example "../wta.sqlite3" or an absolute path).
    """
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        raise ValueError(f"not a run id: {run_id!r}")
    return runs_dir() / run_id


def resolve_data_path(relative_path: str) -> Optional[Path]:
    """Turn a path stored in an Inspection (relative to the data folder) into an absolute path.

    Returns None for an empty path or for a path that would lead outside the data folder (for
    example "../secret.txt" or an absolute path elsewhere), so a stored path can never be used to
    read an arbitrary file.
    """
    if not relative_path:
        return None
    # A drive letter or a leading slash is refused on every system: on Linux "C:/Windows/win.ini" would
    # otherwise count as a relative name, and a stored path is always written relative by the app.
    if PureWindowsPath(relative_path).anchor or PurePosixPath(relative_path).is_absolute():
        return None
    base = data_dir().resolve()
    candidate = (base / relative_path).resolve()
    if not candidate.is_relative_to(base):
        return None
    return candidate
