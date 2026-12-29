"""An optional local check around a generated test. Never click or change the page."""
from __future__ import annotations

from collections.abc import Generator
from contextlib import suppress
from typing import Any

import pytest
from playwright.sync_api import Error, JSHandle, Page, TimeoutError

from wta.runner.test_runner import normalise_nodeid

FEEDBACK_WAIT_MS = 2500

# A private handle retains the clicked form and region in the original document.
# Capture before the form's handlers run. No field values or DOM text come back
# to Python, only a fixed status. An empty region can become visible on submit.
_OBSERVE = r"""
messages => {
    const clean = s => s.trim().replace(/\s+/g, " ");
    const expected = messages.map(clean);
    const selector = '[aria-live="polite" i], [aria-live="assertive" i], [role="alert" i], [role="status" i]';
    function area(form) {
        const regions = Array.from(form.querySelectorAll(selector))
            .filter(r => !r.matches('[aria-live="off" i]') && r.closest("form") === form);
        return regions.length === 1 ? regions[0] : null;
    }
    function shown(el) {
        const box = el.getBoundingClientRect();
        return box.width > 0 && box.height > 0 &&
            el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true}) &&
            !el.closest('[hidden], [aria-hidden="true" i]');
    }
    function visibleMessages(region) {
        const found = new Set();
        // A bold word within "Example: <b>Welcome</b>" is not a separate
        // message. Preserve browser line boundaries between paragraphs and
        // list items, and accept a whole message split across styled spans.
        const rendered = region.innerText;
        const lines = new Set(rendered.split("\n").map(clean));
        lines.add(clean(rendered));
        for (const el of [region, ...region.querySelectorAll("*")]) {
            if (!(el instanceof HTMLElement) || !shown(el)) continue;
            // Inline formatting belongs to its surrounding message. A hidden
            // duplicate line elsewhere must not validate a bold fragment.
            if (el !== region && getComputedStyle(el).display.startsWith("inline")) continue;
            const text = clean(el.innerText);
            if (!expected.includes(text) || !lines.has(text)) continue;
            // Ignore non-rendered helpers. Opacity-zero descendants can
            // still contribute to innerText and cannot prove visibility.
            if (Array.from(el.querySelectorAll("*")).some(child =>
                child instanceof HTMLElement && child.checkVisibility({checkVisibilityCSS: true}) &&
                !shown(child) && clean(child.innerText))) continue;
            found.add(text);
        }
        return found;
    }
    let clicks = 0, form, region, stale;
    window.addEventListener("click", event => {
        if (!event.isTrusted || ++clicks !== 1) return;
        const control = event.composedPath().find(el =>
            el instanceof HTMLButtonElement || el instanceof HTMLInputElement);
        form = control ? control.form : event.target.closest("form");
        region = form && area(form);
        if (region) stale = visibleMessages(region).size > 0;
    }, true);
    return () => {
        if (clicks !== 1) return "click";
        if (!region || !region.isConnected || area(form) !== region || stale === undefined) return "area";
        if (stale) return "stale";
        const found = visibleMessages(region);
        return expected.every(text => found.has(text)) ? "ok" : false;
    };
}
"""
_FAILURES = {
    "click": "Could not observe exactly one click on the page.",
    "area": "The clicked form needs one stable live feedback area on this page.",
    "stale": "An expected message was already visible in the feedback area before the click.",
}


def _verify(page: Page, observer: JSHandle | None) -> None:
    if observer is None:
        raise AssertionError("Form feedback could not be observed on the original page.")
    try:
        status = page.wait_for_function("observe => observe()", arg=observer,
                                        polling=75, timeout=FEEDBACK_WAIT_MS).json_value()
    except TimeoutError:
        raise AssertionError("Form feedback did not show all exact messages together after the click.") from None
    except Error:
        raise AssertionError("Form feedback could not be verified. The original page must stay open.") from None
    if status != "ok":
        raise AssertionError("Form feedback check failed. " + _FAILURES.get(status, "Observation unavailable."))


class FormFeedback:
    """A pytest call wrapper only installed for jobs with approved extra checks."""

    def __init__(self, checks: dict[str, list[str]]) -> None:
        self.checks = checks

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_call(self, item: Any) -> Generator[None, Any, None]:
        messages = self.checks.get(normalise_nodeid(item.nodeid))
        if not messages:
            yield
            return
        page = item.funcargs["page"]
        observer = None

        def observe(*_: Any) -> None:
            nonlocal observer
            with suppress(Error):
                observer = page.evaluate_handle(_OBSERVE, messages)

        page.once("domcontentloaded", observe)
        try:
            yield  # Preserve failures raised by the generated assertions.
            _verify(page, observer)
        finally:
            if observer is not None:
                with suppress(Error):
                    observer.dispose()
