"""Check that this machine is ready to run the Human-in-the-Loop Web Testing Assistant.

Usage (from the app folder):
    .venv\\Scripts\\python.exe scripts\\check_setup.py [--offline] [--no-browser]

--offline checks the local runtime and bundled shop before launch. The default checks
are for a separate Gemini setup with both local servers already running.

It prints one line per check, each OK or a fix to apply:

- the Python version and whether it runs inside the project's virtual environment (app/.venv);
- each package in requirements.txt and its installed version;
- whether Chromium can be launched headless (it is closed again at once);
- whether GEMINI_API_KEY is SET or UNSET (the value is never printed);
- whether the free-tier limits have been copied into config/model-client.json, with their date;
- whether the demo site answers on http://127.0.0.1:8765/ and the app on http://127.0.0.1:8000/.

It changes nothing on the machine. The exit code is 0 when every check is OK and 1 otherwise.

The file runs on old Python versions too (it uses no syntax newer than 3.8), so that running it with
the wrong interpreter still prints a useful fix instead of crashing.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence, Tuple

APP_ROOT = Path(__file__).resolve().parent.parent
VENV_DIR = APP_ROOT / ".venv"
VENV_PYTHON = ".venv\\Scripts\\python.exe"
REQUIREMENTS = APP_ROOT / "requirements.txt"
ENV_FILE = APP_ROOT / ".env"
MODEL_CONFIG = APP_ROOT / "config" / "model-client.json"
EXPECTED_PYTHON = (3, 13)
DEMO_URL = "http://127.0.0.1:8765/"
APP_HEALTH_URL = "http://127.0.0.1:8000/api/health"
HTTP_TIMEOUT_S = 3.0
KEY_NAME = "GEMINI_API_KEY"
LIMIT_FIELDS = (
    ("requests_per_minute", "requests per minute"),
    ("tokens_per_minute", "tokens per minute"),
    ("requests_per_day", "requests per day"),
    ("tokens_per_day", "tokens per day"),
)

# A fetch function takes a URL and returns (HTTP status, body text). It raises OSError when the
# server cannot be reached. The real one is http_get below; tests pass small fakes.
Fetch = Callable[[str], Tuple[int, str]]


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str
    fix: str = ""


# --- pure checks (unit-tested) ------------------------------------------------------------------


def parse_requirements(text: str) -> dict[str, str]:
    """Return {package: pinned version} for every 'name==version' line; comments are skipped."""
    pins: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if "==" not in line:
            continue
        name, version = line.split("==", 1)
        pins[name.strip()] = version.strip()
    return pins


def check_python(
    version_info: Sequence[int], *, prefix: str, base_prefix: str, expected_venv: Path
) -> Check:
    version = ".".join(str(part) for part in version_info[:3])
    in_venv = prefix != base_prefix
    in_project_venv = in_venv and _same_path(prefix, expected_venv)
    right_version = tuple(version_info[:2]) == EXPECTED_PYTHON
    fix = (
        f"run every command with {VENV_PYTHON} from the app folder (the plain 'python' command on "
        "this machine may be an older Python). If .venv is missing, create it with: py -3.13 -m venv .venv"
    )
    if not right_version:
        return Check("Python", False, f"Python {version}; this project needs Python 3.13", fix)
    if not in_project_venv:
        where = "another virtual environment" if in_venv else "no virtual environment"
        return Check("Python", False, f"Python {version} in {where}, not app/.venv", fix)
    return Check("Python", True, f"Python {version} in app/.venv")


def check_package(name: str, *, expected: str, installed: Optional[str]) -> Check:
    fix = f"run: {VENV_PYTHON} -m pip install -r requirements.txt"
    if installed is None:
        return Check(name, False, f"not installed (needs {expected})", fix)
    if installed != expected:
        return Check(name, False, f"version {installed} installed, requirements.txt pins {expected}", fix)
    return Check(name, True, installed)


def check_key(*, env_value: Optional[str], dotenv_value: Optional[str]) -> Check:
    """Report only SET or UNSET and where it was found. The value never enters the result."""
    if env_value and env_value.strip():
        return Check(KEY_NAME, True, "SET (environment variable)")
    if dotenv_value and dotenv_value.strip():
        return Check(KEY_NAME, True, "SET (in .env)")
    return Check(
        KEY_NAME,
        False,
        "UNSET",
        "for Gemini, review prices and access in Google AI Studio. Set GEMINI_API_KEY privately or in "
        "a private .env. Never share that file. Use --offline to check keyless practice instead.",
    )


def check_limits(config: Optional[dict]) -> Check:
    """config is the parsed config/model-client.json, or None when the file does not exist."""
    name = "Gemini project limits"
    if config is None:
        return Check(
            name,
            False,
            "config/model-client.json not found",
            "the model layer (wta/llm) creates this file; get the latest code first",
        )
    limits = config.get("limits") or {}
    copied = [(label, limits.get(key)) for key, label in LIMIT_FIELDS if limits.get(key) is not None]
    copy_fix = (
        "open Google AI Studio, find your project rate limits for the model in "
        "config/model-client.json, and copy them into its 'limits' block (requests_per_minute, "
        "tokens_per_minute, requests_per_day, tokens_per_day), with 'source' and 'checked_on' "
        "(the date, YYYY-MM-DD)"
    )
    if not copied:
        return Check(name, False, "not copied yet (every limit is null)", copy_fix)
    numbers = ", ".join(f"{value} {label}" for label, value in copied)
    checked_on = limits.get("checked_on")
    if not checked_on:
        return Check(
            name, False, f"{numbers}, but no date", "add the date you copied them as 'checked_on'"
        )
    source = limits.get("source") or "source not stated"
    return Check(name, True, f"{numbers}; copied on {checked_on} from {source}")


def check_demo_site(fetch: Fetch) -> Check:
    name = "Demo site on port 8765"
    fix = (
        f"start it in its own terminal: {VENV_PYTHON} scripts\\serve_demo.py --version v1 --port 8765"
    )
    try:
        status, body = fetch(DEMO_URL)
    except OSError as error:
        return Check(name, False, f"not reachable at {DEMO_URL} ({_short(error)})", fix)
    if status != 200 or "Paper Lantern Books" not in body:
        return Check(
            name, False, f"{DEMO_URL} answered HTTP {status}, but not with the demo site", fix
        )
    return Check(name, True, f"{DEMO_URL} answers")


def check_app(fetch: Fetch) -> Check:
    name = "App on port 8000"
    fix = f"start it in its own terminal: {VENV_PYTHON} -m wta, then open http://127.0.0.1:8000"
    try:
        status, body = fetch(APP_HEALTH_URL)
    except OSError as error:
        return Check(name, False, f"not reachable at {APP_HEALTH_URL} ({_short(error)})", fix)
    try:
        health = json.loads(body)
    except ValueError:
        health = None
    if status != 200 or not isinstance(health, dict) or health.get("ok") is not True:
        return Check(name, False, f"{APP_HEALTH_URL} answered HTTP {status} without ok: true", fix)
    return Check(name, True, f"{APP_HEALTH_URL} says ok (version {health.get('version', '?')})")


def check_chromium(launch: Callable[[], str]) -> Check:
    """launch starts headless Chromium, closes it and returns its version, or raises."""
    name = "Chromium (headless launch)"
    try:
        version = launch()
    except Exception as error:  # noqa: BLE001 - any launch failure becomes a fix line
        return Check(
            name,
            False,
            f"could not launch ({_short(error)})",
            f"run: {VENV_PYTHON} -m playwright install chromium",
        )
    return Check(name, True, f"version {version}, launched and closed")


def format_line(check: Check) -> str:
    if check.ok:
        return f"[OK]  {check.name}: {check.detail}"
    return f"[FIX] {check.name}: {check.detail}\n      Fix: {check.fix}"


def summary_line(checks: Sequence[Check]) -> str:
    ok_count = sum(1 for check in checks if check.ok)
    to_fix = len(checks) - ok_count
    line = f"{ok_count} of {len(checks)} checks OK"
    return f"{line}; {to_fix} to fix." if to_fix else f"{line}."


def exit_code(checks: Sequence[Check]) -> int:
    return 0 if all(check.ok for check in checks) else 1


def _same_path(a: str, b: Path) -> bool:
    try:
        return Path(a).resolve() == b.resolve()
    except OSError:
        return False


def _short(error: BaseException) -> str:
    text = str(error).strip().splitlines()[0] if str(error).strip() else type(error).__name__
    return text[:160]


# --- machine access (the unit tests replace the machine with fakes) -------------------------------


def http_get(url: str) -> Tuple[int, str]:
    request = urllib.request.Request(url, headers={"User-Agent": "wta-check-setup"})
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_S) as response:  # noqa: S310
            return response.status, response.read(200_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        return error.code, error.read(2_000).decode("utf-8", "replace")
    except urllib.error.URLError as error:
        reason = error.reason
        raise OSError(str(reason)) from error


def launch_chromium_headless() -> str:
    from playwright.sync_api import sync_playwright  # imported here: the package may be missing

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, timeout=30_000)
        try:
            return browser.version
        finally:
            browser.close()


def installed_version(package: str) -> Optional[str]:
    try:
        from importlib.metadata import PackageNotFoundError, version
    except ImportError:  # Python older than 3.8
        return None
    try:
        return version(package)
    except PackageNotFoundError:
        return None


def read_dotenv_key() -> Optional[str]:
    """Return the key's value from app/.env without printing it, or None. Only its presence is used."""
    if not ENV_FILE.is_file():
        return None
    try:
        from dotenv import dotenv_values
    except ImportError:
        return None
    return dotenv_values(ENV_FILE).get(KEY_NAME)


def read_model_config() -> Optional[dict]:
    if not MODEL_CONFIG.is_file():
        return None
    try:
        data = json.loads(MODEL_CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def run_checks(include_browser: bool, *, offline: bool = False) -> list[Check]:
    checks = [
        check_python(
            sys.version_info,
            prefix=sys.prefix,
            base_prefix=getattr(sys, "base_prefix", sys.prefix),
            expected_venv=VENV_DIR,
        )
    ]
    pins = parse_requirements(REQUIREMENTS.read_text(encoding="utf-8")) if REQUIREMENTS.is_file() else {}
    for package, expected in pins.items():
        checks.append(check_package(package, expected=expected, installed=installed_version(package)))
    if include_browser:
        checks.append(check_chromium(launch_chromium_headless))
    if offline:
        for name in ("config/model-client.json", "demo_site/v1/login.html", "demo_site/practice/confirmation.html"):
            present = (APP_ROOT / name).is_file()
            checks.append(Check(name, present, "present" if present else "missing", "Extract the entire project."))
        return checks
    checks.append(check_key(env_value=os.environ.get(KEY_NAME), dotenv_value=read_dotenv_key()))
    checks.append(check_limits(read_model_config()))
    checks.append(check_demo_site(http_get))
    checks.append(check_app(http_get))
    return checks


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Check that this machine is ready to run the assistant.")
    parser.add_argument("--offline", action="store_true",
                        help="check local practice prerequisites without reading keys or contacting servers")
    parser.add_argument(
        "--no-browser", action="store_true", help="skip the Chromium launch check (it takes a few seconds)"
    )
    args = parser.parse_args(argv)
    print("Setup check: Human-in-the-Loop Web Testing Assistant")
    print(f"App folder: {APP_ROOT}")
    print()
    checks = run_checks(include_browser=not args.no_browser, offline=args.offline)
    for check in checks:
        print(format_line(check))
    print()
    print(summary_line(checks))
    return exit_code(checks)


if __name__ == "__main__":
    sys.exit(main())
