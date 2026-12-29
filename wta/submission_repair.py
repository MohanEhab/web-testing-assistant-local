"""Offer a narrow, reviewable evidence correction. Never add actions or approve a plan."""

from __future__ import annotations

import re

from wta.codeshape import blocked_submit_field
from wta.email_plan_review import native_email_category, requests_submission
from wta.models import PAGE_TEXT_KINDS, CasePlan, ExpectedResult, Inspection
from wta.native_email_scope import native_email_field
from wta.plan_grounding import approval_blockers, email_format_requirement, ground_plan, reground_case

BLOCK_RULE = "For malformed emails, native browser validation must block submission."

# Only an affirmative answer can establish the scope. A model question often
# includes the native option even when the tester selected something else.
_NATIVE_ANSWER = re.compile(
    r"(?:use |check |verify )?(?:the )?native browser field validity"
    r"(?:\s*[,;.]\s*|\s+)?(?:(?:but |and )?(?:press|click|tap) (?:on )?(?:the )?"
    r"(?P<button>log[ -]?in|sign[ -]?in|submit)(?: button)?(?: for all(?: cases| tests| inputs)?)?)?[.!]?",
    re.I,
)


def _native_choice(goal: str) -> re.Match | None:
    choice = None
    for exchange in goal.split("\n\n")[1:]:
        question, separator, answer = exchange.partition("? ")
        if separator and re.search(r"\b(?:malformed|invalid)\b", question, re.I):
            choice = _NATIVE_ANSWER.fullmatch(" ".join(answer.split()))
    return choice


def reviewed_block_plan(plan: CasePlan, inspection: Inspection, selected: list[str]) -> CasePlan | None:
    """Return a candidate for separate tester review, or None if any action or outcome needs design."""
    if (plan.inspection_id != inspection.inspection_id or plan.clarifying_questions
            or BLOCK_RULE in plan.goal or not email_format_requirement(plan.goal)
            or not requests_submission(plan.goal)):
        return None
    choice = _native_choice(plan.goal)
    elements = [item for item in inspection.elements if item.element_id in selected]
    field = native_email_field(elements)
    buttons = [item for item in elements if item.tag in {"button", "input"}
               and item.attributes.get("type", "submit" if item.tag == "button" else "").lower() == "submit"]
    if choice is None or field is None or len(buttons) != 1:
        return None
    button = buttons[0]
    if (not button.visible or not button.enabled or "formnovalidate" in button.attributes
            or field.attributes.get("form") and button.attributes.get("form")
            and field.attributes["form"] != button.attributes["form"]):
        return None
    named = choice["button"]
    if not named:
        original = plan.goal.partition("\n\n")[0]
        action = re.search(r"\b(?:click\w*|press\w*|tap\w*) (?:on )?(?:the )?(log[ -]?in|sign[ -]?in)\b",
                           original, re.I)
        named = action[1] if action else None
    if named and named.casefold() != "submit":
        label = button.accessible_name or button.text or button.attributes.get("value", "")
        if re.sub(r"[- ]", "", named.casefold()) != re.sub(r"[- ]", "", label.casefold()):
            return None

    candidate = plan.model_copy(deep=True)
    candidate.goal = plan.goal.rstrip() + "\n\n" + BLOCK_RULE
    changed = False
    for index, case in enumerate(candidate.cases):
        if case.status != "active":
            continue
        if (case.steps[0].action != "goto" or case.steps[-1].action != "click"
                or case.steps[-1].element_id != button.element_id
                or any(step.action != "fill" for step in case.steps[1:-1])):
            return None
        inputs = [step.value for step in case.steps[1:-1] if step.element_id == field.element_id]
        if len(inputs) != 1 or not inputs[0] or not inputs[0].isascii() or inputs[0].strip() != inputs[0]:
            return None
        if native_email_category(inputs[0]) == "well-formed":
            if (not any(r.kind in PAGE_TEXT_KINDS | {"text", "contains_text"} for r in case.expected_results)
                    or any(r.kind == "field_validity" and r.element_id == field.element_id and r.expected != "valid"
                           for r in case.expected_results)):
                return None
            continue
        if len(case.expected_results) != 1:
            return None
        result = case.expected_results[0]
        if (result.kind != "field_validity" or result.element_id != field.element_id or result.expected != "invalid"
                or result.basis != "observed" or result.source != "requirement" or result.answer is not None):
            return None
        case.expected_results = [ExpectedResult(kind="field_validity", element_id=field.element_id,
                                               expected="invalid", source="requirement", basis="observed",
                                               evidence=BLOCK_RULE)]
        if blocked_submit_field(case, candidate.goal) != field.element_id:
            return None
        candidate.cases[index] = reground_case(case, inspection, goal=candidate.goal, previous=plan.cases[index])
        changed = True
    if (not changed or not ground_plan(candidate, inspection, list(selected), from_model=True).valid
            or approval_blockers(candidate, inspection)):
        return None
    return candidate
