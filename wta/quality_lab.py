"""Run reproducible local experiments on assertion strength and the offline plan generator."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from threading import BoundedSemaphore
from urllib.parse import urlsplit

from playwright.sync_api import Page, expect, sync_playwright

from wta.llm import offline_plan
from wta.llm.case_plan import INSTRUCTION, PROPOSAL
from wta.llm.prompt import element_payload
from wta.llm.provider import ProviderRequest
from wta.llm.settings import OFFLINE_MODEL
from wta.llm.task_line import task_line
from wta.llm.withholding import Withholder
from wta.models import CasePlan, CasePlanAnswer, ElementFinding, Inspection, Locator
from wta.plan_grounding import ground_plan


@dataclass(frozen=True)
class Scenario:
    key: str
    goal: str
    controls: tuple[str, ...]
    steps: tuple[tuple[str, str | None, str | None], ...]
    outcomes: tuple[tuple[str, str, str], ...]


START = ("goto", None, "/login")
CLICK = ("click", "e001", None)
SCENARIOS = (
    Scenario("login-feedback", 'Press Submit. Display "Invalid login".', ("button",),
             (START, CLICK), (("page_text_exact", "Invalid login", "observed"),)),
    Scenario("unknown-outcome", "Submit the form.", ("button",),
             (), ()),
    Scenario("search-result", 'Enter "Ada". Press Submit. Show "One result".', ("textbox", "button"),
             (START, ("fill", "e001", "Ada"), ("click", "e002", None)),
             (("page_text_exact", "One result", "observed"),)),
    Scenario("checkbox", 'Check the box. Show "Saved".', ("checkbox",),
             (START, ("check", "e001", None)), (("page_text_exact", "Saved", "observed"),)),
    Scenario("two-messages", 'Press Submit. Show "Saved". Also display "Changes synced".', ("button",),
             (START, CLICK), (("page_text_exact", "Saved", "observed"), ("page_text_exact", "Changes synced", "observed"))),
    Scenario("destination", "Press Submit. Navigate to /dashboard.", ("button",),
             (START, CLICK), (("url", "/dashboard", "observed"),)),
)


def _control(index: int, role: str) -> ElementFinding:
    name = {"button": "Submit", "textbox": "Search", "checkbox": "Remember"}[role]
    locator = Locator(strategy="role", expression=f"page.get_by_role('{role}', name='{name}')",
                      selector=f'role={role}[name="{name}"]', match_count=1, unique=True,
                      stability="high", reason="One named control in this fixture.")
    return ElementFinding(element_id=f"e{index:03}", index=index, tag="button" if role == "button" else "input",
                          role=role, accessible_name=name, best_locator=locator, locators=[locator], editable=role == "textbox",
                          attributes={"type": {"button": "submit", "textbox": "text", "checkbox": "checkbox"}[role]})


def _inspection(case: Scenario) -> Inspection:
    controls = [_control(index, role) for index, role in enumerate(case.controls, 1)]
    return Inspection(inspection_id=case.key, started_at="2026-01-01T00:00:00Z", status="done",
                      url="https://fixture.invalid/login", elements=controls)


def _offline_response(case: Scenario, inspection: Inspection) -> dict:
    guard = Withholder([])
    evidence = {"page": {"url": inspection.url}, "selected_elements": [element_payload(e, guard) for e in inspection.elements]}
    prompt = "\n".join([task_line("case_plan"), "Tester's goal: " + json.dumps(case.goal),
                        "<page_data>", json.dumps(evidence), "</page_data>"])
    request = ProviderRequest(OFFLINE_MODEL, INSTRUCTION, prompt, PROPOSAL, "low", 2048, 5.0)
    return json.loads(offline_plan.answer(request).text)


def baseline_responses() -> dict:
    """An editable case-id to raw plan-response mapping for offline comparisons."""
    return {case.key: _offline_response(case, _inspection(case)) for case in SCENARIOS}


def _asks_for_outcome(question: str) -> bool:
    # A case can prefix the question with already-matched actions. Score the question itself.
    for phrase in re.split(r"[.!?]", question.casefold()):
        if not re.search(r"\b(?:what|which|how)\b", phrase):
            continue
        focus = re.split(r"\b(?:after|before|once|when)\b", phrase, maxsplit=1)[0]
        if re.search(r"\b(?:type|enter|fill|click|select|press|input)\b", focus):
            continue
        if re.search(r"\b(?:result|outcome|message|response|text|change|happen|see|appear)\w*\b", phrase) and re.search(
            r"\b(?:verify|expect\w*|follow\w*|happen\w*|appear\w*|display\w*|shown?|see|visible|observe\w*)\b", phrase
        ):
            return True
    return False


def _score_scenario(case: Scenario, responses: dict | None) -> dict:
    inspection = _inspection(case)
    expected = {"steps": [list(s) for s in case.steps], "outcomes": [list(o) for o in case.outcomes]}
    if not case.outcomes:
        expected["clarification"] = "Ask what observable result the tester expects after submitting."
    inputs = [{"id": e.element_id, "role": e.role, "name": e.accessible_name} for e in inspection.elements]
    row = {"id": case.key, "goal": case.goal, "page": inspection.url, "controls": inputs,
           "expected": expected, "actual": [], "grounded": False,
           "matched": False, "questions": [], "notes": [], "error": None}
    try:
        response = _offline_response(case, inspection) if responses is None else responses[case.key]
        answer = CasePlanAnswer.model_validate(response)
        row["questions"] = answer.clarifying_questions
        if not answer.cases:
            row["matched"] = not case.outcomes and any(_asks_for_outcome(q) for q in answer.clarifying_questions)
            return row
        if any(c.status != "active" or any(r.answer for r in c.expected_results) for c in answer.cases):
            raise ValueError("Expected a proposal before tester review.")
        plan = CasePlan(plan_id="public-eval", inspection_id=case.key, goal=case.goal, cases=answer.cases)
        selected = [e.element_id for e in inspection.elements]
        grounding = ground_plan(plan, inspection, selected, from_model=True)
        actual = [{"steps": [[s.action, s.element_id, s.value] for s in item.steps],
                   "outcomes": [[o.kind, o.expected, o.basis] for o in item.expected_results]}
                  for item in plan.cases]
        matched = (len(actual) == 1 and actual[0]["steps"] == expected["steps"]
                   and sorted(actual[0]["outcomes"]) == sorted(expected["outcomes"]) and grounding.valid)
        row.update(actual=actual, grounded=bool(actual) and grounding.valid, notes=grounding.notes, matched=matched)
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        row["error"] = type(exc).__name__
    return row


def scorecard(responses: dict | None = None) -> dict:
    """Score every goal on the same labeled inputs, counting missing and invalid responses in the denominator."""
    rows = [_score_scenario(case, responses) for case in SCENARIOS]
    provider = OFFLINE_MODEL if responses is None else "Tester-supplied candidate"
    return {"benchmark": "public-plan-fixtures-v2", "provider": provider, "total": len(rows),
            "matched": sum(row["matched"] for row in rows), "grounded": sum(row["grounded"] for row in rows),
            "errors": sum(row["error"] is not None for row in rows), "cases": rows}


@dataclass(frozen=True)
class Challenge:
    expected_path: str
    expected_message: str
    baseline_path: str
    baseline_message: str
    fault_path: str
    fault_message: str

    def __post_init__(self) -> None:
        for path in (self.expected_path, self.baseline_path, self.fault_path):
            if (len(path) > 160 or not re.fullmatch(r"/(?:[a-zA-Z0-9._~-]+/)*[a-zA-Z0-9._~-]*", path)
                    or any(part in {".", ".."} for part in path.split("/"))):
                raise ValueError("Use a site path such as /login or /account/done, with simple path segments.")
        if not self.expected_message.strip():
            raise ValueError("Enter the visible message the requirement promises.")
        for message in (self.expected_message, self.baseline_message, self.fault_message):
            if len(message) > 200:
                raise ValueError("Use at most 200 characters per message.")


EXAMPLE = Challenge("/login", "Invalid login", "/login", "Invalid login", "/login", "")
BROWSER_SLOT = BoundedSemaphore(1)
ORIGIN = "http://fixture.invalid"
# This document is fulfilled inside Chromium. Only fixed markup and code execute.
DOCUMENT = """<!doctype html><html lang="en"><title>Assertion fixture</title>
<button type="button">Submit</button><p role="status" hidden></p></html>"""
SETUP = """({path, message}) => {
    document.querySelector('button').onclick = () => {
        const status = document.querySelector('[role=status]');
        status.textContent = message;
        status.hidden = message.length === 0;
        history.replaceState(null, '', path);
    };
}"""


class ChallengeBusy(Exception):
    """Another assertion challenge owns this process's Chromium slot."""


@dataclass(frozen=True)
class Observation:
    variant: str
    path: str
    message: str
    url_pass: bool
    message_pass: bool


def _observe(page: Page, sample: Challenge, label: str, path: str, message: str) -> Observation:
    page.goto(ORIGIN + "/fixture", timeout=3500)
    page.evaluate(SETUP, {"path": path, "message": message})
    page.get_by_role("button", name="Submit").click(timeout=1500)
    try:
        expect(page).to_have_url(ORIGIN + sample.expected_path, timeout=350)
        url_pass = True
    except AssertionError:
        url_pass = False
    status = page.locator('[role="status"]')
    try:
        expect(status).to_be_visible(timeout=350)
        expect(status).to_have_text(sample.expected_message, timeout=350)
        message_pass = True
    except AssertionError:
        message_pass = False
    visible_message = status.inner_text() if status.is_visible() else ""
    return Observation(label, urlsplit(page.url).path, visible_message, url_pass, message_pass)


def run_challenge(sample: Challenge) -> list[Observation]:
    """Exercise just the fixed fixture, in a fresh headless browser, without external requests or stored input."""
    if not BROWSER_SLOT.acquire(blocking=False):
        raise ChallengeBusy
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, timeout=8000)
            try:
                context = browser.new_context(service_workers="block")
                context.route("**/*", lambda route: route.fulfill(body=DOCUMENT, content_type="text/html"))
                page = context.new_page()
                page.set_default_timeout(2000)
                return [_observe(page, sample, "Baseline", sample.baseline_path, sample.baseline_message),
                        _observe(page, sample, "Seeded fault", sample.fault_path, sample.fault_message)]
            finally:
                browser.close()
    finally:
        BROWSER_SLOT.release()
