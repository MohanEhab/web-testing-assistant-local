"""Display helpers for the web pages.

These are small, pure functions: they take the shared models from `wta.models` and return what a
template needs (text labels, percentages, filtered lists). Keeping them here, instead of inside the
templates, means each rule can be unit tested and explained on its own.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from math import ceil, isfinite
from typing import Iterable, Optional

from wta.models import (
    BoundingBox,
    ElementFinding,
    GroundingCheck,
    InjectionGuardReport,
    Inspection,
    ModelCall,
    ProgressLine,
    UsageSummary,
)

# --------------------------------------------------------------------------------------------
# Formatting
# --------------------------------------------------------------------------------------------


def parse_time(value: Optional[str]) -> Optional[datetime]:
    """Read an ISO 8601 time; a time without a zone is taken as UTC. Returns None if unreadable."""
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def format_time(value: Optional[str], with_date: bool = True) -> str:
    """'12 Nov 2026, 12:31:05 UTC', or only '12:31:05' when with_date is False."""
    moment = parse_time(value)
    if moment is None:
        return value or ""
    if not with_date:
        return moment.strftime("%H:%M:%S")
    return f"{moment.day} {moment.strftime('%b %Y, %H:%M:%S')} UTC"


def format_ms(ms: Optional[float]) -> str:
    """Milliseconds as '812 ms', or seconds with two decimals from one second up."""
    if ms is None:
        return "not recorded"
    if ms < 1000:
        return f"{ms:.0f} ms"
    return f"{ms / 1000:.2f} s"


def format_count(value: Optional[int]) -> str:
    """A token count with thousands separators; a missing count is shown as missing, never as 0."""
    if value is None:
        return "not reported"
    return f"{value:,}"


def format_countdown(seconds: int) -> str:
    if seconds < 60:
        return "under a minute"
    hours, rest = divmod(int(seconds), 3600)
    minutes = rest // 60
    return f"{hours} h {minutes} min" if hours else f"{minutes} min"


def breaks_text(would_break_if: str) -> str:
    """Make 'would break if ...' read as a sentence, whether or not the text already starts so."""
    text = would_break_if.strip()
    if not text:
        return ""
    if text.lower().startswith("would break if"):
        text = text[len("would break if"):].strip()
    return f"Would break if {text}"


def score_level(score: int) -> str:
    """good (80 and up), fair (40 to 79) or poor (under 40); shown beside the number, never instead of it."""
    if score >= 80:
        return "good"
    if score >= 40:
        return "fair"
    return "poor"


# --------------------------------------------------------------------------------------------
# Elements, filters and the visual element map
# --------------------------------------------------------------------------------------------


def element_type(element: ElementFinding) -> str:
    """The ARIA role when there is one, else the tag name."""
    return element.role or element.tag


def element_label(element: ElementFinding) -> str:
    return element.accessible_name or element.text or f"<{element.tag}> without a name"


def _bare(text: Optional[str]) -> str:
    """Text reduced for comparison: no outer spaces, quotes or full stop, one space between words, any case."""
    reduced = (text or "").strip(" \t\r\n.\"'\u201c\u201d\u2018\u2019")
    return " ".join(reduced.split()).casefold()


def observation_text(text: str, element: Optional[ElementFinding]) -> str:
    """An observation as the answer panel shows it (rehearsal 2, F3).

    The model sometimes writes only an element's name ("Home"), which reads like a label rather than
    something seen. Such an observation is shown as what the element is, for example 'A link named "Home".',
    with the text it shows when that differs from its name. Any other observation is shown as written.
    """
    bare = _bare(text)
    if element is None or not bare or bare not in {_bare(element.accessible_name), _bare(element.text)}:
        return text
    kind = element.role or f"<{element.tag}> element"
    article = "An" if kind.lstrip("<")[:1].lower() in "aeiou" else "A"
    name = " ".join((element.accessible_name or "").split())
    shown = " ".join((element.text or "").split())
    if not name:
        return f'{article} {kind} that shows "{shown}".'
    if shown and _bare(shown) != _bare(name):
        return f'{article} {kind} named "{name}" that shows "{shown}".'
    return f'{article} {kind} named "{name}".'


def filter_options(inspection: Inspection) -> dict[str, list[str]]:
    """The element types and regions present in this inspection, for the filter drop-downs."""
    return {
        "types": sorted({element_type(e) for e in inspection.elements}),
        "regions": sorted({e.region for e in inspection.elements if e.region}),
    }


def filter_elements(
    elements: Iterable[ElementFinding],
    type_: str = "",
    region: str = "",
    visibility: str = "",
) -> list[ElementFinding]:
    """Keep the elements that match every filter that is set. An empty filter keeps everything."""
    kept = []
    for element in elements:
        if type_ and element_type(element) != type_:
            continue
        if region and element.region != region:
            continue
        if visibility == "visible" and not element.visible:
            continue
        if visibility == "hidden" and element.visible:
            continue
        kept.append(element)
    return kept


def box_position(bbox: Optional[BoundingBox], width: int, height: int) -> Optional[dict[str, str]]:
    """Place an element's box on the screenshot as percentages of the screenshot's size.

    Percentages keep the box on the element however wide the picture is drawn. The part of the box
    outside the screenshot is cut off; a box with nothing left (or no box, or no screenshot size)
    gives None, so no box is drawn."""
    if bbox is None or width <= 0 or height <= 0:
        return None
    if not all(isfinite(value) for value in (bbox.x, bbox.y, bbox.width, bbox.height)):
        return None
    left, top = max(bbox.x, 0.0), max(bbox.y, 0.0)
    right, bottom = min(bbox.x + bbox.width, float(width)), min(bbox.y + bbox.height, float(height))
    if right <= left or bottom <= top:
        return None
    return {
        "left": f"{left / width * 100:.3f}",
        "top": f"{top / height * 100:.3f}",
        "width": f"{(right - left) / width * 100:.3f}",
        "height": f"{(bottom - top) / height * 100:.3f}",
    }


@dataclass
class MapBox:
    element_id: str
    number: int
    label: str
    position: dict[str, str]
    selected: bool = False
    flagged: bool = False  # the element has warnings or accessibility issues
    hidden: bool = False


def map_dimensions(inspection: Inspection) -> tuple[int, int]:
    """Use screenshot dimensions when available or the captured viewport and control bounds."""
    if inspection.screenshot_path and inspection.screenshot_width > 0 and inspection.screenshot_height > 0:
        return inspection.screenshot_width, inspection.screenshot_height
    width = max(inspection.viewport_width, 1)
    height = max(inspection.viewport_height, 1)
    for element in inspection.elements:
        bbox = element.bbox
        if not element.visible or bbox is None or bbox.width <= 0 or bbox.height <= 0:
            continue
        right, bottom = bbox.x + bbox.width, bbox.y + bbox.height
        if isfinite(right) and isfinite(bottom):
            width = max(width, ceil(right))
            height = max(height, ceil(bottom))
    return width, height


def map_boxes(inspection: Inspection, selected: Iterable[str] = ()) -> list[MapBox]:
    """One numbered box per element that has a usable position on the map."""
    width, height = map_dimensions(inspection)
    chosen = set(selected)
    with_issues = {issue.element_id for issue in inspection.a11y_issues if issue.element_id}
    boxes = []
    for element in inspection.elements:
        position = box_position(element.bbox, width, height)
        if position is None:
            continue
        boxes.append(MapBox(
            element_id=element.element_id,
            number=element.index,
            label=element_label(element),
            position=position,
            selected=element.element_id in chosen,
            flagged=bool(element.warnings) or element.element_id in with_issues,
            hidden=not element.visible,
        ))
    return boxes


# --------------------------------------------------------------------------------------------
# Inspection progress
# --------------------------------------------------------------------------------------------

PROGRESS_STEPS = [
    ("launching", "Start the browser"),
    ("navigating", "Open the page"),
    ("capturing", "Find interactive elements"),
    ("locators", "Rank candidate locators"),
    ("checks", "Run the injection and accessibility checks"),
    ("screenshot", "Take a full-page screenshot"),
    ("saving", "Save the results"),
    ("screening", "Screen page text with the model"),
]


@dataclass
class Step:
    step: str
    label: str
    state: str  # done, current, failed or todo


def progress_context(inspection: Inspection, lines: list[ProgressLine]) -> dict:
    """Build the shared progress panel for inspections, polling and maintenance rescans."""
    latest = lines[-1] if lines else None
    return {
        "inspection": inspection,
        "lines": lines,
        "steps": progress_steps(lines, inspection.status, live_map=inspection.live_map_requested),
        "map_open": bool(inspection.live_map_requested and inspection.status == "running" and latest
                         and latest.step == "showing" and latest.message.startswith("Live map open")),
        "latest": latest,
    }


def progress_steps(lines: list[ProgressLine], status: str, *, live_map: bool = False) -> list[Step]:
    """Turn the progress lines into a fixed checklist: steps before the latest one are done."""
    stages = list(PROGRESS_STEPS)
    if live_map:
        stages.insert(stages.index(("saving", "Save the results")), ("showing", "Use the live map in Chromium"))
        if any(line.step == "preparing" for line in lines):
            stages.insert(0, ("preparing", "Prepare site display resources"))
    order = [name for name, _ in stages]
    reached = [line.step for line in lines if line.step in order]
    latest = order.index(reached[-1]) if reached else -1
    steps = []
    for position, (name, label) in enumerate(stages):
        if status == "done" or position < latest:
            state = "done"
        elif position == latest:
            state = "failed" if status == "failed" else "current"
        else:
            state = "todo"
        steps.append(Step(step=name, label=label, state=state))
    return steps


# --------------------------------------------------------------------------------------------
# Model calls
# --------------------------------------------------------------------------------------------

# How wta/services.py begins the error of a call the model layer crashed on (wta/llm/quota.py has the same).
MODEL_LAYER_FAILED = "the model layer failed"


# Plain names for the Phase 2 calls, which write or revise a test plan or write test code. The calls
# tables show the name, so a tester sees what each call made, followed by how the call went.
PHASE2_CALL_NAMES = {"case_plan": "Test plan", "case_plan_revision": "Plan revision", "codegen": "Generated code"}


@dataclass
class CallStatus:
    kind: str  # fresh, reused, replayed, refused, unavailable, screen or problem
    short: str  # a short label for tables
    label: str  # the label shown on the banner


def call_status(call: ModelCall) -> CallStatus:
    """Say plainly what kind of result a model call is. A Phase 2 call keeps the same kind and says what
    it made first, for example "Test plan, reused"."""
    status = _plain_status(call)
    name = PHASE2_CALL_NAMES.get(call.purpose)
    if name is None:
        return status
    short = name if status.kind == "fresh" else f"{name}, {status.short.lower()}"
    return CallStatus(status.kind, short, f"{name}, {status.label[0].lower()}{status.label[1:]}")


def _plain_status(call: ModelCall) -> CallStatus:
    """The kind of result a call is, without its purpose's name. The order matters: a refused call was
    never sent, a replayed call is also cached, and only a call with none of these flags is fresh."""
    if call.refusal_reason:
        return CallStatus("refused", "Refused", f"Refused: {call.refusal_reason}")
    if call.purpose == "screen":
        # The injection guard's model screen: it checks page text and never answers the tester's goal.
        if call.error:
            return CallStatus("problem", "Screen", f"Model screen: {call.error}")
        return CallStatus(
            "screen", "Screen", f"Model screen: {call.screen_texts} page texts checked, {call.screen_flagged} flagged"
        )
    if call.demo_replay:
        return CallStatus("replayed", "Replayed", "Model not available, showing a reused result")
    if call.cached:
        return CallStatus("reused", "Reused", "Reused, not a fresh call")
    if call.error and "not available" in call.error.lower():
        return CallStatus("unavailable", "Not available", "Model not available")
    if call.error and not call.request_hash and not call.error.startswith(MODEL_LAYER_FAILED):
        # Turned back before the prompt was built (origin not allowed, nothing selected): the same calls
        # wta/llm/quota.py stopped_before_sending counts as refused before sending.
        return CallStatus("refused", "Not sent", "Not sent")
    if call.error:
        return CallStatus("problem", "Failed", "The call did not complete")
    return CallStatus("fresh", "Fresh", "Fresh call")


def as_sentence(text: str) -> str:
    """A reason written as a fragment, shown as a sentence: a capital first letter and a full stop."""
    text = text.strip()
    if not text:
        return text
    text = text[0].upper() + text[1:]
    return text if text.endswith((".", "!", "?")) else f"{text}."


_PART_PATH = re.compile(r"^(observations|assumptions|next_actions)\[(\d+)\]$")

# The same pattern as wta.llm.grounding.ELEMENT_ID_IN_TEXT, kept here because the UI never imports the
# model layer.
ELEMENT_ID_IN_TEXT = re.compile(r"\be\d{3,}\b")


def blocked_reasons(call: ModelCall) -> dict[str, list[str]]:
    """For each part of the answer the grounding check blocked, say why in plain words.

    The keys are the part paths the check reports, for example "observations[1]"."""
    check = call.grounding
    if check is None or not check.blocked:
        return {}
    unknown_locators = {text.strip() for text in check.unknown_locators}
    reasons: dict[str, list[str]] = {}
    for path in check.blocked:
        found = []
        if path == "summary" and call.response is not None:
            # The check blocks a summary that names an element id the inspection never observed.
            never_seen = [i for i in dict.fromkeys(ELEMENT_ID_IN_TEXT.findall(call.response.summary or ""))
                          if i in check.unknown_ids]
            if never_seen:
                found.append(f"names {', '.join(never_seen)}, which the inspection never observed")
        part = _answer_part(call, path)
        if part is not None:
            ids = [part.element_id] if hasattr(part, "element_id") else list(part.element_ids)
            never_seen = [i for i in ids if i in check.unknown_ids]
            unselected = [i for i in ids if i in check.unselected_ids]
            if path.startswith("next_actions[") and unselected:
                found.append(f"{', '.join(unselected)} was not selected. Review the selection and ask again")
            if never_seen:
                found.append(f"names {', '.join(never_seen)}, which the inspection never observed")
            locator = getattr(part, "locator", None)
            if locator and locator.strip() in unknown_locators:
                found.append(f"the locator {locator} is not one of the observed locators of "
                             f"{', '.join(ids) or 'the named element'}")
            elif locator and locator.strip() and len(ids) == 1:
                # The check blocks a one-element step whose locator was not unique. The count is
                # GroundingCheck.locator_match_counts[i] for next_actions[i]; a call stored before that
                # field existed has an empty list, and None means no locator was checked.
                count = _locator_match_count(check, path)
                if count == 0:
                    found.append(f"the locator {locator.strip()} matched no element when the page was "
                                 "inspected, so the step has nothing to act on")
                elif count is not None and count > 1:
                    found.append(f"the locator {locator.strip()} matched {count} elements, so the step "
                                 "cannot know which one to use")
        reasons[path] = found or ["blocked by the grounding check"]
    return reasons


def _locator_match_count(check: GroundingCheck, path: str) -> Optional[int]:
    """How many elements the locator of next_actions[i] matched, or None when the check has no count.
    Only next actions carry a locator, so `path` is always a "next_actions[i]" path here."""
    index = int(_PART_PATH.match(path).group(2))
    counts = check.locator_match_counts
    return counts[index] if index < len(counts) else None


def _answer_part(call: ModelCall, path: str):
    match = _PART_PATH.match(path)
    if call.response is None or match is None:
        return None
    parts = getattr(call.response, match.group(1))
    index = int(match.group(2))
    return parts[index] if index < len(parts) else None


# --------------------------------------------------------------------------------------------
# Local budgets and timings
# --------------------------------------------------------------------------------------------


@dataclass
class MeterBar:
    label: str
    used: int
    limit: Optional[int]
    percent: Optional[float] = None  # None when the limit is not known
    level: str = "ok"  # ok, warn (75% and up) or full (100%)
    remaining: Optional[int] = None
    approximate: bool = False
    unknown_calls: int = 0
    note: str = ""


@dataclass
class Meter:
    usage: UsageSummary
    bars: list[MeterBar] = field(default_factory=list)
    limits_copied: bool = False


def _bar(label: str, used: int, limit: Optional[int], *, approximate=False, unknown_calls=0, note="") -> MeterBar:
    bar = MeterBar(label, used, limit, approximate=approximate, unknown_calls=unknown_calls, note=note)
    if limit is not None and not unknown_calls:
        bar.remaining = max(0, limit - used)
        bar.percent = round(100 * used / limit, 1) if limit else None
        bar.level = "full" if used >= limit else "warn" if used >= limit * 0.75 else "ok"
    return bar


def _calls(count: int) -> str:
    return f"{count:,} {'call' if count == 1 else 'calls'}"


def _request_bar(label, used, limit, inferred):
    note = f"Attempts inferred for {_calls(inferred)}." if inferred else ""
    return _bar(label, used, limit, approximate=bool(inferred), note=note)


def build_meter(usage: UsageSummary) -> Meter:
    """Show the selected provider/model's locally recorded sends and tokens in each budget window."""
    limits = usage.limits
    daily_note = (f"{usage.estimated_tokens_today:,} estimated tokens from {_calls(usage.estimated_total_calls_today)}."
                  if usage.estimated_total_calls_today else "")
    minute_note = (f"Input estimated for {_calls(usage.estimated_input_calls_last_minute)}."
                   if usage.estimated_input_calls_last_minute else "")
    return Meter(
        usage=usage,
        bars=[
            _request_bar("Requests today", usage.requests_today, limits.requests_per_day, usage.inferred_request_counts_today),
            _bar("Total tokens today", usage.total_tokens_today, limits.tokens_per_day,
                 approximate=bool(usage.estimated_total_calls_today), unknown_calls=usage.unknown_total_calls_today, note=daily_note),
            _request_bar("Requests in the last 60 seconds", usage.requests_last_minute, limits.requests_per_minute,
                         usage.inferred_request_counts_last_minute),
            _bar("Input tokens in the last 60 seconds", usage.input_tokens_last_minute, limits.tokens_per_minute,
                 approximate=bool(usage.estimated_input_calls_last_minute), unknown_calls=usage.unknown_input_calls_last_minute,
                 note=minute_note),
        ],
        limits_copied=any(value is not None for value in (
            limits.requests_per_minute, limits.tokens_per_minute, limits.requests_per_day, limits.tokens_per_day)),
    )


# --------------------------------------------------------------------------------------------
# The event trail
# --------------------------------------------------------------------------------------------

EVENT_LABELS = {
    "inspection_started": "Inspection started",
    "inspection_done": "Inspection finished",
    "inspection_failed": "Inspection failed",
    "scope_refined": "Scope refined",
    "goal_set": "Goal set",
    "selection_changed": "Selection changed",
    "goal_unclear_set": "Goal clarity changed",
    "model_called": "Model asked",
    "assumption_answered": "Assumption answered",
    "clarification_answered": "Clarifying question answered",
    "rescan_compared": "Inspections compared",
    "export_downloaded": "Export downloaded",
}


def event_label(kind: str) -> str:
    return EVENT_LABELS.get(kind, kind.replace("_", " ").capitalize())


def event_details(detail: dict) -> list[tuple[str, str]]:
    """The event's detail as (name, text) pairs. Lists are joined with commas, and yes/no and empty
    values read as words ("yes", "no", "none") rather than as program values such as False."""
    def as_text(value) -> str:
        if isinstance(value, bool):
            return "yes" if value else "no"
        if value is None:
            return "none"
        if isinstance(value, (list, tuple)):
            return ", ".join(as_text(v) for v in value) or "none"
        return str(value)

    return [(key.replace("_", " "), as_text(value)) for key, value in detail.items()]


# The kinds of entry INSPECTOR writes to Inspection.blocked_or_external that are counted, by prefix,
# with the words for one and for several. Entries of an unknown kind are counted as "other note".
KEPT_ON_ORIGIN_KINDS = [
    ("blocked navigation: ", "navigation to other sites blocked", "navigations to other sites blocked"),
    ("external resource: ", "outside resource", "outside resources"),
    ("external link: ", "outside link", "outside links"),
]
# A "skipped: " entry is not counted: its own text says what was skipped, so it is shown as written.
SKIPPED_PREFIX = "skipped: "


def kept_on_origin(entries: list[str]) -> str:
    """Count the entries of Inspection.blocked_or_external per kind in plain words, then show each
    "skipped: " entry's own text, for example "2 navigations to other sites blocked, 3 outside
    resources; skipped 40 interactive elements after the first 300". Kinds with no entries are left
    out; an empty list gives an empty string."""
    counts = [0] * (len(KEPT_ON_ORIGIN_KINDS) + 1)
    skipped: list[str] = []
    for entry in entries:
        if entry.startswith(SKIPPED_PREFIX):
            skipped.append("skipped " + entry[len(SKIPPED_PREFIX):].strip())
            continue
        kind = next((i for i, (prefix, _, _) in enumerate(KEPT_ON_ORIGIN_KINDS) if entry.startswith(prefix)),
                    len(KEPT_ON_ORIGIN_KINDS))
        counts[kind] += 1
    words = [(one, several) for _, one, several in KEPT_ON_ORIGIN_KINDS] + [("other note", "other notes")]
    counted = ", ".join(f"{count} {one if count == 1 else several}"
                        for count, (one, several) in zip(counts, words) if count)
    return "; ".join(part for part in [counted, *skipped] if part)


# --------------------------------------------------------------------------------------------
# The injection guard (extra 6.1)
# --------------------------------------------------------------------------------------------

# The start of the reason the inspector adds when the classifier flagged a text (see
# wta/inspector/injection.py, classifier_reason). The UI shows the score on its own line, so the
# "Matched:" line lists only the word rules.
CLASSIFIER_REASON_PREFIX = "classifier: injection "
# The start of the rule the model screen records on a text it quarantined (wta/llm/service.py). The
# screen's reason has its own line, so it is left out of "Matched:" too.
SCREEN_REASON_PREFIX = "model screen"


def guard_checked_by(report: Optional[InjectionGuardReport]) -> str:
    """Which layers checked the page text, as shown to the tester.

    With the classifier on: "Checked by: word rules and classifier (<model>, threshold 0.5, <mode>)".
    With it off or not loaded: "Checked by: word rules; <the inspection's note>". The model screen, which
    runs after the inspection, has its own line (`screen_summary`). A record from
    before the mode setting (classifier_mode None) ran the classifier in what is now quarantine mode.
    """
    if report is None:
        return "Checked by: word rules"
    if not report.classifier_used:
        note = report.classifier_note.strip()
        return f"Checked by: word rules; {note}" if note else "Checked by: word rules"
    model = (report.classifier_model or "").split("@", 1)[0] or "classifier"
    threshold = f"{report.classifier_threshold:g}" if report.classifier_threshold is not None else "unknown"
    mode = report.classifier_mode or "quarantine"
    return f"Checked by: word rules and classifier ({model}, threshold {threshold}, {mode})"


def classifier_flag_text(score: Optional[float]) -> str:
    """How a classifier flag reads in the pages, for example "Flagged by the classifier (score 0.97)"."""
    return "Flagged by the classifier" if score is None else f"Flagged by the classifier (score {score:.2f})"


def rule_reasons(reasons: list[str]) -> list[str]:
    """The word-rule names among a quarantined text's reasons; the classifier's own reason is left out."""
    return [
        reason for reason in reasons
        if not reason.startswith(CLASSIFIER_REASON_PREFIX) and not reason.startswith(SCREEN_REASON_PREFIX)
    ]


def screen_summary(report: Optional[InjectionGuardReport]) -> str:
    """One line on the model screen, the guard's second layer: what it checked, or why it did not run.

    Historical inspections with no recorded screen outcome return an empty line."""
    if report is None:
        return ""
    if report.screen_mode is None:
        return report.screen_note
    if report.screen_status == "done":
        texts = "page text" if report.screen_texts == 1 else "page texts"
        line = (f"Model screen ({report.screen_model}): {report.screen_texts} {texts} checked, "
                f"{report.flagged_by_screen} flagged.")
        return f"{line} {report.screen_note}".strip()
    return report.screen_note or "The model screen did not run."


def guard_empty(report: Optional[InjectionGuardReport]) -> tuple[str, str]:
    """The icon and the line the "Treated as data only" panel shows when nothing was withheld or flagged.

    It names only the checks that ran: when the model screen did not check the page, or not all of it,
    the line says so instead of "No instruction-like text was found". Inspections stored before the
    screen existed (screen_mode None) keep the plain line.
    """
    if report is None or report.screen_mode is None or report.screen_status == "done":
        return "circle-check", "No instruction-like text was found on this page."
    layers = "The word rules and the classifier" if report.classifier_used else "The word rules"
    unchecked = "did not check all of it" if report.screen_status == "incomplete" else "did not check it"
    return "info", f"{layers} found no instruction-like text on this page. The model screen {unchecked}."


def is_web_address(value: Optional[str]) -> bool:
    """True for an http or https address. Only these become links: an address taken from a page,
    such as a frame's address, could be a javascript: or data: address, which must stay plain text."""
    return bool(value) and value.lower().startswith(("http://", "https://"))


def register_filters(env) -> None:
    """Make the formatters available in every template, for example {{ call.latency_ms | ms }}."""
    from wta.native_email_scope import is_success_outcome_question

    env.filters.update({
        "success_outcome_question": is_success_outcome_question,
        "when": format_time,
        "ms": format_ms,
        "count": format_count,
        "countdown": format_countdown,
        "breaks": breaks_text,
        "score_level": score_level,
        "event_label": event_label,
        "kept_on_origin": kept_on_origin,
        "event_details": event_details,
        "element_type": element_type,
        "element_label": element_label,
        "observation": observation_text,
        "guard_checked_by": guard_checked_by,
        "classifier_flag": classifier_flag_text,
        "rule_reasons": rule_reasons,
        "screen_summary": screen_summary,
        "sentence": as_sentence,
        "guard_empty": guard_empty,
    })
    env.tests["web_address"] = is_web_address
