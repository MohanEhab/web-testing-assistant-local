"""The inspection worker: opens one page in Chromium, reads it and writes inspection.json.

It runs in its own process, started by `wta/runner/runner.py` as

    .venv/Scripts/python.exe -u -X utf8 -m wta.inspector.worker

The runner sends one `InspectionJob` as JSON on standard input. While it works, the worker prints
`PROGRESS <ProgressLine JSON>` lines; at the end it prints one `RESULT <absolute path of inspection.json>`
line. It writes only into the job's artifacts folder: inspection.json, screenshot.png and page.html.

Safety rules kept here:
- only an address on the approved origin is opened, an address that redirects to another origin
  is not opened at all, and every top-level navigation to another origin is stopped by a route
  handler (sub-resources from other origins may load and are listed);
- service workers are blocked and downloads are refused;
- page text is data: nothing taken from the page is ever run as code, and no shell command is run;
- the injection guard's classifier (`classifier.py`) runs only when its mode (the job's, or else the one
  in config/injection-classifier.json) is advisory or quarantine. Then it is loaded once per worker
  process from files already on disk, in a background thread while the browser opens the page; nothing
  is downloaded here. In the shipped mode, off, the model folder is never read. A mode that cannot be
  read or is unknown fails the inspection.
"""

from __future__ import annotations

import os
import re
import sys
import time
import traceback
from datetime import datetime, timezone
from http import HTTPStatus
from pathlib import Path, PurePosixPath
from typing import Callable, Optional
from urllib.parse import urljoin

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import JSHandle, Page, Request, Route, sync_playwright
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from wta.config import SCREENSHOT_FORM_PRIVACY_ENV
from wta.inspector.passive_assets import PassiveCache, PassiveCollector, allow_preparation_request, guard_preparation_responses
from wta.inspector import a11y, classifier, findings, injection, locators
from wta.models import (
    LIVE_MAP_SECONDS,
    BrowserInfo,
    ElementFinding,
    InjectionGuardReport,
    Inspection,
    InspectionJob,
    Locator,
    ProgressLine,
    Scope,
)

CAPTURE_SCRIPT = Path(__file__).with_name("capture.js")
LIVE_MAP_SCRIPT = Path(__file__).with_name("live_map.js")
VIEWPORT = {"width": 1280, "height": 800}
MAX_ELEMENTS = 500
# After the load event, wait this long at most for the network to go quiet (it may never).
NETWORK_IDLE_WAIT_MS = 1500
# Every other single browser step (a click is never made, but evaluate and screenshot are) has this limit.
STEP_TIMEOUT_MS = 10_000
# The page itself gets the job's time limit minus a margin for launching and capturing.
CAPTURE_MARGIN_S = 15
# The most HTTP redirects of the job address the worker follows when it checks where they lead.
MAX_REDIRECTS = 10
# In a visible (headed) browser, how long the found elements stay outlined before the window closes,
# so the tester can see what was read. The outlines are drawn after the screenshot and the page copy
# are saved, and this time is not part of the inspection's browser time.
HEADED_SHOW_MS = 4000

# Outline each found element with its element id, on a layer that ignores the pointer. It only draws and
# the page is never clicked. The positions are read again when drawing rather than taken from the saved
# boxes: in a visible window the full-page screenshot can take away the scroll bar, which moves centred
# content sideways (by 7.5 px on the demo site), so the saved boxes no longer sit on the live elements.
# The saved boxes still match the saved screenshot, which was taken at the width they were measured at.
SHOW_SCRIPT = """(arg) => {
  const layer = document.createElement("div");
  layer.setAttribute("data-wta-overlay", "");
  layer.style.cssText = "position:absolute;left:0;top:0;width:0;height:0;z-index:2147483647;pointer-events:none;";
  let drawn = 0;
  for (const mark of arg.marks) {
    const element = arg.targets[mark.index];
    if (!element || !element.isConnected) continue;
    const rect = element.getBoundingClientRect();
    if (rect.width === 0 && rect.height === 0) continue;
    const box = {id: mark.id, x: rect.left + window.scrollX, y: rect.top + window.scrollY,
                 width: rect.width, height: rect.height};
    const frame = document.createElement("div");
    frame.style.cssText = `position:absolute;left:${box.x - 2}px;top:${box.y - 2}px;` +
      `width:${box.width + 4}px;height:${box.height + 4}px;` +
      "border:2px solid #C01673;border-radius:3px;box-sizing:border-box;background:rgba(192,22,115,0.06);";
    const tag = document.createElement("span");
    tag.textContent = box.id;
    // Above the frame, or below it when the element sits too close to the top of the page.
    const above = box.y >= 20;
    tag.style.cssText = `position:absolute;left:-2px;${above ? "top:-18px" : "bottom:-18px"};` +
      "padding:1px 5px;border-radius:3px;" +
      "font:600 11px/14px ui-monospace,Consolas,monospace;color:#fff;background:#C01673;";
    frame.appendChild(tag);
    layer.appendChild(frame);
    drawn += 1;
  }
  document.documentElement.appendChild(layer);
  return drawn;
}"""

# Given each locator's matches and the captured elements, return [how many, is the target among them].
MATCH_SCRIPT = "(found, arg) => [found.length, found.includes(arg.targets[arg.index])]"

# What capture.js does not record, read in one call for every kept element:
# - checked: the live checked state of a native checkbox or radio button ("true", "false", or "mixed" for
#   a checkbox in the indeterminate state; the checked attribute holds only the starting state), or else
#   the aria-checked value;
# - required: the required property or aria-required="true";
# - cards: the repeated cards around the element (an article or a list item), nearest first and at most
#   two, each with the first line of its heading or text that is not the element's own text. When the
#   element's name repeats on the page, the worker tries a locator scoped by that card. Each card's
#   lines are read once, so a page wrapped in one large article is not read again for every element.
DETAILS_SCRIPT = r"""(arg) => {
  const linesOf = new Map();
  const cardLines = (card) => {
    if (!linesOf.has(card)) {
      const heading = card.querySelector("h1, h2, h3, h4, h5, h6, [role=heading]");
      const text = (heading ? (heading.innerText || "") + "\n" : "") + (card.innerText || "");
      linesOf.set(card, text.split("\n").map((line) => line.replace(/\s+/g, " ").trim()));
    }
    return linesOf.get(card);
  };
  return arg.indices.map((index) => {
    const element = arg.targets[index];
    const read = (name) => (element.getAttribute(name) || "").trim().toLowerCase();
    const own = (element.innerText || "").replace(/\s+/g, " ").trim();
    const cards = [];
    for (let node = element.parentElement; node && cards.length < 2; node = node.parentElement) {
      const tag = node.tagName.toLowerCase();
      if (tag !== "article" && tag !== "li") continue;
      const text = cardLines(node).find((line) => line !== own && line.length <= 80 && /[\p{L}\p{N}]/u.test(line));
      if (text) cards.push({tag, text});
    }
    const box = element.tagName === "INPUT" && (element.type === "checkbox" || element.type === "radio");
    return {
      checked: box ? (element.type === "checkbox" && element.indeterminate ? "mixed" : String(element.checked))
                   : read("aria-checked"),
      required: element.required === true || read("aria-required") === "true",
      cards,
    };
  });
}"""
# Roles whose element is checked or not checked (a native checkbox or radio button has one of the first two).
CHECKABLE_ROLES = {"checkbox", "radio", "switch", "menuitemcheckbox", "menuitemradio"}

# Plain sentences for the navigation errors a tester is most likely to meet, each with an optional
# hint. The browser's own code is kept in brackets after the sentence, so it can still be looked up.
NAVIGATION_ERRORS: dict[str, tuple[str, str]] = {
    "net::ERR_CONNECTION_REFUSED": ("The address could not be reached", "Check that the site is running."),
    "net::ERR_ADDRESS_UNREACHABLE": ("The address could not be reached", "Check that the site is running."),
    "net::ERR_UNSAFE_PORT": ("Chromium refuses to open this port", "Serve the site on another port, for example 8000."),
    "net::ERR_NAME_NOT_RESOLVED": ("The server name could not be found", "Check the address."),
    "net::ERR_INVALID_URL": ("The address is not a valid web address", "Check the address."),
    "net::ERR_CONNECTION_TIMED_OUT": ("The server did not answer in time", "Check that the site is running."),
    "net::ERR_TIMED_OUT": ("The server did not answer in time", "Check that the site is running."),
    "net::ERR_CONNECTION_RESET": ("The server closed the connection", ""),
    "net::ERR_CONNECTION_CLOSED": ("The server closed the connection", ""),
    "net::ERR_EMPTY_RESPONSE": ("The server sent an empty answer", ""),
    "net::ERR_TOO_MANY_REDIRECTS": ("The address redirects too many times", ""),
    "net::ERR_ABORTED": ("The browser stopped loading the page", ""),
}
NET_ERROR_CODE = re.compile(r"net::ERR_[A-Z0-9_]+")

Emit = Callable[[str, str], None]


def now_iso() -> str:
    """The current UTC time in ISO 8601 with milliseconds, for example 2026-11-12T12:30:00.123Z."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def print_progress(step: str, message: str) -> None:
    """One progress line for the runner, flushed at once so the tester sees it live."""
    line = ProgressLine(step=step, message=message, at=now_iso())
    print("PROGRESS " + line.model_dump_json(), flush=True)


def first_line(error: Exception) -> str:
    """The first line of a Playwright error, without the "Page.goto: " style prefix."""
    text = str(error).strip().splitlines()[0] if str(error).strip() else type(error).__name__
    if ": " in text and text.split(": ", 1)[0].replace(".", "").isalpha():
        text = text.split(": ", 1)[1]
    return text


def navigation_error(reason: str) -> str:
    """A plain sentence for a page the browser could not open, with the browser's code in brackets.

    `reason` is the first line of Playwright's error, for example
    "net::ERR_CONNECTION_REFUSED at http://127.0.0.1:9/".
    """
    match = NET_ERROR_CODE.search(reason)
    if match:
        code = match.group(0)
        if code in NAVIGATION_ERRORS:
            sentence, hint = NAVIGATION_ERRORS[code]
        elif code.startswith("net::ERR_CERT_"):
            sentence, hint = "The site's security certificate was not accepted", ""
        else:
            return f"The browser could not open the page ({code})."
        message = f"{sentence} ({code}), so the browser could not open the page."
        return f"{message} {hint}" if hint else message
    if reason.startswith("Timeout "):  # Playwright's own time limit, for example "Timeout 45000ms exceeded."
        limit = reason.rstrip(".")
        return f"The page did not finish loading in time ({limit}), so the browser could not open the page."
    return f"The browser could not open the page ({reason})."


def http_error(status: int, status_text: str) -> tuple[str, str]:
    """For a page that answered with an HTTP error: what happened, and the hint for the tester.

    The standard reason phrase is used when there is one (HTTP/2 sends none), otherwise the server's own.
    """
    try:
        phrase = HTTPStatus(status).phrase
    except ValueError:
        phrase = status_text.strip()
    what_happened = f"The page returned HTTP {status} ({phrase})" if phrase else f"The page returned HTTP {status}"
    hint = "Check the address." if status < 500 else "Check that the site is working, then try again."
    return what_happened, hint


def png_size(path: Path) -> tuple[int, int]:
    """Width and height of a PNG file, read from its header (bytes 16 to 24 of the IHDR chunk)."""
    header = path.read_bytes()[:24]
    return int.from_bytes(header[16:20], "big"), int.from_bytes(header[20:24], "big")


class OriginGuard:
    """The route handler that keeps the browser on the approved origin.

    A top-level navigation to another origin is aborted and recorded as "blocked navigation: <url>".
    A sub-resource (image, script, style, frame) from another origin may load and is recorded as
    "external resource: <url>". Each address is recorded once, in the order it was first seen.
    """

    def __init__(self, approved_origin: str) -> None:
        self.approved_origin = approved_origin
        self.notes: list[str] = []

    def note(self, text: str) -> None:
        if text not in self.notes:
            self.notes.append(text)

    def handle(self, route: Route, request: Request) -> None:
        origin = findings.origin_of(request.url)
        if not origin or origin == self.approved_origin:
            route.continue_()
            return
        is_top_level = False
        if request.is_navigation_request():
            try:
                is_top_level = request.frame.parent_frame is None
            except PlaywrightError:
                is_top_level = True  # no frame to ask about: treat it as the page itself
        if is_top_level:
            # The request never leaves the browser. Answering it with "204 No Content" makes the
            # browser cancel the navigation and stay on the current page, so the approved page can
            # still be read (aborting it instead would replace the page with an error page).
            self.note(f"blocked navigation: {request.url}")
            route.fulfill(status=204, body="")
            return
        self.note(f"external resource: {request.url}")
        route.continue_()


class LiveOriginGuard(OriginGuard):
    """Keep the interactive map in one document. Check each HTTP response before Chromium receives it."""

    def __init__(self, approved_origin: str, page: Page, cache_dir: str = "", *, load_site_resources: bool = False,
                 startup_resources=None) -> None:
        super().__init__(approved_origin)
        self.page = page
        self.cache = PassiveCache(cache_dir, approved_origin, startup_resources=startup_resources)
        self.load_site_resources = load_site_resources
        self.interactive = False
        self.main_load_error = ""
        self.display_blocked = False

    def handle(self, route: Route, request: Request) -> None:
        try:
            frame = request.frame
        except PlaywrightError:
            frame = None  # the initial request for a popup may not have a frame yet
        if frame is None or frame.page != self.page:
            route.fulfill(status=403, body="Popups are closed in the live map.")
            return
        if self.interactive and request.is_navigation_request() and frame.parent_frame is None:
            route.fulfill(status=204, body="")
            self.page.close()
            return
        if findings.origin_of(request.url) != self.approved_origin:
            if (self.load_site_resources and not self.interactive and frame == self.page.main_frame
                    and not request.is_navigation_request()):
                replay = self.cache.for_request(request, initial_display=True)
                if replay is not None:
                    body, headers = replay
                    route.fulfill(status=200, headers=headers, body=body)
                    return
            if self.cache.entries and frame == self.page.main_frame:
                replay = self.cache.for_request(request)
                if replay is not None:
                    body, headers = replay
                    route.fulfill(status=200, headers=headers, body=body)
                    return
            self.note(f"blocked external request: {request.url}")
            if not self.interactive and getattr(request, "resource_type", None) in {"script", "stylesheet", "font", "image"}:
                self.display_blocked = True
            route.fulfill(status=403, body="Outside the live map origin.")
            return
        try:
            response = route.fetch(max_redirects=0, timeout=STEP_TIMEOUT_MS)
        except PlaywrightError as error:
            if request.is_navigation_request() and frame.parent_frame is None:
                detail = str(error).casefold()
                if "certificate" in detail:
                    self.main_load_error = ("The live-map browser could not verify this site's TLS certificate. "
                                            "Check the workstation trust settings and retry the live map.")
                elif "timeout" in detail:
                    self.main_load_error = "The live-map request timed out while loading the page. Retry the live map."
                else:
                    self.main_load_error = "The live-map browser could not reach the page. Check the connection and retry the live map."
            route.fulfill(status=502, body="The live map could not load this resource.")
            return
        try:
            if 300 <= response.status < 400 and response.headers.get("location"):
                self.note(f"blocked redirect: {request.url}")
                route.fulfill(status=403, body="Redirects are disabled in the live map. Inspect the final address.")
            else:
                route.fulfill(response=response)
        finally:
            response.dispose()

    def finish_startup(self):
        self.cache.display_resources.clear()
        self.interactive = True


def use_browser_language(page: Page) -> None:
    # Read the empty, fresh tab. Chromium normally adds this header after request
    # interception; the live guard forwards the request before that happens.
    language = page.evaluate("() => navigator.language")
    if isinstance(language, str) and re.fullmatch(r"[A-Za-z0-9-]{1,63}", language):
        page.context.set_extra_http_headers({"Accept-Language": language})


def count_matches(page: Page, selector: str, targets: JSHandle, index: int) -> tuple[int, bool]:
    """How many elements the selector matches on the live page, and whether the target is one of them."""
    try:
        found = page.locator(selector).evaluate_all(MATCH_SCRIPT, {"targets": targets, "index": index})
    except PlaywrightError:
        return 0, False  # a selector the page cannot use counts as matching nothing
    return int(found[0]), bool(found[1])


def read_details(page: Page, targets: JSHandle, indices: list[int]) -> list[dict]:
    """DETAILS_SCRIPT's answer for each of these captured elements, or empty details for all of them
    when the page cannot be read (the states then stay unknown and no card is tried)."""
    try:
        return page.evaluate(DETAILS_SCRIPT, {"targets": targets, "indices": indices})
    except PlaywrightError:
        return [{} for _ in indices]


def checked_state(role: Optional[str], value: Optional[str]) -> Optional[bool]:
    """True or False for a checkbox, radio button or switch, as the browser reads it (an ARIA one with
    no aria-checked is not checked); None for any other element, the mixed state or a state not read."""
    if role not in CHECKABLE_ROLES or value is None or value == "mixed":
        return None
    return value == "true"


def locate(
    page: Page, raw: dict, targets: JSHandle, capture_index: int
) -> tuple[list[Locator], Optional[Locator], list[str]]:
    """The ranked, counted locators of one element, its best locator and the locator warnings."""
    counted: list[Locator] = []
    for candidate in locators.build_candidates(raw):
        count, hit = count_matches(page, candidate.selector, targets, capture_index)
        if candidate.strategy == "role" and not hit and not raw.get("a11y_hidden"):
            # Playwright may treat the element as hidden where capture.js did not: try once more
            # with include_hidden=True and keep that version when it finds the element.
            retry = locators.role_candidate(raw["role"], raw.get("name") or "", include_hidden=True)
            retry_count, retry_hit = count_matches(page, retry.selector, targets, capture_index)
            if retry_hit:
                candidate, count, hit = retry, retry_count, retry_hit
        if candidate.only_if_unique and not (count == 1 and hit):
            continue  # page data such as a data-* attribute shared by many elements is not a locator
        counted.append(locators.make_locator(candidate, count, hit))

    plain_role = next((item for item in counted if item.strategy == "role"), None)
    if plain_role is not None and plain_role.match_count > 1 and not raw.get("a11y_hidden"):
        # The name repeats on the page: add the nearest container that makes it unique.
        for candidate in locators.scoped_role_candidates(raw):
            count, hit = count_matches(page, candidate.selector, targets, capture_index)
            scoped = locators.make_locator(candidate, count, hit)
            if scoped.unique:
                counted.append(scoped)
                break

    ranked = locators.rank_locators(counted)
    best = locators.pick_best(ranked)
    return ranked, best, findings.locator_warnings(raw, ranked, best)


def keep_record(raw: dict, scope: Scope) -> bool:
    """Whether the tester's scope keeps this element (the root selector is applied in the page)."""
    if not scope.include_hidden and not raw.get("visible", True):
        return False
    if scope.include_types:
        wanted = {item.strip().lower() for item in scope.include_types}
        return (raw.get("role") or "") in wanted or (raw.get("tag") or "") in wanted
    return True


def guard_report(load: classifier.GuardLoad, result: injection.GuardResult, mode: str) -> InjectionGuardReport:
    """The record of how the injection guard ran, and in which mode, kept in the inspection."""
    used = load.classifier is not None
    return InjectionGuardReport(
        classifier_mode=mode,
        layers=["word rules", "classifier"] if used else ["word rules"],
        classifier_used=used,
        classifier_model=load.model,
        classifier_threshold=load.classifier.threshold if load.classifier is not None else None,
        classifier_note=result.note if used else load.note,
        samples=result.samples,
        samples_scored=result.samples_scored,
        samples_too_short=result.samples_too_short,
        flagged_by_rules=result.flagged_by_rules,
        flagged_by_classifier=result.flagged_by_classifier,
        classifier_load_ms=load.load_ms,
        classifier_ms=result.score_ms,
    )


def relative_to_data(artifacts: Path, file_name: str) -> str:
    """The path of an artifact relative to the data folder: artifacts/<inspection_id>/<file>."""
    return str(PurePosixPath(artifacts.parent.name, artifacts.name, file_name))


class Inspector:
    """One inspection from start to end. `run` always returns an Inspection, done or failed."""

    def __init__(self, job: InspectionJob, emit: Emit = print_progress,
                 guard_loader: Optional[classifier.BackgroundLoad] = None) -> None:
        self.job = job
        self.emit = emit
        # Loads the injection guard's classifier; None means the word rules alone (as in most unit tests).
        # It is started only when the mode, set in `run`, is advisory or quarantine.
        self.guard_loader = guard_loader
        self.guard_mode = job.classifier_mode or "off"
        self.form_privacy_active = False
        self.id_of_capture: dict[int, str] = {}
        self.artifacts = Path(job.artifacts_dir).resolve()
        self.page_origin = findings.origin_of(job.url)
        self.inspection = Inspection(
            inspection_id=job.inspection_id,
            url=job.url,
            started_at=now_iso(),
            scope=job.scope,
            inspection_pass=job.inspection_pass,
            parent_inspection_id=job.parent_inspection_id,
            approved_origin=job.approved_origin,
            viewport_width=VIEWPORT["width"],
            viewport_height=VIEWPORT["height"],
            browser=BrowserInfo(name="chromium", headless=not job.headed),
        )

    def fail(self, error: str) -> Inspection:
        self.inspection.status = "failed"
        self.inspection.error = error
        self.inspection.finished_at = now_iso()
        return self.inspection

    def guard_load(self) -> classifier.GuardLoad:
        """The classifier for this inspection: none when the mode is off, so the model is never loaded."""
        if self.guard_mode == "off":
            return classifier.GuardLoad(None, classifier.OFF_NOTE)
        if self.guard_loader is None:
            return classifier.GuardLoad(None, classifier.NOT_STARTED)
        return self.guard_loader.result()

    def run(self) -> Inspection:
        if not self.page_origin:
            return self.fail("only http and https addresses can be inspected")
        approved = findings.origin_of(self.job.approved_origin)
        if self.page_origin != approved:
            return self.fail(
                f"the address is on {self.page_origin}, not on the approved origin {approved or self.job.approved_origin}"
            )
        try:
            self.guard_mode = self.job.classifier_mode or classifier.read_mode()
        except classifier.ClassifierSettingsError as error:
            return self.fail(f"the injection guard is not set up: {error}")
        self.artifacts.mkdir(parents=True, exist_ok=True)
        if self.guard_loader is not None and self.guard_mode != "off":
            self.guard_loader.start()  # checks and loads the classifier while the browser opens the page
        with sync_playwright() as playwright:
            mode = "headed" if self.job.headed else "headless"
            started = time.perf_counter()
            startup_resources = {}
            if self.job.live_map and self.job.live_load_site_resources:
                self.emit("preparing", "Preparing public display resources in a separate headless browser")
                startup_resources = self.prepare_display(playwright.chromium)
                self.emit("preparing", f"Prepared {len(startup_resources)} public display resources in memory")
            self.emit("launching", f"Starting Chromium ({mode})")
            try:
                # channel="chromium" uses the full Chromium build for headless runs too, so the
                # separate headless shell does not have to be installed.
                browser = playwright.chromium.launch(headless=not self.job.headed, channel="chromium")
            except PlaywrightError as error:
                startup_resources.clear()
                if "Executable doesn't exist" in str(error):
                    return self.fail(
                        "Chromium for Playwright is not installed: run "
                        ".venv\\Scripts\\python.exe -m playwright install chromium"
                    )
                return self.fail(f"could not start Chromium: {first_line(error)}")
            try:
                self.inspection.browser.version = browser.version
                return self.inspect_page(browser, started, startup_resources=startup_resources)
            finally:
                startup_resources.clear()
                browser.close()

    def prepare_display(self, chromium):
        try:
            browser = chromium.launch(headless=True, channel="chromium")
            try:
                context = browser.new_context(viewport=VIEWPORT, service_workers="block", accept_downloads=False)
                try:
                    page = context.new_page()
                    use_browser_language(page)
                    collector = PassiveCollector(context, page, self.page_origin, memory_only=True)
                    context.on("page", lambda popup: popup.close())
                    context.route_web_socket("**/*", lambda socket: socket.close())
                    def handle(route, request):
                        if allow_preparation_request(request, page, self.page_origin, self.job.url):
                            route.continue_()
                        else:
                            route.abort()
                    context.route("**/*", handle)
                    guard_preparation_responses(context, page)
                    response = page.goto(self.job.url, wait_until="load", timeout=min(self.job.timeout_s, 30) * 1000)
                    if not response or response.status != 200 or findings.origin_of(page.url) != self.page_origin:
                        return {}
                    try:
                        page.wait_for_load_state("networkidle", timeout=NETWORK_IDLE_WAIT_MS)
                    except PlaywrightTimeout:
                        pass
                    return collector.startup_resources()
                finally:
                    context.close()
            finally:
                browser.close()
        except PlaywrightError:
            return {}  # The isolated map can still open without these optional display assets.

    def inspect_page(self, browser, started: float, *, startup_resources=None) -> Inspection:
        size = {"no_viewport": True} if self.job.live_map else {"viewport": VIEWPORT, "device_scale_factor": 1}
        context = browser.new_context(
            **size,
            service_workers="block",
            accept_downloads=False,
        )
        page = context.new_page()
        collector = None
        guard: OriginGuard
        if self.job.live_map:
            use_browser_language(page)
            guard = LiveOriginGuard(self.page_origin, page, self.job.live_asset_cache_dir,
                                    load_site_resources=self.job.live_load_site_resources, startup_resources=startup_resources)
            context.on("page", lambda popup: popup.close())
            context.route_web_socket("**/*", lambda socket: socket.close())
        else:
            guard = OriginGuard(self.page_origin)
            collector = PassiveCollector(context, page, self.page_origin)
        context.route("**/*", guard.handle)
        page.set_default_timeout(STEP_TIMEOUT_MS)
        page_seconds = max(5, min(60, self.job.timeout_s - CAPTURE_MARGIN_S))
        page.set_default_navigation_timeout(page_seconds * 1000)
        try:
            result = self.capture(page, guard, started)
            if collector and result.status == "done":
                verify_style = None
                if self.form_privacy_active and result.final_url and collector.responses:
                    try:
                        privacy = page.evaluate_handle(CAPTURE_SCRIPT.read_text(encoding="utf-8"),
                                                       {"privacyOnly": True, "requestedUrl": self.job.url})
                        def verify_style(css):
                            return privacy.evaluate("(capture, css) => capture.allowsCacheText?.(css) === true", css)
                    except PlaywrightError:
                        pass
                collector.save(self.artifacts / "live-assets", private=self.form_privacy_active or not result.final_url,
                               verify_stylesheet=verify_style)
            return result
        finally:
            # Resource URLs are free-form page observations and can repeat a protected field.
            if not self.form_privacy_active:
                self.inspection.blocked_or_external = guard.notes + self.inspection.blocked_or_external
            context.close()

    def capture(self, page: Page, guard: OriginGuard, started: float) -> Inspection:
        job, inspection = self.job, self.inspection
        self.emit("navigating", f"Opening {job.url}")
        away = self.redirect_off_origin(page)
        if away:
            guard.note(f"blocked navigation: {away}")
            return self.fail(
                f"could not open the page: the address redirects to another origin ({away}), so it was not opened"
            )
        # Every inspection starts with a fresh browser. The redirect probe uses that
        # context's request client, so discard cookies the probe alone created before
        # the tester's first navigation. Cookies from the actual page then work normally.
        page.context.clear_cookies()
        try:
            response = page.goto(job.url, wait_until="load")
        except PlaywrightError as error:
            return self.fail(self.open_error(first_line(error), guard))
        try:
            page.wait_for_load_state("networkidle", timeout=NETWORK_IDLE_WAIT_MS)
        except PlaywrightTimeout:
            pass  # a page that keeps the network busy is captured as it is after the load event
        inspection.final_url = page.url
        if findings.origin_of(page.url) != self.page_origin:
            return self.fail(f"the browser ended on {page.url}, not on the approved origin, so the page was not read")
        if response is not None and response.status >= 400:
            # An error page (404, 500, ...) is not the page the tester asked for: keep a picture of it
            # and stop, rather than report it as a page with no controls.
            what_happened, hint = http_error(response.status, response.status_text)
            self.save_capture_artifacts(page, message=f"{what_happened}; saving a screenshot of the error page")
            inspection.browser_ms = round((time.perf_counter() - started) * 1000, 1)
            if isinstance(guard, LiveOriginGuard) and guard.main_load_error:
                return self.fail(guard.main_load_error)
            return self.fail(f"{what_happened}, so there was nothing to inspect. {hint}")
        page.evaluate("() => window.scrollTo(0, 0)")

        self.emit("capturing", "Reading the interactive elements")
        options = {"rootSelector": job.scope.root_selector, "maxElements": MAX_ELEMENTS, "requestedUrl": job.url}
        result = page.evaluate_handle(CAPTURE_SCRIPT.read_text(encoding="utf-8"), options)
        data = result.evaluate("result => result.data")
        targets = result.evaluate_handle("result => result.elements")

        self.form_privacy_active = data["hasPrivateFormValues"]
        inspection.title = data["title"]
        if data.get("privateLocation"):
            inspection.final_url = ""
        error = data.get("error")
        elements: list[ElementFinding] = []
        if not error:
            elements = self.build_elements(page, data, targets)
        self.save_capture_artifacts(page, already_private=data["hasPrivateFormValues"])
        inspection.browser_ms = round((time.perf_counter() - started) * 1000, 1)
        if error:
            return self.fail(error)

        inspection.elements = elements
        inspection.element_count = len(elements)
        inspection.dom_hash = findings.compute_dom_hash(elements)
        inspection.site_version = findings.site_version(inspection.dom_hash)
        inspection.status = "done"
        inspection.finished_at = now_iso()
        if job.live_map:
            assert isinstance(guard, LiveOriginGuard)
            guard.finish_startup()
            inspection.live_map_resources_blocked = guard.display_blocked
            inspection.viewport_width = data.get("viewport_width", inspection.viewport_width)
            inspection.viewport_height = data.get("viewport_height", inspection.viewport_height)
            self.show_live_map(page, result)
        elif job.headed:
            self.show_found(page, targets, elements)
        return inspection

    def show_live_map(self, page: Page, result: JSHandle) -> None:
        """Keep the captured document interactive until the tester finishes or the map expires."""
        options = {"marks": list(self.id_of_capture.items()), "types": self.job.scope.include_types or [],
                   "timeoutMs": LIVE_MAP_SECONDS * 1000, "resourcesBlocked": self.inspection.live_map_resources_blocked}
        stage = "open"
        try:
            # A locator check or full-page screenshot may have scrolled the live window.
            page.evaluate("() => window.scrollTo({top: 0, left: 0, behavior: 'instant'})")
            live = result.evaluate_handle(LIVE_MAP_SCRIPT.read_text(encoding="utf-8"), options)
            if self.job.headed:
                page.bring_to_front()
            warning = " Some external display resources were blocked; the page may look incomplete." if self.inspection.live_map_resources_blocked else ""
            self.emit("showing", "Live map open in Chromium. Choose Finish map or close the window to see the findings." + warning)
            stage = "continue"
            # Poll the locally owned job folder so the app tab can release the same
            # window as the in-page Finish button. No host binding goes into the site.
            signal = Path(self.job.artifacts_dir) / "finish-live-map"
            while not signal.exists():
                reason = live.evaluate("""map => Promise.race([map.finished,
                    new Promise(resolve => setTimeout(() => resolve("pending"), 300))])""")
                if reason != "pending":
                    break
        except (PlaywrightError, OSError) as error:
            if page.is_closed():
                return
            if stage == "continue" and "Execution context was destroyed" in str(error):
                # Check the old handle independently: page script errors can contain the same text.
                try:
                    result.evaluate("() => true")
                except PlaywrightError:
                    return
            message = f"Could not {stage} the live map. The saved findings are available. {first_line(error)[:200]}"
            self.inspection.live_map_error = message
            self.emit("showing", message)

    def show_found(self, page: Page, targets: JSHandle, elements: list[ElementFinding]) -> None:
        """In a visible browser, outline the found elements and keep the window open for HEADED_SHOW_MS.

        The inspection is complete before this runs, and the screenshot and page copy are already saved,
        so a page that navigates away or closes during the pause loses only the outlines.
        """
        boxed = {element.element_id for element in elements if element.bbox}
        marks = [{"index": index, "id": element_id} for index, element_id in self.id_of_capture.items()
                 if element_id in boxed]
        self.emit("showing", f"Outlining the {len(marks)} elements found in the visible browser "
                             f"for {HEADED_SHOW_MS // 1000} s")
        try:
            page.evaluate(SHOW_SCRIPT, {"targets": targets, "marks": marks})
            page.wait_for_timeout(HEADED_SHOW_MS)
        except PlaywrightError:
            pass  # the result stands; only the outlines were lost

    def redirect_off_origin(self, page: Page) -> Optional[str]:
        """Follow the job address's HTTP redirects without the browser and return the first address
        that is not on the approved origin, or None when every step stays on it.

        Chromium follows a server's redirect by itself, and Playwright's route handler never sees
        the redirected request, so the guard alone could not stop it. This check asks the server
        first, through the context's own request client (which shares the context's cookies and
        is not routed). When the check cannot reach the server, the browser's own attempt reports
        the problem.
        """
        url = self.job.url
        for _ in range(MAX_REDIRECTS):
            try:
                response = page.context.request.get(url, max_redirects=0, timeout=STEP_TIMEOUT_MS)
            except PlaywrightError:
                return None
            status, location = response.status, response.headers.get("location")
            response.dispose()
            if not (300 <= status < 400 and location):
                return None
            url = urljoin(url, location)
            if findings.origin_of(url) != self.page_origin:
                return url
        return None

    @staticmethod
    def open_error(reason: str, guard: OriginGuard) -> str:
        """The error for a page that could not be opened, naming a blocked redirect when there was one."""
        blocked = [note for note in guard.notes if note.startswith("blocked navigation: ")]
        if blocked:
            return f"could not open the page: it sent the browser to another origin, which was blocked ({blocked[0]})"
        return navigation_error(reason)

    def build_elements(self, page: Page, data: dict, targets: JSHandle) -> list[ElementFinding]:
        """Findings for the kept records, then the injection guard and the accessibility check."""
        kept = [(index, raw) for index, raw in enumerate(data["records"]) if keep_record(raw, self.job.scope)]
        self.emit("locators", f"Checking the locators of {len(kept)} elements on the live page")
        elements: list[ElementFinding] = []
        # Which capture.js element each finding came from, so the visible browser can outline it later.
        id_of_capture: dict[int, str] = self.id_of_capture
        duplicate_ids: dict[str, int] = data.get("duplicate_ids") or {}
        details = read_details(page, targets, [capture_index for capture_index, _raw in kept])
        for new_index, ((capture_index, raw), detail) in enumerate(zip(kept, details, strict=True)):
            raw["cards"] = [] if data["hasPrivateFormValues"] else detail.get("cards") or []
            ranked, best, extra = locate(page, raw, targets, capture_index)
            own_id = (raw.get("attributes") or {}).get("id")
            if own_id and own_id in duplicate_ids:
                extra.append(findings.WARN_DUPLICATE_ID.format(id=own_id, count=duplicate_ids[own_id]))
            finding = findings.build_finding(raw, new_index, self.page_origin, page.url, ranked, best, extra)
            finding.checked = checked_state(raw.get("role"), detail.get("checked"))
            finding.required = bool(detail.get("required"))
            elements.append(finding)
            id_of_capture[capture_index] = finding.element_id
        if data.get("skipped"):
            self.inspection.blocked_or_external.append(
                f"skipped: {data['skipped']} interactive elements after the first {MAX_ELEMENTS}"
            )

        load = self.guard_load()
        layers = (f"word rules and classifier, {self.guard_mode}" if load.classifier is not None
                  else f"word rules only: {load.note}")
        self.emit("checks", f"Running the injection guard ({layers}) and the accessibility check")
        samples = [injection.TextSample(text=self.inspection.title, source="page_title")]
        for sample in data.get("text_samples") or []:
            samples.append(injection.TextSample(
                text=sample["text"],
                source=sample["source"],
                hidden=bool(sample["hidden"]),
                element_id=id_of_capture.get(sample["owner"]),
                css_path=sample.get("css_path") or "",
            ))
        guarded = injection.run_guard(samples, load.classifier, advisory=self.guard_mode == "advisory")
        quarantined = guarded.quarantined
        self.inspection.quarantined = quarantined
        self.inspection.classifier_flags = guarded.flags  # advisory only: shown to the tester, never withheld
        self.inspection.injection_guard = guard_report(load, guarded, self.guard_mode)
        for element in elements:
            ids = [item.quarantine_id for item in quarantined if item.element_id == element.element_id]
            if ids:
                element.warnings.append(findings.WARN_QUARANTINED.format(ids=", ".join(ids)))

        inline_ids = {id_of_capture[index] for index, raw in kept if raw.get("inline_in_text")}
        self.inspection.a11y_issues = a11y.check_accessibility(elements, duplicate_ids, inline_ids)

        for element in elements:
            for warning in element.warnings:
                if warning.startswith("Links to another origin"):
                    href = element.attributes.get("href", "")
                    self.inspection.blocked_or_external.append(f"external link: {href} ({element.element_id})")
        return elements

    def save_capture_artifacts(self, page: Page, *, already_private: bool = False,
                               message: str = "Saving a full-page screenshot and a copy of the page") -> None:
        # HTML and pixels can retain a field or its echo. Check again before saving them,
        # including HTTP error pages and forms that populated while locators were being counted.
        if not already_private:
            options = {"privacyOnly": True, "requestedUrl": self.job.url}
            handle = page.evaluate_handle(CAPTURE_SCRIPT.read_text(encoding="utf-8"), options)
            privacy = handle.evaluate("result => result.data")
            self.inspection.title = privacy["title"]
            if privacy.get("privateLocation"):
                self.inspection.final_url = ""
            already_private = privacy["hasPrivateFormValues"]
        if already_private:
            self.form_privacy_active = True
            save_pixels = bool(self.inspection.final_url) and os.environ.get(SCREENSHOT_FORM_PRIVACY_ENV) == "off"
            if save_pixels:
                note = "Screenshot saved with form privacy disabled. HTML withheld for form privacy."
                self.emit("screenshot", note)
                self.save_screenshot(page)
            else:
                note = "Screenshot and HTML withheld for form privacy."
                self.emit("screenshot", note)
            self.inspection.blocked_or_external.append(note)
            return
        self.emit("screenshot", message)
        self.save_screenshot(page)
        copy = self.artifacts / "page.html"
        copy.write_text(page.content(), encoding="utf-8")
        self.inspection.page_copy_path = relative_to_data(self.artifacts, "page.html")

    def save_screenshot(self, page: Page) -> None:
        """Save the browser's full-page PNG and store its coordinates for the visual map."""
        screenshot = self.artifacts / "screenshot.png"
        page.screenshot(path=str(screenshot), full_page=True, scale="css")
        width, height = png_size(screenshot)
        self.inspection.screenshot_path = relative_to_data(self.artifacts, "screenshot.png")
        self.inspection.screenshot_width = width
        self.inspection.screenshot_height = height


def write_result(inspection: Inspection, artifacts: Path) -> Path:
    """Write inspection.json into the artifacts folder and return its absolute path."""
    artifacts.mkdir(parents=True, exist_ok=True)
    path = artifacts / "inspection.json"
    path.write_text(inspection.model_dump_json(indent=2), encoding="utf-8")
    return path.resolve()


def main() -> int:
    job = InspectionJob.model_validate_json(sys.stdin.read())
    inspector = Inspector(job, guard_loader=classifier.BackgroundLoad())
    try:
        inspection = inspector.run()
    except Exception as error:  # the worker must always leave a result behind
        traceback.print_exc(file=sys.stderr)
        inspection = inspector.fail(f"the inspector stopped with an error: {type(error).__name__}: {first_line(error)}")
    if inspection.status == "failed":
        print_progress("failed", inspection.error or "the inspection failed")
    else:
        print_progress("saving", "Writing inspection.json")
    path = write_result(inspection, inspector.artifacts)
    if inspection.status == "done":
        print_progress("done", f"Found {inspection.element_count} interactive elements")
    print(f"RESULT {path}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
