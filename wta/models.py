"""Shared data shapes for the web testing assistant.

Every component (inspector, runner, store, API, model layer and UI) uses these shapes, so a finding
keeps the same fields from the moment it is observed on the page to the moment it is shown to the
tester or sent to a model.

Coordinates: every bounding box is in CSS pixels in full-page document coordinates (the top-left of
the whole page is 0,0, not the top-left of the visible window). The full-page screenshot is taken at
device scale factor 1, so a box maps onto the screenshot without any scaling.

Phase 2 adds the shapes for test design, generated code, test runs, maintenance and versions at the end of
this file.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from typing import Any, ClassVar, Literal, Optional, TypeVar

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator

LocatorStrategy = Literal[
    "role",
    "label",
    "placeholder",
    "test_id",
    "text",
    "alt",
    "title",
    "css_id",
    "css_attr",
    "css_path",
    "xpath",
]


class Locator(BaseModel):
    strategy: LocatorStrategy
    # The Playwright for Python expression a generated test would use,
    # for example: page.get_by_role("button", name="Sign in")
    expression: str
    # The selector string that page.locator() accepts for the same element,
    # for example: internal:role=button[name="Sign in"i] or #login-button
    selector: str
    # Number of elements this locator matched on the live page at inspection time.
    match_count: int
    # True only when match_count == 1.
    unique: bool
    stability: Literal["high", "medium", "low"]
    reason: str
    # Locator health score from 0 to 100: uniqueness and stability combined.
    score: int = 0
    # One short sentence naming the page change that would break this locator,
    # for example: "would break if the button's visible name 'Sign in' changes".
    would_break_if: str = ""


class BoundingBox(BaseModel):
    x: float
    y: float
    width: float
    height: float


class ElementFinding(BaseModel):
    element_id: str  # "e" + zero-padded index, for example "e007"
    index: int
    tag: str
    role: Optional[str] = None
    accessible_name: Optional[str] = None
    # Where the accessible name came from: aria-label, aria-labelledby, label, text, placeholder,
    # title, alt, value or none.
    name_source: Optional[str] = None
    text: Optional[str] = None  # visible text, trimmed to 200 characters
    attributes: dict[str, str] = Field(default_factory=dict)
    label_text: Optional[str] = None
    # Text next to the element (nearest heading, preceding text or legend), trimmed to 120 characters.
    nearby_text: Optional[str] = None
    visible: bool = True
    # Why the element is not visible, when it is not: hidden attribute, display none, visibility
    # hidden, zero size, off-screen, collapsed or aria-hidden.
    hidden_reason: Optional[str] = None
    enabled: bool = True
    editable: bool = False
    # The live checked state of a checkbox, radio button or switch (native or ARIA): True or False. None for
    # every other element, and for a checkbox in the mixed (partly checked) state.
    checked: Optional[bool] = None
    # True for a field that must be filled in: it has the required attribute or aria-required="true".
    required: bool = False
    bbox: Optional[BoundingBox] = None
    frame_url: Optional[str] = None
    css_path: str = ""
    xpath: str = ""
    form_id: Optional[str] = None  # element_id of the containing form, if the form was itself captured
    region: Optional[str] = None  # nearest landmark: header, nav, main, aside, footer, form, dialog
    locators: list[Locator] = Field(default_factory=list)  # ranked, best first
    best_locator: Optional[Locator] = None
    warnings: list[str] = Field(default_factory=list)
    # True when the element has an inline click handler (an onclick attribute). Only the flag is kept;
    # the handler's code is never recorded, and every on* attribute is left out of `attributes`.
    has_click_handler: bool = False


class QuarantinedText(BaseModel):
    """Page text that reads like an instruction to an AI. It is shown to the tester and never sent."""

    quarantine_id: str  # "q" + zero-padded index, for example "q001"
    element_id: Optional[str] = None  # set when the text belongs to a captured element
    css_path: str = ""
    # Where the text was found: visible_text, hidden_text, attribute:<name>
    source: str
    hidden: bool = False
    text: str  # trimmed to 300 characters
    # The word rules matched and, when the classifier flagged the text too, "classifier: injection 0.97".
    matched_rules: list[str] = Field(default_factory=list)
    classifier_score: Optional[float] = None  # P(INJECTION) when the classifier flagged this text
    # Set when the model screen withheld this text: the model's short reason, or why the whole request
    # was withheld when the screen failed its own check.
    screen_reason: Optional[str] = None


# How the injection guard's classifier runs (config/injection-classifier.json): "off"
# (the shipped default; the model is never loaded), "advisory" (its flags are shown, nothing is withheld
# for them) or "quarantine" (what it flags is withheld). The word rules withhold in every mode.
GuardMode = Literal["off", "advisory", "quarantine"]


class ClassifierFlag(BaseModel):
    """Page text only the classifier flagged while it ran in advisory mode. It is shown to the tester beside
    the flag and is not withheld: it reaches the model like any other page text."""

    flag_id: str  # "f" + zero-padded index, for example "f001"
    element_id: Optional[str] = None  # set when the text belongs to a captured element
    css_path: str = ""
    source: str  # visible_text, hidden_text, page_title or attribute:<name>
    hidden: bool = False
    text: str  # trimmed to 300 characters
    score: float  # P(INJECTION), at or above the threshold


class InjectionGuardReport(BaseModel):
    """How the injection guard checked an inspection's text: which layers ran and, when
    the classifier did not run or did not score every sample, why."""

    # The mode the guard ran in; None in inspections stored before the mode setting, when the classifier
    # withheld what it flagged whenever it could be loaded.
    classifier_mode: Optional[GuardMode] = None
    layers: list[str] = Field(default_factory=lambda: ["word rules"])  # "word rules", "classifier"
    classifier_used: bool = False
    classifier_model: str = ""  # model id and the first 12 characters of the pinned revision
    classifier_threshold: Optional[float] = None
    # Empty when the classifier scored every sample; otherwise why it was not used or what it left out.
    classifier_note: str = ""
    samples: int = 0  # distinct text samples, all checked by the word rules
    samples_scored: int = 0  # of those, how many the classifier scored
    samples_too_short: int = 0  # of those, how many had too few words for the classifier to score
    flagged_by_rules: int = 0
    flagged_by_classifier: int = 0
    classifier_load_ms: Optional[float] = None
    classifier_ms: Optional[float] = None
    # The model screen (wta/llm/screening.py), run after the inspection finishes. None in inspections
    # stored before the screen existed.
    screen_mode: Optional[Literal["off", "quarantine"]] = None
    # not_run: nothing was screened (screen_note says why); done: every candidate text was screened;
    # incomplete: some were not (allowance, errors or max_calls); failed_closed: an answer failed its
    # known-answer check, so every text in that request was withheld.
    screen_status: Literal["not_run", "done", "incomplete", "failed_closed"] = "not_run"
    screen_model: str = ""
    screen_note: str = ""
    screen_texts: int = 0  # page texts that were candidates for the screen
    flagged_by_screen: int = 0
    screen_call_ids: list[str] = Field(default_factory=list)
    screen_ms: Optional[float] = None


A11yIssueKind = Literal[
    "no_accessible_name",
    "unlabelled_field",
    "placeholder_only_label",
    "duplicate_id",
    "small_target",
    "no_keyboard_access",  # can be clicked, but cannot be reached with the keyboard
]


class A11yIssue(BaseModel):
    kind: A11yIssueKind
    element_id: Optional[str] = None
    message: str
    detail: dict[str, str] = Field(default_factory=dict)


class Scope(BaseModel):
    # CSS selector of a container; when set, only elements inside it are captured.
    root_selector: Optional[str] = None
    # ARIA roles or tag names to keep, for example ["button", "link", "textbox"]; None keeps all.
    include_types: Optional[list[str]] = None
    # The design records every interactive control, including hidden, collapsed and off-screen ones
    # (each marked with visible False and a hidden_reason). The tester may turn this off to refine.
    include_hidden: bool = True


class RemoteScreenGrant(BaseModel):
    """A tester authorized one capture scope and page for the Gemini screening purpose."""

    inspection_id: str
    url: str
    scope: Scope
    policy: Literal["gemini-screen-v1"] = "gemini-screen-v1"


class BrowserInfo(BaseModel):
    name: str = "chromium"
    version: str = ""
    headless: bool = False


class ProgressLine(BaseModel):
    step: str  # launching, navigating, capturing, locators, checks, screenshot, saving, screening, done, failed
    message: str
    at: str  # ISO 8601 UTC


class Inspection(BaseModel):
    inspection_id: str  # "insp_" + UTC timestamp + "_" + 4 random hex characters
    url: str
    final_url: str = ""
    title: str = ""
    started_at: str  # ISO 8601 UTC
    finished_at: Optional[str] = None
    scope: Scope = Field(default_factory=Scope)
    status: Literal["running", "done", "failed"] = "running"
    error: Optional[str] = None
    live_map_error: Optional[str] = None
    live_map_resources_blocked: bool = False
    live_map_requested: bool = False
    live_load_site_resources: bool = False
    dom_hash: str = ""  # sha256 of a normalised outline of the captured elements
    # "dom:" + the first 12 characters of dom_hash; the design's site_version field.
    site_version: str = ""
    # 1 for a first inspection of a URL; parent's pass + 1 for a refinement or rescan.
    inspection_pass: int = 1
    screenshot_path: Optional[str] = None  # relative to the data folder
    screenshot_width: int = 0
    screenshot_height: int = 0
    viewport_width: int = 0
    viewport_height: int = 0
    page_copy_path: Optional[str] = None  # stored HTML copy of the page, relative to the data folder
    # Milliseconds spent in the browser: from launch to the end of capture. Kept apart from model time.
    browser_ms: Optional[float] = None
    element_count: int = 0
    elements: list[ElementFinding] = Field(default_factory=list)
    quarantined: list[QuarantinedText] = Field(default_factory=list)
    # Lines only the classifier flagged, in advisory mode; shown to the tester, not withheld.
    classifier_flags: list[ClassifierFlag] = Field(default_factory=list)
    remote_screen_grant: Optional[RemoteScreenGrant] = None
    # How the injection guard ran; None in inspections stored before the classifier was added.
    injection_guard: Optional[InjectionGuardReport] = None
    a11y_issues: list[A11yIssue] = Field(default_factory=list)
    browser: BrowserInfo = Field(default_factory=BrowserInfo)
    parent_inspection_id: Optional[str] = None
    approved_origin: str = ""
    blocked_or_external: list[str] = Field(default_factory=list)


class InspectionSummary(BaseModel):
    inspection_id: str
    url: str
    title: str
    started_at: str
    status: Literal["running", "done", "failed"]
    element_count: int
    site_version: str = ""
    inspection_pass: int = 1
    parent_inspection_id: Optional[str] = None


LIVE_MAP_SECONDS = 120


class InspectionJob(BaseModel):
    inspection_id: str
    url: str
    scope: Scope = Field(default_factory=Scope)
    headed: bool = True
    live_map: bool = False
    # Internal path set by services for a live child. This is never a browser form or API parameter.
    live_asset_cache_dir: str = ""
    live_load_site_resources: bool = False
    approved_origin: str
    artifacts_dir: str
    timeout_s: int = 90
    parent_inspection_id: Optional[str] = None
    inspection_pass: int = 1
    classifier_mode: Optional[GuardMode] = None


class Clarification(BaseModel):
    """One question the model asked and the tester's typed answer to it."""

    call_id: str
    # The question's index in that call's ModelSuggestion.clarifying_questions.
    index: int
    question: str
    answer: str
    answered_at: str = ""
    goal: Optional[str] = Field(default=None, exclude_if=lambda value: value is None)


class TesterSession(BaseModel):
    inspection_id: str
    goal: str = ""
    # The tester ticks "my goal is not clear yet": the next model call asks questions instead of
    # proposing next actions.
    goal_unclear: bool = False
    selected_element_ids: list[str] = Field(default_factory=list)
    # The tester's answer to each model assumption, keyed "<call_id>#<assumption index>".
    assumption_answers: dict[str, Literal["confirmed", "rejected"]] = Field(default_factory=dict)
    # The tester's answers to the model's clarifying questions, oldest first.
    clarifications: list[Clarification] = Field(default_factory=list)
    updated_at: str = ""


class Observation(BaseModel):
    element_id: str
    text: str


class Assumption(BaseModel):
    """A guess the model makes that the page does not show, for example a business rule."""

    text: str
    element_ids: list[str] = Field(default_factory=list)
    # A yes-or-no question the tester can answer with one click.
    question: str = ""


class NextAction(BaseModel):
    action: str
    element_ids: list[str] = Field(default_factory=list)
    # The Playwright locator expression the model proposes for this action, if any. The grounding
    # check accepts it only when it equals one of the observed locators of the named element.
    locator: Optional[str] = None
    rationale: str = ""


class ModelSuggestion(BaseModel):
    summary: str
    observations: list[Observation] = Field(default_factory=list)
    assumptions: list[Assumption] = Field(default_factory=list)
    next_actions: list[NextAction] = Field(default_factory=list)
    clarifying_questions: list[str] = Field(default_factory=list)


class GroundingCheck(BaseModel):
    valid: bool
    # Element ids the model named that the inspection never observed.
    unknown_ids: list[str] = Field(default_factory=list)
    # Element ids that were observed but not selected by the tester (a warning, not a block).
    unselected_ids: list[str] = Field(default_factory=list)
    # Locator expressions the model proposed that match no observed locator of the named element.
    unknown_locators: list[str] = Field(default_factory=list)
    # Parts of the answer that are blocked, as paths such as "observations[1]" or "next_actions[0]".
    blocked: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    # One entry per next action, in order (entry i is next_actions[i]): how many elements its locator
    # matched when the page was inspected, or None when no locator was checked (the step has no
    # locator, names no observed element, or proposes a locator the inspection never recorded).
    locator_match_counts: list[Optional[int]] = Field(default_factory=list)


# What a model call was for: "suggest" (the Phase 1 suggestions), "screen" (the model screen,
# wta/llm/screening.py) or one of the Phase 2 calls that write a test plan, revise it, or write test code.
CallPurpose = Literal["suggest", "screen", "case_plan", "case_plan_revision", "codegen"]


class CodegenFramingReceipt(BaseModel):
    """Metadata from one code generation evidence framing attempt, not a security decision."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    version: int = Field(default=1, ge=1, le=1)
    status: Literal["framed", "rejected"]
    encoded_bytes: Optional[int] = Field(ge=1)
    retry_diagnostic_count: int = Field(ge=0)

    @model_validator(mode="after")
    def check_status_bytes(self) -> CodegenFramingReceipt:
        """Only a successfully constructed frame has an encoded byte count."""
        if (self.status == "framed") != (self.encoded_bytes is not None):
            raise ValueError("Encoded bytes must be present only for a framed receipt.")
        return self


class RateLimitSnapshot(BaseModel):
    """Last provider-reported rate-window counters. Never an account billing balance."""

    observed_at: str
    remaining_requests: Optional[int] = Field(default=None, ge=0)
    remaining_tokens: Optional[int] = Field(default=None, ge=0)
    request_limit: Optional[int] = Field(default=None, ge=0)
    token_limit: Optional[int] = Field(default=None, ge=0)


class ModelCall(BaseModel):
    call_id: str
    inspection_id: str
    element_ids: list[str]
    goal: str
    # For proposals, the inspector goal before appending the tester's saved requirements.
    original_goal: Optional[str] = Field(default=None, exclude_if=lambda value: value is None)
    provider: str
    model: str  # the model id requested; the design's model_id
    model_version: Optional[str] = None  # the model version the provider reports in its response
    # Missing on historical rows. Zero is a measured local decision or a local-only answer.
    provider_attempts: Optional[int] = Field(default=None, ge=0, exclude_if=lambda value: value is None)
    provider_attempt_times: list[str] = Field(default_factory=list, exclude_if=lambda value: not value)
    rate_limit_snapshot: Optional[RateLimitSnapshot] = Field(default=None, exclude_if=lambda value: value is None)
    prompt_tokens: Optional[int] = None  # the design's input_tokens
    completion_tokens: Optional[int] = None  # the design's output_tokens
    thinking_tokens: Optional[int] = None
    total_tokens: Optional[int] = None
    token_source: Literal["provider", "estimate"] = "provider"
    # Input tokens counted (estimated) before sending, checked against the input-token ceiling.
    input_tokens_counted: Optional[int] = None
    latency_ms: Optional[float] = None  # the design's elapsed_ms; provider call only
    cached: bool = False  # true when this result was reused instead of a fresh call
    demo_replay: bool = False  # true when safe demo mode returned a recorded result
    created_at: str
    request_hash: str
    response: Optional[ModelSuggestion] = None
    raw_text: str = ""
    grounding: Optional[GroundingCheck] = None
    # Quarantine ids withheld from the prompt by the injection guard.
    withheld_quarantine_ids: list[str] = Field(default_factory=list)
    # Set when the call was refused before sending, naming the free allowance that was reached.
    refusal_reason: Optional[str] = None
    error: Optional[str] = None
    # "screen" for a model screen call (wta/llm/screening.py), which has no goal and no suggestion; a
    # Phase 2 purpose for a call that writes or revises a test plan or writes test code. Calls stored
    # before Phase 2 have "suggest" or "screen".
    purpose: CallPurpose = "suggest"
    screen_texts: Optional[int] = None  # page texts sent in a screen call
    screen_flagged: Optional[int] = None  # of those, how many the screen flagged
    # The parsed answer of a Phase 2 call as JSON (read it back with call_payload). None for suggest and
    # screen calls, whose answer is `response` or the inspection, and for a call that got no usable answer.
    payload: Optional[dict[str, Any]] = None
    subject_id: Optional[str] = None  # the plan_id or code_id a Phase 2 call worked on
    attempt: int = 0  # which try this was, for Phase 2 calls that may be repeated (code generation); else 0
    # Absent for older code generation calls; never infer it from a later reconstruction.
    framing_receipt: Optional[CodegenFramingReceipt] = None


def plan_question_applies(call: ModelCall, session: TesterSession) -> bool:
    """Require the same goal and selection before accepting answers on an old plan page."""
    goal = session.goal.strip()
    if not goal or call.purpose != "case_plan" or set(call.element_ids) != set(session.selected_element_ids):
        return False
    if call.original_goal is not None:
        return call.original_goal.strip() == goal
    # Older calls appended each saved Q&A after a blank line. A shorter multiline goal alone
    # must not grant access to a previous proposal.
    after = call.goal.removeprefix(goal + "\n\n")
    return call.goal == goal or (after != call.goal and any(
        after.startswith(c.question + " ") for c in session.clarifications if c.goal is None or c.goal == goal))


_PayloadModel = TypeVar("_PayloadModel", bound=BaseModel)


def call_payload(call: ModelCall, model: type[_PayloadModel]) -> Optional[_PayloadModel]:
    """A Phase 2 call's stored answer read into `model` (for example CasePlanAnswer).

    Returns None when the call has no payload. Raises pydantic.ValidationError when the payload does not
    fit `model`, so a caller never works with a half-read answer.
    """
    if call.payload is None:
        return None
    return model.model_validate(call.payload)


class Event(BaseModel):
    event_id: int
    inspection_id: Optional[str] = None
    kind: str  # inspection_started, inspection_done, inspection_failed, scope_refined, goal_set,
    # selection_changed, model_called, assumption_answered, rescan_compared, export_downloaded,
    # goal_unclear_set, clarification_answered
    detail: dict = Field(default_factory=dict)
    created_at: str


class ElementRef(BaseModel):
    element_id: str
    tag: str
    role: Optional[str] = None
    accessible_name: Optional[str] = None
    best_locator: Optional[str] = None  # expression


ChangeKind = Literal["renamed", "re_roled", "moved", "attributes", "state", "locator"]


class ElementChange(BaseModel):
    base: ElementRef
    other: ElementRef
    kinds: list[ChangeKind]
    details: list[str] = Field(default_factory=list)  # plain sentences, for example "name 'Sign in' became 'Log in'"
    # Whether the base inspection's best locator still matches exactly one element in the other one.
    best_locator_still_unique: Optional[bool] = None
    # How many elements of the other inspection that locator matches: 0 when it matches none of them, so a
    # test using it will now fail. None when it was not checked or the count was not recorded.
    best_locator_match_count: Optional[int] = None


class InspectionComparison(BaseModel):
    base_inspection_id: str
    other_inspection_id: str
    base_url: str
    other_url: str
    base_site_version: str = ""
    other_site_version: str = ""
    added: list[ElementRef] = Field(default_factory=list)
    removed: list[ElementRef] = Field(default_factory=list)
    changed: list[ElementChange] = Field(default_factory=list)
    unchanged_count: int = 0
    # Every matched base id maps to its rescan id, including unchanged elements that moved in capture order.
    element_pairs: dict[str, str] = Field(default_factory=dict)


class UsageLimits(BaseModel):
    """Locally configured budgets, with their optional source and verification date."""

    requests_per_minute: Optional[int] = Field(default=None, ge=0)
    tokens_per_minute: Optional[int] = Field(default=None, ge=0)
    requests_per_day: Optional[int] = Field(default=None, ge=0)
    tokens_per_day: Optional[int] = Field(default=None, ge=0)
    source: str = ""
    checked_on: Optional[str] = None


class SessionUsage(BaseModel):
    """Activity in this workspace for the selected model since launch or the last daily reset."""

    since: str
    requests: int
    tokens_counted: int
    inferred_requests: int
    estimated_totals: int
    missing_totals: int


class UsageSummary(BaseModel):
    provider: str = "gemini"
    as_of: Optional[str] = None
    session: Optional[SessionUsage] = Field(default=None, exclude_if=lambda value: value is None)
    model: str
    quota_day_start: str  # ISO 8601 UTC of the last daily reset
    next_reset_at: str  # ISO 8601 UTC
    seconds_to_reset: int
    requests_today: int = 0
    requests_last_minute: int = 0
    inferred_request_counts_today: int = 0
    inferred_request_counts_last_minute: int = 0
    input_tokens_last_minute: int = 0
    total_tokens_today: int = 0
    estimated_tokens_today: int = 0
    estimated_total_calls_today: int = 0
    unknown_total_calls_today: int = 0
    estimated_input_calls_today: int = 0
    unknown_input_calls_today: int = 0
    missing_output_calls_today: int = 0
    missing_thinking_calls_today: int = 0
    estimated_input_calls_last_minute: int = 0
    unknown_input_calls_last_minute: int = 0
    rate_limit_snapshot: Optional[RateLimitSnapshot] = None
    fresh_calls_today: int = 0
    reused_calls_today: int = 0
    refused_calls_today: int = 0
    phase2_calls_today: dict[str, dict[str, int]] = Field(default_factory=dict)
    input_tokens_today: int = 0
    output_tokens_today: int = 0
    # Thinking tokens are shown apart from output tokens; fresh calls only.
    thinking_tokens_today: int = 0
    limits: UsageLimits = Field(default_factory=UsageLimits)
    model_ms_avg: Optional[float] = None
    model_ms_last: Optional[float] = None
    browser_ms_avg: Optional[float] = None
    browser_ms_last: Optional[float] = None


# =============================================================================================
# Phase 2: test design, generated code, test runs, maintenance and versions.
# Progress lines of a test run reuse ProgressLine above.
# =============================================================================================

StepAction = Literal["goto", "fill", "click", "check", "uncheck", "select", "press"]
ExpectationKind = Literal[
    "visible",
    "hidden",
    "text",
    "contains_text",
    "value",
    "url",
    "title",
    "enabled",
    "disabled",
    "checked",
    "count",
    "page_text",
    "page_text_exact",
    "field_validity",
]
# Expectations about one observed element: they name it by element_id.
ELEMENT_KINDS = frozenset(
    {"visible", "hidden", "text", "contains_text", "value", "enabled", "disabled", "checked", "count", "field_validity"}
)
# Expectations about the whole page: their element_id must be None.
PAGE_TEXT_KINDS = frozenset({"page_text", "page_text_exact"})
PAGE_KINDS = PAGE_TEXT_KINDS | {"url", "title"}
# "observed": the page or a quoted requirement shows it; "assumption": a guess the tester must confirm.
ExpectationBasis = Literal["observed", "assumption"]
EvidenceSource = Literal["page", "requirement"]
VersionOrigin = Literal["model", "tester_edit", "feedback_revision", "repair", "restore"]
RunStatus = Literal["queued", "running", "done", "failed", "timed_out"]
TestOutcome = Literal["passed", "failed", "error"]
DriftStatus = Literal["unchanged", "locator_broken", "ambiguous", "removed"]
FailureClass = Literal["page_change", "application_change", "unknown"]

# A path on the site under test, such as "/login.html?next=%2F#form": one leading "/", then no backslash
# and no control character. Browsers read "//host" and "/\host" as another site and drop tabs and line
# breaks from an address, so those are refused too and a path can never point a run at another origin.
_SITE_PATH = re.compile(r"/(?![/\\])[^\\\x00-\x1f\x7f]*")
_ASCII_DIGITS = re.compile(r"[0-9]+")
_CASE_ID = re.compile(r"c[0-9]{2}")
# The path a generated file must have for its role, and how the rule reads in an error message. Only
# page modules ("_page" at the end) and test modules ("test_" at the start) are allowed: pytest loads a
# conftest.py by itself, and a file named like wta_base, the pages package or a library would replace it
# on the import path. No standard-library or installed module starts with "test_" or ends with "_page".
_CODE_PATH_OF_ROLE = {
    "page_object": (re.compile(r"pages/[a-z][a-z0-9_]*_page\.py"), "pages/<name>_page.py"),
    "spec": (re.compile(r"specs/test_[a-z0-9_]+\.py"), "specs/test_<name>.py"),
}
_ROLE_OF_FOLDER = {"pages": "page_object", "specs": "spec"}
# Step actions whose generated method takes no value.
_VALUELESS_ACTIONS = frozenset({"click", "check", "uncheck"})
# Expectations that check a state and compare no text: their expected value is "".
_STATE_KINDS = frozenset({"visible", "hidden", "enabled", "disabled"})


def _is_site_path(value: Optional[str]) -> bool:
    return value is not None and _SITE_PATH.fullmatch(value) is not None


def _filled(value: Optional[str]) -> bool:
    """True for text that holds more than white space."""
    return value is not None and value.strip() != ""


def _repeated(values: Iterable[str]) -> list[str]:
    """The values that appear more than once, sorted."""
    return sorted(value for value, count in Counter(values).items() if count > 1)


def _expected_problem(kind: str, expected: str) -> Optional[str]:
    """Why `expected` does not fit an expectation of this kind, or None when it fits."""
    if kind in _STATE_KINDS:
        if expected != "":
            return f'a {kind} expectation compares no text, so its expected value is "" (got {expected!r})'
    elif kind == "checked":
        if expected not in ("true", "false"):
            return f'a checked expectation expects "true" or "false" (got {expected!r})'
    elif kind == "field_validity":
        if expected not in ("valid", "invalid"):
            return 'a field_validity expectation expects "valid" or "invalid"'
    elif kind == "count":
        if not _ASCII_DIGITS.fullmatch(expected):
            return f'a count expectation expects a number written in digits, such as "3" (got {expected!r})'
    elif kind == "url":
        if not _is_site_path(expected):
            return f'a url expectation expects a path on the site starting with "/" (got {expected!r})'
    elif not _filled(expected):
        return f"a {kind} expectation needs the expected text"
    return None


class CaseStep(BaseModel):
    """One step of a test case, done on an observed element (or, for goto, on the page)."""

    action: StepAction
    element_id: Optional[str] = None  # None only for goto
    value: Optional[str] = None  # fill/select/press text; goto = path starting "/"; None for click/check/uncheck

    @model_validator(mode="after")
    def _check_step(self) -> CaseStep:
        if self.action == "goto":
            if self.element_id is not None:
                raise ValueError("a goto step opens a page and takes no element_id")
            if not _is_site_path(self.value):
                raise ValueError(
                    f'a goto step needs a path on the site starting with "/", such as "/login.html" '
                    f"(got {self.value!r})"
                )
            return self
        if not _filled(self.element_id):
            raise ValueError(f"a {self.action} step needs the element_id of the element it acts on")
        if self.action in _VALUELESS_ACTIONS and self.value is not None:
            # Its generated method takes no value, so the code could never show one.
            raise ValueError(f"a {self.action} step takes no value (got {self.value!r})")
        if self.action == "fill" and self.value is None:
            raise ValueError("a fill step needs a value (it may be empty, to clear the field)")
        if self.action in ("select", "press") and not self.value:
            raise ValueError(f"a {self.action} step needs a non-empty value")
        return self


class ExpectedResult(BaseModel):
    """What a test case checks after its steps, and the evidence or tester question behind it."""

    kind: ExpectationKind
    element_id: Optional[str] = None
    # "" for visible/hidden/enabled/disabled; "true"/"false" checked; digits count; path url
    expected: str = ""
    basis: ExpectationBasis
    source: Optional[EvidenceSource] = None  # required when observed
    evidence: str = ""  # observed property or quoted requirement sentence
    question: Optional[str] = None  # required when assumption (yes/no)
    answer: Optional[Literal["confirmed", "rejected"]] = None

    @model_validator(mode="after")
    def _check_result(self) -> ExpectedResult:
        if self.kind in PAGE_KINDS:
            if self.element_id is not None:
                raise ValueError(f"a {self.kind} expectation is about the whole page and takes no element_id")
        elif not _filled(self.element_id):
            raise ValueError(f"a {self.kind} expectation needs the element_id of the element it checks")
        if self.basis == "observed" and self.source is None:
            raise ValueError('an observed expectation needs a source: "page" or "requirement"')
        if self.basis == "assumption" and not _filled(self.question):
            raise ValueError("an assumption needs a yes-or-no question for the tester")
        problem = _expected_problem(self.kind, self.expected)
        if problem:
            raise ValueError(problem)
        return self


class TestCase(BaseModel):
    """One test case of a plan: named steps and the results they must lead to."""

    __test__: ClassVar[bool] = False  # so pytest never collects it from test modules that import it

    case_id: str  # "c01".., stable across versions
    name: str
    intent: str
    steps: list[CaseStep] = Field(min_length=1)
    expected_results: list[ExpectedResult] = Field(min_length=1)
    status: Literal["active", "struck"] = "active"
    struck_reason: str = ""
    grounding_notes: list[str] = Field(default_factory=list)  # non-empty blocks approval

    @field_validator("case_id")
    @classmethod
    def _check_case_id(cls, value: str) -> str:
        if not _CASE_ID.fullmatch(value):
            raise ValueError(f'a case id is "c" and two digits, such as "c01" (got {value!r})')
        return value

    @model_validator(mode="after")
    def _check_struck(self) -> TestCase:
        if self.status == "struck" and not _filled(self.struck_reason):
            raise ValueError("a struck case needs a struck_reason")
        return self


def _unique_case_ids(cases: list[TestCase]) -> list[TestCase]:
    """`cases` unchanged, or an error when two of them share a case_id. Routes, spec test names, feedback
    and the intent check all find a case by its id, so an id names one case."""
    repeated = _repeated(case.case_id for case in cases)
    if repeated:
        raise ValueError(f"each case_id appears once; repeated: {', '.join(repeated)}")
    return cases


class CasePlan(BaseModel):
    """The test cases written for one inspected page and the tester's goal."""

    plan_id: str  # "plan_<UTC ts>_<4hex>"
    inspection_id: str
    goal: str
    cases: list[TestCase]
    clarifying_questions: list[str] = Field(default_factory=list)
    _proposal_element_ids: tuple[str, ...] | None = PrivateAttr(default=None)

    @field_validator("cases")
    @classmethod
    def _check_cases(cls, cases: list[TestCase]) -> list[TestCase]:
        return _unique_case_ids(cases)


class PlanGrounding(BaseModel):
    """Whether a plan names only observed, selected and uniquely located elements."""

    valid: bool
    unknown_ids: list[str] = Field(default_factory=list)
    unselected_ids: list[str] = Field(default_factory=list)
    not_unique: list[str] = Field(default_factory=list)  # "c01.steps[2]"
    not_meaningful: list[str] = Field(default_factory=list)  # case_ids whose results only restate their own steps
    notes: list[str] = Field(default_factory=list)


class PlanApproval(BaseModel):
    """The tester's (or an approved repair's) approval of one exact plan version."""

    approval_id: str
    plan_id: str
    version: int
    content_hash: str
    basis: Literal["tester", "repair"]
    report_id: Optional[str] = None
    approved_at: str


class CodeFile(BaseModel):
    """One generated file: a page object in pages/ or a spec in specs/."""

    path: str  # page_object ^pages/[a-z][a-z0-9_]*_page\.py$; spec ^specs/test_[a-z0-9_]+\.py$
    role: Literal["page_object", "spec"]
    text: str  # stored with LF line endings

    @field_validator("text")
    @classmethod
    def _use_lf_line_endings(cls, text: str) -> str:
        # So the content hash and the differences between versions never depend on line endings.
        return text.replace("\r\n", "\n").replace("\r", "\n")

    @model_validator(mode="after")
    def _check_path(self) -> CodeFile:
        folder = self.path.split("/", 1)[0]
        if folder in _ROLE_OF_FOLDER and self.role != _ROLE_OF_FOLDER[folder]:
            raise ValueError(f"a file in {folder}/ has role {_ROLE_OF_FOLDER[folder]!r}, not {self.role!r}")
        pattern, rule = _CODE_PATH_OF_ROLE[self.role]
        if not pattern.fullmatch(self.path):
            raise ValueError(
                f"the path of a {self.role} file is {rule}, the name in lower-case letters, digits and "
                f"underscores (got {self.path!r})"
            )
        return self


class CodeBundle(BaseModel):
    """The generated files that implement one plan version."""

    code_id: str
    plan_id: str
    plan_version: int
    inspection_id: str
    files: list[CodeFile]

    @model_validator(mode="after")
    def _check_unique_paths(self) -> CodeBundle:
        repeated = _repeated(item.path for item in self.files)
        if repeated:
            raise ValueError(f"each file path appears once; repeated: {', '.join(repeated)}")
        return self


class ArtifactVersion(BaseModel):
    """One stored version of a plan or of its code. Versions are only ever added, never changed."""

    subject_id: str
    kind: Literal["plan", "code"]
    version: int
    parent_version: Optional[int]
    origin: VersionOrigin
    inspection_id: str
    created_at: str
    content_hash: str
    content: dict  # CasePlan or CodeBundle JSON
    call_id: Optional[str] = None
    note: str = ""
    restored_from: Optional[int] = None


class VersionDiff(BaseModel):
    """A unified text difference between two versions of the same plan or code."""

    subject_id: str
    from_version: int
    to_version: int
    unified: str
    added: int
    removed: int


class CheckIssue(BaseModel):
    """One problem the pre-run check found in generated code."""

    # syntax, forbidden_import, forbidden_call, not_allowed_method, not_allowed_kwarg, unobserved_locator,
    # not_unique, raw_locator_in_spec, shape, weakened, secret, unused_member
    rule: str
    severity: Literal["error", "warning"] = "error"
    path: str
    line: int
    message: str


class PreRunReport(BaseModel):
    """The result of reading generated code before any run (it is parsed, never executed)."""

    ok: bool
    issues: list[CheckIssue]
    content_hash: str
    case_members: dict[str, list[str]] = Field(default_factory=dict)  # case_id -> page-object members used


class ExtractedStep(BaseModel):
    """A step read back from a generated spec."""

    case_id: str
    action: StepAction
    member: Optional[str]
    element_id: Optional[str]
    value: Optional[str]
    line: int


class ExtractedAssertion(BaseModel):
    """An assertion read back from a generated spec."""

    case_id: str
    kind: ExpectationKind
    member: Optional[str]
    element_id: Optional[str]
    expected: str
    timeout_ms: Optional[int] = None
    path: str
    line: int


class IntentIssue(BaseModel):
    """A place where the generated code does not do what the approved plan says."""

    case_id: str
    problem: Literal["missing", "extra", "changed", "weakened", "moved", "steps_changed", "missing_case"]
    expected: Optional[ExpectedResult] = None
    found: Optional[ExtractedAssertion] = None
    message: str


class IntentReport(BaseModel):
    """Whether the generated code keeps every step and expected result of the approved plan."""

    ok: bool
    issues: list[IntentIssue]
    matched: int


class CodeCheck(BaseModel):
    """Both checks of one code version: the pre-run check and the intent check."""

    code_id: str
    version: int
    content_hash: str
    prerun: PreRunReport
    intent: IntentReport
    ok: bool


class CasePlanAnswer(BaseModel):
    """The model's answer to a request for a test plan."""

    summary: str
    cases: list[TestCase]
    clarifying_questions: list[str] = Field(default_factory=list)

    @field_validator("cases")
    @classmethod
    def _check_cases(cls, cases: list[TestCase]) -> list[TestCase]:
        return _unique_case_ids(cases)


class CasePlanRevisionAnswer(BaseModel):
    """The model's answer to a request to revise cases after tester feedback."""

    summary: str
    revised_cases: list[TestCase]

    @field_validator("revised_cases")
    @classmethod
    def _check_cases(cls, cases: list[TestCase]) -> list[TestCase]:
        return _unique_case_ids(cases)


class CodegenAnswer(BaseModel):
    """The model's answer to a request for test code."""

    summary: str
    files: list[CodeFile]


class RunApproval(BaseModel):
    """The tester's decision on running one exact code version against one origin."""

    approval_id: str
    code_id: str
    code_version: int
    content_hash: str
    decision: Literal["approved", "refused"]
    reason: str = ""
    target_origin: str = ""
    spec_paths: list[str] = Field(default_factory=list)
    case_ids: list[str] = Field(default_factory=list)
    feedback_case_ids: list[str] = Field(default_factory=list)
    headed: bool = True
    decided_at: str


class TestRunJob(BaseModel):
    """What the test worker process needs to run the approved specs."""

    __test__: ClassVar[bool] = False  # so pytest never collects it from test modules that import it

    run_id: str
    run_dir: str
    base_url: str
    approved_origin: str
    node_ids: list[str]
    form_feedback: dict[str, list[str]] = Field(default_factory=dict)
    headed: bool = True
    timeout_s: int


class TestResult(BaseModel):
    """The result of one test in a run."""

    __test__: ClassVar[bool] = False  # so pytest never collects it from test modules that import it

    run_id: str
    nodeid: str
    case_id: Optional[str]
    spec_path: str
    outcome: TestOutcome
    duration_ms: int
    message: str = ""
    expected: Optional[str] = None
    actual: Optional[str] = None
    failing_line: Optional[int] = None
    failing_source: str = ""
    screenshot_paths: list[str] = Field(default_factory=list)  # relative to data folder
    browser_events: list[Literal["click", "invalid", "submit"]] = Field(default_factory=list,
                                                                       exclude_if=lambda events: not events)
    trace_path: Optional[str] = None

    @staticmethod
    def _display_value(value: Optional[str]) -> str:
        if value is None:
            return "Not recorded"
        return value or '"" (empty string)'

    @property
    def display_expected(self) -> str:
        # Older snapshots serialized a negated empty literal as "not ". Verify the
        # original runner message before distinguishing it from a literal "not ".
        if self.expected == "not " and re.match(
            r"^(?:AssertionError: )?[A-Z][A-Za-z ]*? expected not to [^\n']* ''(?:\n|$)", self.message
        ):
            return "not an empty string"
        return self._display_value(self.expected)

    @property
    def display_actual(self) -> str:
        return self._display_value(self.actual)


class TestRun(BaseModel):
    """One approved run of generated tests, from queued to finished."""

    __test__: ClassVar[bool] = False  # so pytest never collects it from test modules that import it

    run_id: str  # "run_<UTC ts>_<4hex>"
    approval_id: str
    code_id: str
    code_version: int
    plan_id: str
    plan_version: int
    inspection_id: str
    target_origin: str
    headed: bool
    case_ids: list[str]
    status: RunStatus
    created_at: str
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    browser_ms: Optional[int] = None
    passed: int = 0
    failed: int = 0
    errors: int = 0
    error: Optional[str] = None
    log_path: Optional[str] = None


class TestRunOutcome(BaseModel):
    """What the test worker reports back when a run ends."""

    __test__: ClassVar[bool] = False  # so pytest never collects it from test modules that import it

    status: RunStatus
    results: list[TestResult]
    browser_ms: int
    error: Optional[str] = None


class CaseFeedback(BaseModel):
    """The tester's verdict on one case after a run."""

    feedback_id: str
    run_id: str
    case_id: str
    verdict: Literal["accept", "revise"]
    note: str = ""
    created_at: str


class RepairCandidate(BaseModel):
    """An element on the new page that may be the one a broken locator used to find."""

    element_id: str
    locator: str
    match_count: int
    unique: bool
    score: float
    matched: list[str]
    changed: list[str]  # "accessible_name: 'Log in' -> 'Continue'"


class DriftEntry(BaseModel):
    """How one page-object member fares on the new inspection of the page."""

    member: str
    case_ids: list[str]
    old_element_id: str
    old_locator: str
    status: DriftStatus
    candidates: list[RepairCandidate] = Field(default_factory=list)
    old_locator_match_count: Optional[int] = None
    evidence: list[str] = Field(default_factory=list)


class DriftReport(BaseModel):
    """What changed for one code version between its inspection and a new inspection of the page."""

    report_id: str
    code_id: str
    code_version: int
    base_inspection_id: str
    new_inspection_id: str
    entries: list[DriftEntry]
    case_classes: dict[str, FailureClass] = Field(default_factory=dict)
    # Recorded at comparison time. Historical reports may have no run attribution.
    source_run_id: Optional[str] = Field(default=None, exclude_if=lambda value: value is None)
    created_at: str


class RepairProposal(BaseModel):
    """A proposed new locator for one drifted member, with its intent check."""

    proposal_id: str
    report_id: str
    member: str
    attempt: int  # 1..2
    old_element_id: str
    new_element_id: str
    old_locator: str
    new_locator: str
    intent: IntentReport
    created_at: str


class RepairDecision(BaseModel):
    """The tester's decision on a repair, or the record that a member could not be repaired."""

    decision_id: str
    report_id: str
    member: str
    proposal_id: Optional[str]
    decision: Literal["approved", "refused", "unrepairable"]
    reason: str = ""
    decided_at: str


class RepairApplyResult(BaseModel):
    """The new plan and code versions an approved repair produced, and their check."""

    plan_version: int
    code_version: int
    check: CodeCheck
    affected_case_ids: list[str]


class PlanResult(BaseModel):
    """What asking the model for a plan produced: the call and, when it gave a usable plan, the version."""

    call: ModelCall
    plan_id: Optional[str]
    version: Optional[int]
    grounding: Optional[PlanGrounding]
    notice: str = ""


class CodegenResult(BaseModel):
    """What generating code produced: every call made, the stored version and its check."""

    code_id: Optional[str]
    version: Optional[int]
    calls: list[ModelCall]
    check: Optional[CodeCheck]
    needs_tester: bool


class TimingSummary(BaseModel):
    """Model and browser time and token counts for one inspected page, shown on the timing panel."""

    inspection_id: str
    page_url: str
    fresh_calls: int
    reused_calls: int
    estimated_calls: int
    model_ms_avg_session: Optional[int]
    model_ms_avg_page: Optional[int]
    prompt_tokens: int
    completion_tokens: int
    thinking_tokens: int
    inspection_browser_ms: Optional[int]
    test_run_ms_avg: Optional[int]
