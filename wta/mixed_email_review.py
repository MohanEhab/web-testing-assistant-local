"""Review category-specific email checks on a single native sign-in form."""

from __future__ import annotations

import re

from wta.case_count import _WORDS, case_count_note
from wta.email_coverage import partition_for, sample_scope
from wta.email_plan_review import (
    _QUOTED_LITERAL, _requires_password, _submission_target,
    _user_requirements, email_format_requirement, native_email_category,
)
from wta.goal_outcomes import UNCERTAIN_OUTCOME
from wta.models import CasePlan, Inspection, TestCase

_CATEGORY = re.compile(r"\b(malformed|well[- ]formed)\b", re.I)
_SPLIT = re.compile(r"\b(\d{1,3}|" + "|".join(_WORDS) + r")\s+(malformed|well[- ]formed)\b", re.I)
_BEFORE = re.compile(r"\bbefore (?:submi\w+|(?:clicking|pressing) (?:the )?(?:log|sign)[ -]?in)\b", re.I)
_TYPING = re.compile(r"\b(?:while typing|as (?:you|I|we) type)\b", re.I)
_MESSAGE = re.compile(r"\b(?:warning|message|error|shows?|displays?|says?|contains?)\b", re.I)
_NATIVE = re.compile(r"\bnative (?:browser |field |email )*(?:validity|validation)\b", re.I)
_AFTER = re.compile(r"\b(?:after|upon|on) (?:submi\w+|clicking|pressing)\b", re.I)
_CUSTOM = re.compile(r"\b(?:examples?|samples?|allowlist|denylist|corporate|registered|domains?|pattern|"
                     r"regex|regular expression|unicode|international)\b|@", re.I)


def _requirements(original, history):
    """Look for both timing clauses in tester text, keeping quoted messages opaque."""
    texts = [original, *history.values()]
    plain = _QUOTED_LITERAL.sub(" ", "\n".join(texts))
    if (_CUSTOM.search(plain) or sample_scope(original, history) != "general"
            or any("input should be entered" in q for q in history)):
        return None
    mode = warning = message = None
    for text in texts:
        masked = _QUOTED_LITERAL.sub(lambda m: " " * len(m[0]), text)
        markers = list(_CATEGORY.finditer(masked))
        for i, match in enumerate(markers):
            end = markers[i + 1].start() if i + 1 < len(markers) else len(text)
            clause = masked[match.end():end]
            literals = _QUOTED_LITERAL.findall(text[match.end():end])
            if len(literals) > 1 or UNCERTAIN_OUTCOME.search(clause):
                return None
            literal = literals[0][1:-1] if literals else None
            if match[1].lower() == "malformed":
                if _AFTER.search(clause):
                    return None
                if _MESSAGE.search(clause) and (_TYPING.search(clause) or _BEFORE.search(clause)):
                    mode, warning = "visible", literal
                elif _NATIVE.search(clause) and _BEFORE.search(clause):
                    mode = "native"
            elif _MESSAGE.search(clause) and literal:
                message = literal
    if mode is None or not message:
        return None
    return mode, warning, message, plain


def _has_message(case: TestCase, text: str | None) -> bool:
    return any(result.kind in {"page_text", "page_text_exact", "text", "contains_text"}
               and (result.source == "requirement" or result.answer == "confirmed")
               and result.expected.strip() and (text is None or result.expected == text)
               for result in case.expected_results)


def _counts(plain, plan, formats):
    notes = [note] if (note := case_count_note(plan)) else []
    split = {kind.lower().replace(" ", "-"): int(_WORDS.get(n.lower(), n)) for n, kind in _SPLIT.findall(plain)}
    for kind, examples in formats.items():
        if kind in split and len(examples) != split[kind]:
            notes.append(f"You requested {split[kind]} {kind} cases. This plan has {len(examples)} active.")
        partitions = {partition_for(value, kind) for value in examples}
        if len(set(examples)) != len(examples) or len(partitions) < min(2, split.get(kind, 2)):
            notes.append(f"Use distinct {kind} email formats for the requested cases.")
    return notes


def mixed_email_notes(plan: CasePlan, inspection: Inspection) -> list[str] | None:
    """Return None to leave unrelated, custom and ambiguous suites with existing review."""
    original, history = _user_requirements(plan.goal)
    scope = _requirements(original, history)
    # A category-local "before pressing Login" does not revoke the other category's click.
    target = _submission_target(_BEFORE.sub(" ", plan.goal))
    if not scope or not email_format_requirement(original) or target is None:
        return None
    active = [c for c in plan.cases if c.status == "active"]
    used = {step.element_id for case in active for step in case.steps}
    # Login, registration and newsletter forms can share a page. Ignore unrelated forms.
    controls = [e for e in inspection.elements if e.element_id in used]
    emails = [e for e in controls if e.tag == "input" and e.attributes.get("type") == "email"]
    buttons = [e for e in controls if e.tag in {"input", "button"} and e.attributes.get("type") == "submit"]
    if not buttons:
        buttons = [e for e in inspection.elements if e.attributes.get("type") == "submit"]
    if (len(emails) != 1 or len(buttons) != 1
            or {"pattern", "minlength", "maxlength", "multiple"} & emails[0].attributes.keys()):
        return None
    button = buttons[0]
    name = button.accessible_name or button.label_text or button.text or ""
    login = re.compile(r"(?:log|sign)[ -]?in", re.I)
    if not (login.fullmatch(name)
            and (target.lower() in {"", "submit", button.element_id} or login.fullmatch(target))):
        return None
    passwords = {e.element_id for e in inspection.elements if e.attributes.get("type") == "password"}
    require_password = _requires_password(original, history)
    mode, warning, message, plain = scope
    formats = {"malformed": [], "well-formed": []}
    notes = []
    for case in active:
        steps = case.steps[1:] if case.steps[0].action == "goto" else case.steps
        fills = [s for s in steps if s.action == "fill" and s.element_id == emails[0].element_id]
        if len(fills) != 1 or not (value := fills[0].value) or value != value.strip() or not value.isascii():
            notes.append(f"{case.case_id}: enter one nonempty, standard email example.")
            continue
        category = native_email_category(value)
        formats[category].append(value)
        if category == "well-formed" and any(
                r.kind == "field_validity" and r.element_id == fills[0].element_id and r.expected == "invalid"
                for r in case.expected_results):
            notes.append(f"{case.case_id}: the native email check accepts this example. "
                         "A domain can have just one label. For an invalid example, try a missing @ or domain.")
            continue
        if category == "malformed":
            if steps != fills:
                notes.append(f"{case.case_id}: check the malformed email immediately after entry, before submission.")
            if mode == "visible" and not _has_message(case, warning):
                notes.append(f"{case.case_id}: specify and check the visible warning text while typing. "
                             "If you mean only native browser validity before submission, clarify that instead.")
            if mode == "native" and not any(r.kind == "field_validity" and r.element_id == fills[0].element_id
                                             and r.expected == "invalid" for r in case.expected_results):
                notes.append(f"{case.case_id}: check that native email validity is invalid before submission.")
            continue
        if (steps[-1].action != "click" or steps[-1].element_id != button.element_id
                or any(s.action != "fill" for s in steps[:-1])):
            notes.append(f"{case.case_id}: fill the form and click the sign-in button for the well-formed email.")
        entered = {s.element_id: s.value for s in steps[:-1] if s.action == "fill"}
        if require_password and not any(entered.get(eid) for eid in passwords):
            notes.append(f"{case.case_id}: enter the requested test password before submitting.")
        if not _has_message(case, message):
            notes.append(f"{case.case_id}: check the specified message after submitting the well-formed email.")
    return notes + _counts(plain, plan, formats)
