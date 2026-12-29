"""The conftest of a test run folder.

`prepare_run_folder` copies this file into each run folder as `conftest.py`; it runs inside the test worker, never
in the app. It does three things around every generated test:

- it guards the browser context: a route on every request lets through only the approved origin (and the
  browser's own `data:`, `blob:` and `about:` addresses); every other request is aborted and recorded as
  "blocked navigation: <url>" or "blocked request: <url>". Downloads are refused and service workers blocked,
  so no request can bypass the route;
- it records a Playwright trace and an end screenshot for each test, and a failure screenshot when the test
  body fails, under names the results plugin can find (`traces/<slug>.zip`, `screenshots/<slug>-end.png`,
  `screenshots/<slug>-failure.png`);
- it hands its notes (blocked requests, a screenshot or trace that could not be saved) to the results plugin
  through the test's user properties, so they reach the tester in the result's message.

It also refuses, at collection, a test whose spec would switch the guard off: a test whose guard fixture,
`context`, `page`, `base_url` or `browser_context_args` is not the one this conftest or pytest-playwright defines
(a spec can override a fixture just by defining one of the same name), and every test of a spec module that defines
`pytest_plugins`. A refused test fails at setup, before any fixture runs, with the reasons in its message. It
defines its own session-scoped `base_url`, read from `--base-url`, so pytest-playwright's deprecated fallback
fixture is never used.

Only the two browser fixtures need a browser; everything they call is plain code tested without one.
"""

from __future__ import annotations

import os
import secrets
from pathlib import Path
from typing import Any, Generator

import pytest

from wta.inspector.findings import origin_of
from wta.runner.results_plugin import EVENTS_PROPERTY, NOTES_PROPERTY, slug
from wta.runner.test_runner import APPROVED_ORIGIN_ENV

URL_LIMIT = 300
SCREENSHOT_TIMEOUT_MS = 10_000
# Chromium paints a native constraint warning over several frames after a submit click.
VALIDATION_PAINT_MS = 400
# Addresses the browser makes up itself; they never leave the machine.
LOCAL_SCHEMES = frozenset({"data", "blob", "about"})
# The fixtures that guard the browser and give it its base address. Each must come from this conftest or from
# pytest-playwright; a spec that defines one of the same name would replace it.
GUARDED_FIXTURES = ("_wta_guard_and_record", "context", "page", "base_url", "browser_context_args")
PLAYWRIGHT_PLUGIN = "pytest_playwright.pytest_playwright"
REFUSAL = pytest.StashKey[str]()

__all__ = ["APPROVED_ORIGIN_ENV", "GUARDED_FIXTURES", "RefusedTest", "RequestGate", "RunRecorder", "approved_origin",
           "context_arguments", "defined_by_the_run", "refusal_problems", "take_failure_screenshot"]


def approved_origin() -> str:
    """The approved origin the worker put in its environment; "" when it is not set (then nothing is allowed)."""
    return os.environ.get(APPROVED_ORIGIN_ENV, "")


def _describe(error: BaseException) -> str:
    lines = str(error).strip().splitlines()
    return f"{type(error).__name__}: {lines[0] if lines else ''}"[:URL_LIMIT]


class RequestGate:
    """The route handler on the whole browser context."""

    def __init__(self, approved_origin: str) -> None:
        self.approved_origin = approved_origin
        self.notes: list[str] = []

    def allows(self, url: str) -> bool:
        if url.split(":", 1)[0].lower() in LOCAL_SCHEMES:
            return True
        try:
            return bool(self.approved_origin) and origin_of(url) == self.approved_origin
        except ValueError:  # for example a port number out of range
            return False

    def handle(self, route: Any, request: Any) -> None:
        url = request.url
        if self.allows(url):
            try:
                route.continue_()
            except Exception:  # the page or context closed while the request was waiting
                pass
            return
        try:
            kind = "navigation" if request.is_navigation_request() else "request"
        except Exception:
            kind = "request"
        note = f"blocked {kind}: {url[:URL_LIMIT]}"
        if note not in self.notes:
            self.notes.append(note)
        try:
            route.abort("blockedbyclient")
        except Exception:
            pass


def context_arguments(base: dict[str, Any]) -> dict[str, Any]:
    """The browser context arguments: pytest-playwright's own, with downloads refused and service workers blocked."""
    return {**base, "accept_downloads": False, "service_workers": "block"}


def observe_events(page: Any, events: list[str]) -> None:
    """Collect positive hints across navigations. Never use these to decide pass or fail."""
    prefix = "wta-" + secrets.token_hex(16) + ":"
    allowed = {prefix + kind: kind for kind in ("click", "invalid", "submit")}

    def record(message: Any) -> None:
        if message.type == "debug" and (kind := allowed.get(message.text)) and kind not in events:
            events.append(kind)

    # Bind the browser implementation before page scripts run. Never copy page text,
    # identifiers, input values or URLs into the result. Watch only the main frame.
    page.add_init_script("""(() => {
        if (window !== window.top) return;
        const send = console.debug.bind(console);
        for (const kind of ["click", "invalid", "submit"]) {
            window.addEventListener(kind, event => {
                if (event.isTrusted) send("PREFIX" + kind);
            }, true);
        }
    })()""".replace("PREFIX", prefix))
    page.on("console", record)


class RunRecorder:
    """Guards one test's browser context, and saves its trace and end screenshot."""

    def __init__(self, run_dir: Path, nodeid: str, approved_origin: str) -> None:
        self.run_dir = Path(run_dir)
        self.name = slug(nodeid)
        self.gate = RequestGate(approved_origin)

    def start(self, context: Any) -> None:
        context.route("**/*", self.gate.handle)
        context.tracing.start(title=self.name, screenshots=True, snapshots=True, sources=True)

    def finish(self, context: Any, page: Any, user_properties: list[tuple[str, object]]) -> None:
        notes = list(self.gate.notes)
        # This is only for the final image. Never trigger validation, change focus, or retry
        # an action. Keep the immediate failure image and the test outcome independent.
        try:
            if page.locator("input:focus:user-invalid, textarea:focus:user-invalid, select:focus:user-invalid").count():
                page.wait_for_timeout(VALIDATION_PAINT_MS)
        except Exception:
            # A page may navigate or close during teardown. Still try both evidence captures.
            pass
        try:
            page.screenshot(path=str(self.run_dir / "screenshots" / f"{self.name}-end.png"),
                            timeout=SCREENSHOT_TIMEOUT_MS)
        except Exception as error:
            notes.append(f"no end screenshot: {_describe(error)}")
        try:
            context.tracing.stop(path=str(self.run_dir / "traces" / f"{self.name}.zip"))
        except Exception as error:
            notes.append(f"no trace: {_describe(error)}")
        user_properties.append((NOTES_PROPERTY, notes))


def take_failure_screenshot(item: Any) -> None:
    """Save a screenshot of the page as it was when the test body failed."""
    page = getattr(item, "funcargs", {}).get("page")
    if page is None:
        return
    path = Path(item.config.rootpath) / "screenshots" / f"{slug(item.nodeid)}-failure.png"
    try:
        page.screenshot(path=str(path), timeout=SCREENSHOT_TIMEOUT_MS)
    except Exception as error:
        item.user_properties.append((NOTES_PROPERTY, [f"no failure screenshot: {_describe(error)}"]))


class RefusedTest(Exception):
    """A test the run does not set up, because its spec replaces a fixture that guards the browser."""


def defined_by_the_run(fixturedef: Any) -> bool:
    """True when a fixture definition comes from this conftest or from pytest-playwright.

    Both are attached to the session (an empty `baseid`); a fixture defined in a spec module has the spec's node id
    as its `baseid`. The module of the fixture's function tells this conftest and pytest-playwright apart from the
    fixtures pytest makes itself, for example for a directly parametrized argument.
    """
    return fixturedef.baseid == "" and getattr(fixturedef.func, "__module__", None) in (__name__, PLAYWRIGHT_PLUGIN)


def refusal_problems(item: Any) -> list[str]:
    """Why the run refuses a collected test; empty when it may run."""
    problems = []
    module = getattr(item, "module", None)
    if module is not None and hasattr(module, "pytest_plugins"):  # pytest reads it with getattr too
        problems.append("its spec module defines pytest_plugins")
    definitions = getattr(getattr(item, "_fixtureinfo", None), "name2fixturedefs", {})
    for name in GUARDED_FIXTURES:
        chain = definitions.get(name)
        if not chain:
            problems.append(f"the {name} fixture is missing")
        elif not defined_by_the_run(chain[-1]):
            # The last definition is the one pytest uses for the test.
            where = chain[-1].baseid or getattr(chain[-1].func, "__module__", None) or "an unknown place"
            problems.append(f"the {name} fixture comes from {where}, not from the run's conftest or pytest-playwright")
    return problems


def pytest_collection_modifyitems(items: list[Any]) -> None:
    for item in items:
        problems = refusal_problems(item)
        if problems:
            item.stash[REFUSAL] = "; ".join(problems)


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: Any) -> None:
    # tryfirst: this runs before pytest sets up the test's fixtures, so a spec's own fixture never runs.
    refusal = item.stash.get(REFUSAL, None)
    if refusal is not None:
        raise RefusedTest(f"the run refused this test: {refusal}")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: Any, call: Any) -> Generator[None, Any, None]:
    outcome = yield
    report = outcome.get_result()
    if report.when == "call" and report.failed:
        take_failure_screenshot(item)


@pytest.fixture(scope="session")
def base_url(pytestconfig: Any) -> str:
    """The run's base address, from the worker's --base-url option ("" when it is missing)."""
    return pytestconfig.getoption("--base-url") or ""


@pytest.fixture(scope="session")
def browser_context_args(browser_context_args: dict[str, Any]) -> dict[str, Any]:  # pragma: no cover (needs a browser)
    return context_arguments(browser_context_args)


@pytest.fixture(autouse=True)
def _wta_guard_and_record(request: Any, context: Any, page: Any) -> Generator[None, None, None]:  # pragma: no cover (needs a browser)
    recorder = RunRecorder(request.config.rootpath, request.node.nodeid, approved_origin())
    recorder.start(context)
    events: list[str] = []
    try:
        observe_events(page, events)
    except Exception:
        pass  # Optional observation must never prevent the approved test from running.
    yield
    if events:
        request.node.user_properties.append((EVENTS_PROPERTY, list(events)))
    recorder.finish(context, page, request.node.user_properties)
