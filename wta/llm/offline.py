"""Deterministic model responses built locally without a provider request.

The standard Windows launcher and the command-line demo set WTA_OFFLINE_MODEL=1.
The model settings file accepts only live providers. The offline model uses the
request's goal, answers and page evidence to build suggestions for review.

- Elements whose name, text, label or attributes share a word with the goal come first in observations.
  Suggested interactions must match the requested action. Unresolved controls and inputs get questions.
- In clarify mode (an empty goal or "my goal is not clear yet": the schema then allows no next
  actions) the answer is clarifying questions only.
- Token counts are the app's own estimate (characters / 4, rounded up), recorded as estimates,
  with 0 thinking tokens. model_version is "offline test model", so every stored call, every
  evidence line and the usage meter say which model answered.
- WTA_OFFLINE_FAIL=<kind> (network, timeout, rate_limit, server, auth or bad_request) makes every call
  fail with that kind, so safe demo mode can be tested over HTTP. Any other value is
  ignored.
- A planning or code prompt (first line `WTA task: <purpose>`) is answered by
  that purpose's own offline module: wta/llm/offline_plan.py for `case_plan` and
  `case_plan_revision`, wta/llm/offline_codegen.py for `codegen`. A simulated failure still comes
  first. Every other prompt gets the suggestion answer described above.
"""

from __future__ import annotations

import importlib
import json
import math
import os
import re
import time
from typing import Optional

from wta.goal_outcomes import checkbox_name_matches, named_checkbox_outcome
from wta.goal_actions import bind_actions
from wta.llm.offline_questions import concerns_email_format, email_advice, label, meaningful
from wta.llm.grounding import ids_in_text
from wta.llm.prompt import estimate_tokens
from wta.llm.provider import ProviderError, ProviderErrorKind, ProviderRequest, ProviderResult
from wta.llm.settings import OFFLINE_MODEL, OFFLINE_PROVIDER
from wta.llm.task_line import task_of

__all__ = ["FAIL_ENV", "OFFLINE_MODEL", "OFFLINE_PROVIDER", "OfflineProvider", "build_answer"]

# The offline module that answers each Phase 2 purpose, imported only when such a request arrives.
PHASE2_ANSWER_MODULES = {
    "case_plan": "wta.llm.offline_plan",
    "case_plan_revision": "wta.llm.offline_plan",
    "codegen": "wta.llm.offline_codegen",
}

FAIL_ENV = "WTA_OFFLINE_FAIL"

FAIL_KINDS: tuple[ProviderErrorKind, ...] = ("network", "timeout", "rate_limit", "server", "auth", "bad_request")

# The answer's size limits, the same as the maxItems of SUGGESTION_SCHEMA.
MAX_OBSERVATIONS = 8
MAX_NEXT_ACTIONS = 5
MAX_QUESTIONS = 3

GOAL_PREFIX = "Tester's goal: "
NO_GOAL = "(none written yet)"
REQUIREMENTS_PREFIX = "Tester's requirements"
PAGE_DATA = re.compile(r"<page_data>\n(.*)\n</page_data>", re.DOTALL)
WORD = re.compile(r"[a-z0-9]+")
# Short words such as "a", "to" or "the" would match almost every element.
MIN_WORD_LENGTH = 3


def _simulated_failure() -> Optional[ProviderError]:
    kind = os.environ.get(FAIL_ENV, "").strip()
    if kind not in FAIL_KINDS:
        return None
    # An auth failure is stopped before sending, as a missing key is; every other kind was "sent".
    latency = None if kind == "auth" else 1.0
    return ProviderError(kind, f"offline test model: simulated {kind} failure ({FAIL_ENV})", latency_ms=latency, provider_attempts=0)  # type: ignore[arg-type]


def _read_request(prompt: str) -> tuple[str, list[dict], list[dict]]:
    """The goal, the tester's answered questions, and the controls from the prompt."""
    match = PAGE_DATA.search(prompt)
    if match is None:
        raise ProviderError("bad_request", "offline test model: the request has no page data block", provider_attempts=0)
    data = json.loads(match.group(1))
    goal = ""
    answers = []
    for line in prompt.splitlines():
        if line.startswith(GOAL_PREFIX):
            value = line[len(GOAL_PREFIX) :]
            goal = "" if value == NO_GOAL else json.loads(value)
        elif line.startswith(REQUIREMENTS_PREFIX):
            answers = json.loads(line.split("): ", 1)[1])
    return goal, answers, list(data.get("selected_elements", []))


def _words(text: str) -> set[str]:
    return {word for word in WORD.findall(text.lower()) if len(word) >= MIN_WORD_LENGTH}


def _element_words(element: dict) -> set[str]:
    parts = [element.get(field) or "" for field in ("accessible_name", "text", "label_text", "role", "tag")]
    parts += [str(value) for value in (element.get("attributes") or {}).values()]
    return _words(" ".join(parts))


def _quotable(text: Optional[str], sent_ids: set[str]) -> Optional[str]:
    """Page text that is safe to quote: present, and naming no element id that was not sent."""
    if not text:
        return None
    return text if set(ids_in_text(text)) <= sent_ids else None


def _observation(element: dict, sent_ids: set[str]) -> dict:
    element_id = element["element_id"]
    if "withheld" in element:
        return {"element_id": element_id, "text": f"{element_id} is a password field; its details were withheld."}
    kind = element.get("role") or element.get("tag") or "element"
    text = f"{element_id} is a {kind}"
    name = _quotable(element.get("accessible_name"), sent_ids)
    if name:
        text += f" named {json.dumps(name, ensure_ascii=False)}"
    if not element.get("visible", True):
        text += "; it was not visible when the page was inspected"
    elif not element.get("enabled", True):
        text += "; it was disabled when the page was inspected"
    return {"element_id": element_id, "text": text + "."}


def _inspect(element: dict) -> str:
    element_id = element["element_id"]
    tag = element.get("tag")
    if not element.get("visible", True):
        return f"Check that {element_id} becomes visible before using it"
    if not element.get("enabled", True):
        return f"Check that {element_id} becomes enabled before using it"
    if tag == "select":
        return f"Inspect the available options in {element_id}"
    if tag == "textarea" or element.get("role") in {"textbox", "searchbox"}:
        return f"Inspect the current value of {element_id}"
    return f"Inspect {element_id}"


def _unique_locator(element: dict) -> str:
    """The first sent locator that matched exactly one element, copied exactly, or ""."""
    for locator in element.get("locators") or []:
        if locator.get("unique"):
            return locator["expression"]
    return ""


def _recommend(element: dict, action: str, rationale: str) -> dict:
    return {"action": action, "element_ids": [element["element_id"]], "locator": _unique_locator(element),
            "rationale": rationale}


def _steps(binding, elements):
    by_id = {el["element_id"]: el for el in elements}
    actions = []
    for step in binding.steps[:binding.prefix_length][:MAX_NEXT_ACTIONS]:
        eid, value = step["element_id"], step["value"]
        el = by_id[eid]
        action = step["action"].capitalize() + " " + eid
        if step["action"] == "fill" and value == "":
            action = "Clear " + eid
        elif value is not None and not el.get("withheld") and el.get("attributes", {}).get("type") != "password":
            action += " with " + json.dumps(value, ensure_ascii=False)
        actions.append(_recommend(el, action, "The goal requests this action on the named control."))
    return actions


def _ordinary_advice(goal, ranked, history):
    """Use parsed actions for explicit verbs. Name matches alone support read-only inspection."""
    plain = goal.strip()
    if state := named_checkbox_outcome(plain):
        name, expected = state
        boxes = [el for el in ranked if (el.get("role") == "checkbox" or el.get("attributes", {}).get("type") == "checkbox")
                 and checkbox_name_matches(name, (el.get("accessible_name"), el.get("label_text")))]
        if len(boxes) == 1:
            box = boxes[0]
            return [_recommend(box, f"Verify that {box['element_id']} is {'checked' if expected == 'true' else 'unchecked'}",
                               "Observe the requested final state without changing it.")], []
        return [], [f'Which selected checkbox corresponds to "{name}"?']
    binding = bind_actions(plain, ranked)
    requested = _steps(binding, ranked)
    unrelated = [q for q in binding.questions if not q.startswith(("What observable result", "Which action should the tester"))]
    if requested:
        action_target = requested[-1]["element_ids"][0]
        target = label(next(el for el in ranked if el["element_id"] == action_target))
    else:
        target = ", ".join(map(label, ranked[:3]))
    result_question = f"What visible result should the tester verify after this action on {target}?"
    if not requested and len(unrelated) == 1:
        operand = re.fullmatch(r'What value should be entered in "(.+)"\?', unrelated[0])
        supplied = history.get(unrelated[0], "")
        if operand and meaningful(supplied):
            # The answer belongs to this field. Only reuse it for a single field assignment.
            if re.fullmatch(r"(?:fill|type|enter|write)\s+[^.,;]+", plain.strip(" ."), re.I) and not binding.steps:
                completed = bind_actions(f"Fill {operand[1]} with {json.dumps(supplied)}", ranked)
                requested = _steps(completed, ranked)
                if requested:
                    unrelated = []
    if requested:
        questions = list(unrelated)
        if not binding.outcome_text:
            questions.append(result_question)
        return requested, questions
    if re.match(r"(?:open|visit)\s+", plain, re.I):
        target = re.sub(r"^(?:open|visit)\s+(?:the\s+)?", "", plain.strip(" ."), flags=re.I)
        links = [el for el in ranked if el.get("tag") in {"button", "a"} or el.get("role") in {"button", "link"}]
        exact = [el for el in links if (el.get("accessible_name") or "").casefold() == target.casefold()]
        if len(exact) == 1:
            el = exact[0]
            action = f"Click {el['element_id']}" if el.get("enabled", True) and el.get("visible", True) else _inspect(el)
            return [_recommend(el, action, "This named control matches the requested destination.")], [result_question]
        return [], [f'Which control opens "{target}"? Select it in Findings.']
    if re.match(r"(?:enter|type|fill|write|clear|leave|tick|untick|uncheck|click|press|tap|submit)\b|"
                r"check\b.*\bcheckbox\b", plain, re.I):
        return [], unrelated or ["Which selected control and input should the tester use?"]

    # Overlap with role words ("button", "the") does not identify a control. Match its actual name.
    stop = {"the", "and", "for", "with", "that", "button", "field", "test", "check", "form"}
    terms = _words(plain) - stop
    matched = [el for el in ranked if terms & (_words(el.get("accessible_name") or el.get("label_text") or "") - stop)]
    if re.search(r"\bsearch(?:ing)?\b", plain, re.I):
        fields = [el for el in ranked if el.get("role") == "searchbox" or el.get("attributes", {}).get("type") == "search"
                  or (el.get("tag") == "input" and re.search("search", el.get("accessible_name") or "", re.I))]
        if len(fields) != 1:
            return [], ["Which search field should receive the query? Select it in Findings."]
        el = fields[0]
        query = f"Which search term should the tester enter in {label(el)}?"
        action = _inspect(el)
        if meaningful(history.get(query, "")):
            action = f"Fill {el['element_id']} with " + json.dumps(history[query], ensure_ascii=False)
        questions = [query]
        if not re.search(r"\b(?:show|shows|display|contains?|matching)\b", plain, re.I):
            questions.append(f"What result should the search using {label(el)} display?")
        return [_recommend(el, action, "The goal identifies this search field.")], questions
    if matched:
        actions = [_recommend(el, _inspect(el), "The control name relates to the goal; inspect its current state.")
                   for el in matched[:MAX_NEXT_ACTIONS]]
        questions = [] if re.match(r"inspect\b", plain, re.I) else [
            f"What action should the tester perform using {', '.join(map(label, matched[:3]))}?",
        ]
        if questions and meaningful(history.get(questions[0], "")):
            supplied = history[questions[0]]
            followup, remaining = _ordinary_advice(supplied, ranked, {})
            if followup:
                return followup, remaining
        if not binding.outcome_text:
            questions.append(result_question)
        return actions, questions
    if len(ranked) == 1:
        question = f"What action and visible outcome should the tester check using {label(ranked[0])}?"
    else:
        choices = ", ".join(map(label, ranked[:3]))
        question = f"Which control and action should the test cover among {choices}, or which other control should be selected?"
    if meaningful(history.get(question, "")):
        return _ordinary_advice(history[question], ranked, {})
    return [], [question]


def build_answer(goal: str, answers: int, elements: list[dict], *, clarify: bool, requirements=()) -> dict:
    """The offline answer as the JSON object the schema describes."""
    sent_ids = {element["element_id"] for element in elements}
    goal_words = _words(goal)
    scores = [len(goal_words & _element_words(element)) for element in elements]
    matching = [element for element, score in zip(elements, scores) if score > 0]
    # Best match first; page order breaks ties, so the same request always gives the same answer.
    ranked = [element for _, _, element in sorted(zip((-s for s in scores), range(len(elements)), elements))]

    summary = f"Answer from the offline test model, built only from the page data: {len(elements)} elements were sent"
    if goal.strip():
        summary += f", and {len(matching)} of them share a word with the goal."
    else:
        summary += ", and no goal was written yet."
    if answers:
        summary += f" The request includes the tester's {answers} answer{'s' if answers != 1 else ''} to earlier questions."

    answer: dict = {
        "summary": summary,
        "observations": [_observation(element, sent_ids) for element in ranked[:MAX_OBSERVATIONS]],
        "assumptions": [],
        "next_actions": [],
        "clarifying_questions": [],
    }
    if not ranked:
        return answer

    history = {item["question"]: item["answer"].strip() for item in requirements}
    email_format = concerns_email_format(goal)
    if email_format:
        advice = email_advice(goal, elements, history)
        questions = advice.questions
        actions = []
        if advice.target is not None and advice.mode in {"native", "both"}:
            el = advice.target
            if el.get("attributes", {}).get("type") == "email" and el.get("editable", True) and el.get("enabled", True):
                expected = [f"{'no type mismatch' if kind == 'well-formed' else 'a type mismatch'} "
                            f"for {json.dumps(value, ensure_ascii=False)}" for kind, value in advice.examples.items()]
                if expected:
                    action = f"Check {el['element_id']} before submission for " + " and ".join(expected)
                    actions.append(_recommend(el, action, "The tester specified native email-format validation."))
            else:
                questions.append("Which editable native email input can be selected for this browser validation check?")
        if advice.mode in {"submitted", "both"} and advice.submit and not questions:
            for kind in ("well-formed", "malformed"):
                el = advice.target
                value = json.dumps(advice.examples[kind], ensure_ascii=False)
                actions.append(_recommend(el, f"Fill {el['element_id']} with {value}", "Use the tester's input."))
                button = advice.submit
                actions.append(_recommend(button, f"Activate {button['element_id']} and verify the stated result for "
                                          f"the {kind} input: {advice.outcomes[kind]}", "The tester specified this outcome."))
    else:
        actions, questions = _ordinary_advice(goal, ranked, history)
        questions = [q for q in questions if not (
            q.startswith(("What visible result", "What result should the search", "Which search term"))
            and meaningful(history.get(q, "")))]
    answer["clarifying_questions"] = questions[:MAX_QUESTIONS]
    if clarify:
        if not questions:
            answer["summary"] += ' Clear "My goal is not clear yet" to get next actions when you no longer want questions first.'
        return answer
    answer["next_actions"] = actions
    if not actions or not questions or email_format:
        return answer
    top = actions[0]["element_ids"][0]
    answer["assumptions"].append(
        {
            "text": f"The page data does not show what happens after the tester uses {top}.",
            "element_ids": [top],
            "question": f"Should using {top} show a visible result, such as a message or a new page?",
        }
    )

    return answer


def _asks_for_clarification(request: ProviderRequest) -> bool:
    """Clarify mode: the schema built for an unclear goal allows no next actions."""
    next_actions = (request.response_schema.get("properties") or {}).get("next_actions") or {}
    return next_actions.get("maxItems") == 0


class OfflineProvider:
    """Answers every request from its own page data. Deterministic: the same request, the same answer."""

    name = OFFLINE_PROVIDER

    def generate(self, request: ProviderRequest) -> ProviderResult:
        started = time.perf_counter()
        failure = _simulated_failure()
        if failure is not None:
            raise failure
        purpose = task_of(request.prompt)
        if purpose is not None:
            return importlib.import_module(PHASE2_ANSWER_MODULES[purpose]).answer(request)
        goal, answers, elements = _read_request(request.prompt)
        answer = build_answer(goal, len(answers), elements, clarify=_asks_for_clarification(request), requirements=answers)
        text = json.dumps(answer, ensure_ascii=False)
        prompt_tokens = estimate_tokens(request.system_instruction, request.prompt, json.dumps(request.response_schema))
        completion_tokens = math.ceil(len(text) / 4)
        return ProviderResult(
            text=text,
            model_version=OFFLINE_MODEL,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            thinking_tokens=0,
            total_tokens=prompt_tokens + completion_tokens,
            latency_ms=(time.perf_counter() - started) * 1000,
            finish_reason="STOP",
            provider_attempts=0,
        )
