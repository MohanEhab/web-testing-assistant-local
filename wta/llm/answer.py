"""Reads the model's JSON answer into a ModelSuggestion.

The SDK's JSON response mode already asks Gemini for JSON in our schema; this module still checks it
with Pydantic, because a model can stop half way (for example at the output-token limit).
"""

from __future__ import annotations

import re

from pydantic import ValidationError

from wta.goal_outcomes import PAGE_SUBSTRING, UNCERTAIN_OUTCOME
from wta.models import Inspection, ModelSuggestion, NextAction
from wta.plan_grounding import requirement_sentences


def stated_message(goal: str, question: str, inspection: Inspection, selected: list[str]) -> str | None:
    """Recognize an unconditional message already supplied for one named control."""
    match = re.fullmatch(
        r'\s*(?:click|press)\s+(?:the\s+)?([^".!?]{1,80}?)\s*(?:and|[.,])\s*'
        r'(?:verify|check|expect|assert|the page should show)\s+(?:the\s+)?'
        r'(?:exact\s+)?(?:visible\s+)?(?:message\s+)?[: ]*"([^"\n]+)"[.!]?\s*', goal, re.I)
    if not match:
        return None
    name = match[1].strip()
    targets = [e for e in inspection.elements if e.element_id in selected and name.casefold() in {
        (e.accessible_name or "").casefold(), (e.label_text or "").casefold(), e.element_id.casefold()}]
    if len(targets) != 1:
        return None
    label = re.escape(name)
    if re.fullmatch(r"what (?:exact )?(?:visible )?message should (?:"
                    + label + r" (?:show|display)|appear after (?:clicking|pressing) " + label + r")\?",
                    question.strip(), re.I):
        return match[2]
    return None


def omitted_page_check(reply: ModelSuggestion, goal: str, inspection: Inspection, selected: list[str]) -> NextAction | None:
    """Restore an explicit final page assertion acknowledged by a click-only suggestion."""
    if reply.assumptions or reply.clarifying_questions or not reply.next_actions:
        return None
    trigger = reply.next_actions[-1]
    if not re.match(r"^(?:click|press|submit)\b", trigger.action, re.I) or len(trigger.element_ids) != 1 or not trigger.locator:
        return None
    sentences = requirement_sentences(goal, split_after_quoted_text=False)
    if len(sentences) != 2 or not re.match(r"^(?:click|press|enter|fill)\b", sentences[0], re.I):
        return None
    if UNCERTAIN_OUTCOME.search(sentences[0]) or re.search(r"\b(?:if|unless|never|not|or)\b", sentences[0], re.I):
        return None
    named_targets = []
    for item in inspection.elements:
        if item.element_id in selected and any(
            name and re.search(r"\b(?:click|press)\s+(?:the\s+)?" + re.escape(name) + r"(?:\s+button)?[.!]?\s*$",
                               sentences[0], re.I) for name in (item.element_id, item.accessible_name, item.label_text)
        ):
            named_targets.append(item.element_id)
    if named_targets != trigger.element_ids:
        return None
    requirement = sentences[-1]
    prefix = PAGE_SUBSTRING.match(requirement) or re.match(
        r"(?:the )?page (?:must |should )?(?:show|display) the exact message\s+", requirement, re.I)
    if prefix is None:
        return None
    literal = re.fullmatch(r'"([^"\n]+)"\.?', requirement[prefix.end():])
    if literal is None or literal[1] not in reply.summary:
        return None
    return NextAction(action="Verify the page message", rationale=requirement)


class AnswerError(ValueError):
    """The model's text is not a valid ModelSuggestion. The message says why, in plain words."""


def strip_code_fence(text: str) -> str:
    """Remove a ```json ... ``` fence if the model added one anyway."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("\n", 1)[1] if "\n" in cleaned else ""
        if cleaned.rstrip().endswith("```"):
            cleaned = cleaned.rstrip()[:-3]
    return cleaned.strip()


def describe(error: ValidationError) -> str:
    """A short, readable reason, for example "observations.0.element_id: Field required"."""
    problems = error.errors()
    if problems and problems[0]["type"] == "json_invalid":
        return "the answer is not valid JSON"
    parts = []
    for problem in problems[:3]:
        place = ".".join(str(step) for step in problem["loc"]) or "answer"
        parts.append(f"{place}: {problem['msg']}")
    return "the answer does not match the expected shape (" + "; ".join(parts) + ")"


def parse_answer(text: str) -> ModelSuggestion:
    """The answer as a ModelSuggestion, or AnswerError. An empty locator becomes None."""
    cleaned = strip_code_fence(text or "")
    if not cleaned:
        raise AnswerError("the model returned no answer text")
    try:
        suggestion = ModelSuggestion.model_validate_json(cleaned)
    except ValidationError as error:
        raise AnswerError(describe(error)) from None
    for action in suggestion.next_actions:
        if action.locator is not None and not action.locator.strip():
            action.locator = None
    return suggestion
