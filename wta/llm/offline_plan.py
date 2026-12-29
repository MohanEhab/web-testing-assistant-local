"""Deterministic offline test-plan answers, derived from the same request the live provider receives."""

from __future__ import annotations

import json
import re
import time
from urllib.parse import urlsplit

from wta.email_coverage import SCOPE_QUESTION, reviewed_samples, sample_scope
from wta.goal_outcomes import (
    DESTINATION_CUE, FORM_MESSAGE, checkbox_name_matches, destination_literal, message_kind,
    named_checkbox_outcome, page_message, requested_titles,
)
from wta.goal_actions import ActionBinding, bind_actions, bind_proposal
from wta.llm.offline_email_plan import clarified_email_plan
from wta.llm.offline_questions import email_advice
from wta.llm.offline_revision import revise_cases
from wta.llm.prompt import estimate_tokens
from wta.llm.provider import ProviderRequest, ProviderResult
from wta.llm.settings import OFFLINE_MODEL
from wta.llm.task_line import task_of
from wta.plan_grounding import destination_path, email_format_requirement, requirement_sentences, supports_destination

QUOTED = re.compile(r'"([^"\n]+)"')
_MISSING_ACTION = "Which action should the tester perform, and on which selected control?"
_REWRITE = ("The saved answers do not describe one supported flow. Edit the goal with the named controls, "
            "each synthetic input in quotes, the actions in order and the exact expected result.")
_FIELD_REPLY = re.compile(
    r'(?:type|enter|fill) (?P<value>"[^"\r\n]+"|(?:an? )?[\w-]+) (?:in|into) '
    r'(?P<target>[\w -]+?)(?P<enter>(?: and| then| and then|, then|\.) press Enter)?\.?', re.I,
)
_TRANSITION = re.compile(r"\b(?:only after|previously (?:absent|hidden)|new(?:ly)? (?:message|notice|visible)|"
                         r"becomes? visible|must appear|appears? for the first time)\b", re.I)
_IN_REGION = re.compile(r"\b(?:inside|within|next to|in|under)\s+(?:(?:the|a|an)\s+)?(?:[\w-]+\s+){0,2}"
                        r"(?:panel|banner|region|section|dialog|sidebar)\b", re.I)


def _email_format_plan(data: dict, goal: str, requirement: str, path: str, requirements=()) -> dict:
    inputs = [e for e in data["selected_elements"] if e["tag"] == "input"
              and e.get("attributes", {}).get("type", "").lower() == "email"
              and e.get("visible") and e.get("enabled") and e.get("editable")]
    summary = "Review representative examples for the selected email field's native browser validation."
    advice = email_advice(requirement, inputs, {})
    given = advice.example_values
    scope = sample_scope(requirement, {item["question"]: item["answer"] for item in requirements})
    samples, question = reviewed_samples(given, limited=scope == "limited", both=False)
    supplied = {value for values in given.values() for value in values}
    unrecognized_quotes = any(m[1] not in supplied for m in QUOTED.finditer(requirement))
    questions = []
    if len(inputs) != 1:
        questions.append("Which selectable email input uses native browser validation, or what visible result "
                         "identifies a successful and a rejected entry in your custom email field?")
    elif not any(locator.get("unique") for locator in inputs[0].get("locators", [])):
        questions.append("Which email field has a unique locator on the inspected page?")
    elif scope == "unclear":
        questions.append(SCOPE_QUESTION)
    elif question:
        questions.append(question)
    elif _additional_email_constraint(inputs[0]["attributes"], samples):
        questions.append("What accepted and rejected examples meet the email field's additional constraints?")
    elif unrecognized_quotes or re.search(r'\b(submit\w*|server|account|login|sign[- ]in|show|display|redirect|'
                   r'domain|corporate|allow\s+invalid|accept\s+invalid)\b',
                   requirement, re.I) or re.search(r"\b(?:not|never)\s+validat", requirement, re.I):
        questions.append("What accepted and rejected email examples and visible outcomes should this test verify?")
    elif any(line.strip() and not re.search(r"\be\d+\b|\b(?:native|field|browser) validity\b", line, re.I)
             for line in goal.splitlines()[1:] if not line.startswith(SCOPE_QUESTION)):
        questions.append("Which accepted and rejected email examples and outcomes should cover your clarification?")
    if questions:
        return {"summary": summary, "cases": [], "clarifying_questions": questions}
    target = inputs[0]["element_id"]
    evidence = next((s for s in requirement_sentences(requirement) if email_format_requirement(s)), None)
    if evidence is None:
        return {"summary": summary, "cases": [], "clarifying_questions": [
            "Which email format requirement should the browser validity check verify?"
        ]}
    cases = []
    for index, sample in enumerate(samples, 1):
        state = "valid" if sample.category == "well-formed" else "invalid"
        cases.append({
            "case_id": f"c{index:02}", "name": f"Check native validity: {sample.partition}",
            "intent": sample.intent + " Check field validity before submitting the form.",
            "steps": [{"action": "goto", "element_id": None, "value": path},
                      {"action": "fill", "element_id": target, "value": sample.value}],
            "expected_results": [{"kind": "field_validity", "element_id": target, "expected": state,
                                  "basis": "observed", "source": "requirement", "evidence": evidence}],
        })
    if re.search(r"\b(accept\w*|reject\w*)\b", requirement, re.I):
        questions.append("These cases check the field before submission. If submitting the form is also required, "
                         "what visible result should distinguish an accepted address from a rejected one?")
    return {"summary": summary, "cases": cases, "clarifying_questions": questions}


def _additional_email_constraint(attributes: dict, samples) -> bool:
    if any(key in attributes for key in ("pattern", "readonly", "multiple")):
        return True
    try:
        minimum = int(attributes.get("minlength", 0))
        maximum = int(attributes.get("maxlength", 2**31))
    except (TypeError, ValueError):
        return True
    return any(not minimum <= len(sample.value) <= maximum for sample in samples)


def _outcome_clauses(text: str):
    """Split required outcomes, preserving conjunctions and punctuation inside quoted page copy."""
    reference_copy = False
    for sentence in requirement_sentences(text):
        masked = QUOTED.sub(lambda match: " " * len(match[0]), sentence)
        if re.match(r"^Full\s+message:\s*", masked, re.I):
            reference_copy = True
            continue
        if reference_copy:
            # Annotated full copy can span sentences ("Invalid login. Use the demo
            # account."). Resume parsing at the next instruction from the tester.
            if not re.match(r"^(?:also|check|verify|confirm|ensure|expect|show|display)\b", masked, re.I):
                continue
            reference_copy = False
        start = 0
        connector = ""
        for match in re.finditer(r"\b(and|or|but|then)\b", masked, re.I):
            if match.start() == 0:
                continue
            yield sentence[start:match.start()].strip(" ,;"), connector, sentence
            start, connector = match.end(), match[0].lower()
        yield sentence[start:].strip(" ,;"), connector, sentence


def _answered_action(reply: str, selected: list[dict]) -> ActionBinding | None:
    """Accept only a named click or a named field entry with an optional explicit Enter."""
    entry = _FIELD_REPLY.fullmatch(reply)
    match = entry or re.fullmatch(r"click (?P<target>[\w -]+)(?:\s+\(e\d+\))?\.?", reply, re.I)
    if not match:
        return None
    actions = bind_actions(reply, selected, require_outcome=False)
    if actions.questions or actions.outcome_text or not actions.steps:
        return None
    # The general binder accepts generic targets such as "the field" and free-form
    # operands. A clarification needs an explicit match and no additional steps.
    target = actions.steps[0]["element_id"]
    control = next(el for el in selected if el["element_id"] == target)
    attributes = control.get("attributes", {})
    labels = (control.get("accessible_name"), control.get("label_text"),
              attributes.get("aria-label"), attributes.get("placeholder"))
    if match["target"].casefold() not in {label.casefold() for label in labels if label}:
        return None
    expected = [{"action": "click", "element_id": target, "value": None}]
    if entry:
        value = entry["value"].strip('"')
        if not value.strip():
            return None
        expected = [{"action": "fill", "element_id": target, "value": value}]
        if entry["enter"]:
            expected.append({"action": "press", "element_id": target, "value": "Enter"})
    return actions if actions.steps == expected else None


def _clarified_binding(goal: str, selected: list[dict], requirements) -> ActionBinding:
    """Reconcile concrete tester statements separately. Questions identify slots, never supply actions or text."""
    replies = []
    values = {}
    for item in requirements:
        question, reply = item["question"], item["answer"].strip()
        if question.startswith("Matched actions: "):
            question = question.rpartition(". ")[-1]
        if re.fullmatch(r'What value should be entered in "[^"]+"\?', question):
            if re.fullmatch(r'"[^"\n]+"', reply):
                values[question] = reply[1:-1]
            elif (re.fullmatch(r"[\w@.+-]+", reply)
                  and reply.casefold() not in {"unknown", "unsure", "maybe", "yes", "no"}):
                values[question] = reply
            else:
                return ActionBinding(questions=[question + " Quote a single synthetic value."])
        else:
            replies.append((question, reply))

    result = bind_proposal(goal, selected, values)
    if values:
        missing = bind_proposal(goal, selected).questions
        if not values.keys() <= set(missing):
            return ActionBinding(questions=[_REWRITE])
    # A short label names the test, but specifies no actions of its own.
    label = re.fullmatch(r"(?:test|check|verify)\s+(?:the\s+)?([\w -]+?)\.?", goal.strip(), re.I)
    if not result.steps and label and (any(
            (el.get("accessible_name") or "").casefold() == label[1].casefold() for el in selected)
            or re.fullmatch(r"(?:log[- ]?in|sign[- ]?in)(?: form)?", label[1], re.I)):
        result = ActionBinding()
    if result.questions == [_MISSING_ACTION] and result.outcome_text:
        result.questions.clear()
    if result.questions:
        return result
    for question, reply in replies:
        if (result.outcome_text and re.fullmatch(
                r"(?:review|verify|check) (?:the )?(?:receipt|confirmation|message|result)[.!]?", reply, re.I)):
            continue
        # Older drafts asked the tester to restate the final click and the new form check.
        corroboration = re.fullmatch(
            r"(?:check|verify) the new (?:warning|message|error)(?: text)? in the form after clicking (.+?)\.?",
            reply, re.I)
        if corroboration:
            click = bind_actions("Click " + corroboration[1], selected, require_outcome=False)
            if (not click.questions and click.steps == result.steps[-1:]
                    and FORM_MESSAGE.fullmatch(result.outcome_text)):
                continue
            return ActionBinding(questions=[_REWRITE])
        supplied = bind_proposal(reply, selected)
        if supplied.questions and not (supplied.questions == [_MISSING_ACTION] and supplied.outcome_text):
            return ActionBinding(questions=[_REWRITE])
        if question == _MISSING_ACTION:
            if (not result.steps or supplied.outcome_text or supplied.steps != result.steps[-1:]
                    or supplied.steps[0]["action"] != "click"):
                return ActionBinding(questions=[_REWRITE])
            continue
        if supplied.steps:
            if result.steps and result.steps != supplied.steps:
                return ActionBinding(questions=[_REWRITE])
            result.steps = supplied.steps
        if supplied.outcome_text:
            previous = result.outcome_text
            if previous and supplied.outcome_text != previous:
                # Different wording can name the same literal. A precise form transition
                # may refine a page check, but a page check cannot replace a transition.
                form = FORM_MESSAGE.fullmatch(supplied.outcome_text)
                new = form["text"] if form else page_message(supplied.outcome_text)
                bare = re.fullmatch(r'Expect\s+"([^"\n]+)"[.!]?', previous, re.I)
                old = bare[1] if bare else page_message(previous)
                if not old or old != new:
                    return ActionBinding(questions=[_REWRITE])
            result.outcome_text = supplied.outcome_text
    if not result.steps:
        result.questions.append(_MISSING_ACTION)
    if not result.outcome_text:
        result.questions.append('What observable result should follow? For example, write Show "Saved".')
    return result


def _propose(data: dict, goal: str, *, requirements=(), original_goal=None) -> dict:
    path = urlsplit(data["page"]["url"]).path or "/"
    selected = data["selected_elements"]
    intent = goal
    binding = None
    if len(requirements) == 1 and requirements[0]["question"] == _MISSING_ACTION:
        # A saved question is context. Only its answer can supply the missing action,
        # and the original goal must still supply the complete outcome.
        goal = original_goal or ""
        initial = bind_actions(goal, selected)
        if initial.questions == [_MISSING_ACTION] and initial.outcome_text == goal.strip():
            reply = requirements[0]["answer"].strip()
            binding = _answered_action(reply, selected)
            intent = reply + "\n\n" + goal
        if binding is None:
            return {"summary": "Name the control to click or type a value in a named field. Quote complex values.",
                    "cases": [], "clarifying_questions": [_MISSING_ACTION]}
        binding.outcome_text = initial.outcome_text
    elif requirement := email_format_requirement(original_goal or goal):
        if requirements:
            resolved = clarified_email_plan(data["selected_elements"], original_goal, goal, requirements, path)
            if resolved is not None:
                return resolved
        return _email_format_plan(data, goal, requirement, path, requirements)
    elif requirements:
        binding = _clarified_binding(original_goal or "", selected, requirements)
        if binding.questions:
            return {"summary": "Review the missing or conflicting details.", "cases": [],
                    "clarifying_questions": binding.questions[:3]}
        intent = "\n\n".join([original_goal or "", *(item["answer"] for item in requirements)])
        goal = binding.outcome_text
    elif re.match(r"^(?:show|display)\b", goal.strip(), re.I):
        binding = bind_proposal(goal, selected)
    # Split at sentence boundaries outside quoted values (even a quoted message can contain a full stop).
    if binding is None:
        binding = bind_actions(goal, selected)
    form = FORM_MESSAGE.fullmatch(binding.outcome_text.strip())
    if form and not binding.questions:
        actions = [step["action"] for step in binding.steps]
        if actions[-1:] != ["click"] or any(action != "fill" for action in actions[:-1]):
            return {"summary": "This transition needs a single final click.", "cases": [],
                    "clarifying_questions": ["Which form button should be clicked once after filling the fields? "
                                             "The form needs one stable live feedback area."]}
        # A quoted final stop can end the citable sentence before 'appears in the form'.
        evidence = requirement_sentences(form[0])[0]
        return {"summary": "Review the form submission. Running it requires the new exact message check.",
                "cases": [{"case_id": "c01", "name": f"Check new form feedback on {path}", "intent": intent,
                           "steps": [{"action": "goto", "element_id": None, "value": path}, *binding.steps],
                           "expected_results": [_observed_result("page_text_exact", form["text"], evidence)]}],
                "clarifying_questions": []}
    sentences = requirement_sentences(goal)
    quotes = [(m[1], sentence.strip()) for sentence in sentences for m in QUOTED.finditer(sentence)]
    for quote, sentence in quotes:
        surrounding = QUOTED.sub("", sentence)
        if re.search(r"\b(?:starts?|ends?) with\s*$", sentence.partition(f'"{quote}"')[0], re.I):
            return {"summary": "Clarify the precise message boundary to verify.",
                    "cases": [], "clarifying_questions": [
                        "What complete message should appear? A contains check cannot verify "
                        "that the given words appear specifically at the start or end."
                    ]}
        if message_kind(quote, sentence) and re.search(
            r"\b(?:not|never|avoid)\s+(?:(?:ever|be|to)\s+)*(?:show|display|contain|include)", surrounding, re.I
        ):
            return {"summary": "Clarify the observable result for the negative message requirement.",
                    "cases": [], "clarifying_questions": [
                        "What visible result should replace the prohibited message, or which observed element "
                        "can be checked for its hidden state?"
                    ]}
        if _TRANSITION.search(surrounding) or (message_kind(quote, sentence) and _IN_REGION.search(surrounding)):
            return {"summary": "Clarify how to observe this message.",
                    "cases": [], "clarifying_questions": [
                        "Which observed element identifies the message, and must it be absent before the action? "
                        "A final page-wide text check alone cannot establish its location or when it first appeared."
                    ]}
    results = []
    checkbox_states = {}
    thank_you_recipients = []
    for sentence, connector, evidence in _outcome_clauses(binding.outcome_text):
        if connector in {"or", "but"}:
            binding.questions.append("Which separate test cases and expected outcomes describe these alternatives?")
            continue
        if message := page_message(sentence):
            results.append(_observed_result("page_text_exact", message, evidence))
            continue
        thanks = re.fullmatch(r"(?:check|verify|confirm|ensure|expect) (?:that )?"
                              r"(?:it|the (?:page|form|message)) thanks (.+?)[.!?]?", sentence, re.I)
        if thanks:
            thank_you_recipients.append(thanks[1])
            continue
        state = named_checkbox_outcome(sentence)
        if state:
            target, expected = state
            matches = [el["element_id"] for el in selected
                       if (el.get("role") == "checkbox" or el.get("attributes", {}).get("type") == "checkbox")
                       and checkbox_name_matches(target, (el.get("accessible_name"), el.get("label_text"),
                                                          el.get("attributes", {}).get("aria-label")))]
            if len(matches) == 1:
                if matches[0] in checkbox_states and checkbox_states[matches[0]] != expected:
                    binding.questions.append(f'Which final state should the checkbox "{target}" have?')
                checkbox_states[matches[0]] = expected
                results.append(_observed_result("checked", expected, sentence, matches[0]))
            else:
                binding.questions.append(f'Which selected checkbox is "{target}"?')
            continue
        # A named supplementary help question is visible UI copy in the test
        # workflow. Preserve its complete wording, including the question mark.
        help_label = re.fullmatch(r"Also verify ((?:Why|How|What|Where|When) [^?!]+\?)", sentence, re.I)
        if help_label:
            results.append(_observed_result("page_text_exact", help_label[1], evidence))
            continue
        if (any(item["kind"] in {"page_text", "page_text_exact"} for item in results)
                and re.fullmatch(r"(?:review|verify|check) (?:the )?(?:receipt|confirmation|message|result)[.!]?",
                                 sentence, re.I)):
            continue
        before = len(results)
        destination = None
        if re.search(r"\b" + DESTINATION_CUE, QUOTED.sub("", sentence), re.I):
            site_url = data["page"]["url"]
            literal = destination_literal(sentence) or ""
            path_value = destination_path(literal, site_url)
            if path_value and supports_destination(path_value, sentence, goal, site_url=site_url):
                destination = literal
                results.append(_observed_result("url", path_value, evidence))
            else:
                binding.questions.append("Which single destination on the inspected origin should be reached? "
                                         "Give its exact path, query and fragment.")
        for match in QUOTED.finditer(sentence):
            if match[1] == destination:
                continue
            if match[1] in requested_titles(sentence):
                results.append(_observed_result("title", match[1], evidence))
                continue
            if re.search(r"\btitle\b", QUOTED.sub("", sentence), re.I):
                binding.questions.append('For a tab title, write The browser title is "Welcome". '
                                         'For visible text, write Show "Welcome".')
                continue
            kind = message_kind(match[1], sentence)
            if kind:
                results.append(_observed_result(kind, match[1], evidence))
            else:
                binding.questions.append(f'How should the tester verify "{match[1]}"?')
        literals = list(QUOTED.finditer(sentence))
        if literals:
            trailing = sentence[literals[-1].end():].strip(" \t\r\n.,;:!?")
            if trailing and destination is None and not trailing.startswith("Full message:"):
                binding.questions.append(f'How should the tester verify the qualification "{trailing}"?')
        elif len(results) == before:
            binding.questions.append(f'Which observable assertion should verify "{sentence}"?')
    for recipient in thank_you_recipients:
        greeting = re.compile(r"^(?:thank you|thanks)(?:\s*,\s*|\s+)" + re.escape(recipient) + r"(?=$|[.!?])", re.I)
        if not any(r["kind"] == "page_text_exact" and greeting.match(" ".join(r["expected"].split()))
                   for r in results):
            binding.questions.append(f'What exact visible message should thank {recipient}?')
    if len(results) == 1 and results[0]["kind"] == "checked" and len(binding.steps) == 1:
        result, step = results[0], binding.steps[0]
        if (step["element_id"] == result["element_id"]
                and step["action"] == ("check" if result["expected"] == "true" else "uncheck")):
            binding.questions.append("Checking the control performs that same state change. Which independent "
                                     "outcome should the tester verify, or which state transition should be tested?")
    if not results and binding.outcome_text and not binding.questions:
        binding.questions.append(f'What exact message or observable result should verify "{binding.outcome_text}"?')
    for kind in ("title", "url"):
        if len({result["expected"] for result in results if result["kind"] == kind}) > 1:
            binding.questions.append(f"Which single final browser {kind} should this case verify?")
    if len(results) > 6:
        binding.questions.append("Which six or fewer outcomes should this case verify?")
    if binding.questions:
        questions = list(dict.fromkeys(binding.questions))[:3]
        if binding.steps:
            matched = _matched_steps(binding.steps, selected)
            questions[0] = f"Matched actions: {matched}. {questions[0]}"
        return {"summary": "Clarify the goal before approving a case.", "cases": [], "clarifying_questions": questions}
    case = {
        "case_id": "c01", "name": f"Check the flow on {path}", "intent": intent,
        "steps": [{"action": "goto", "element_id": None, "value": path}, *binding.steps],
        "expected_results": results,
    }
    return {"summary": "Review the actions and their expected outcome.", "cases": [case], "clarifying_questions": []}


def _observed_result(kind: str, expected: str, sentence: str, element_id: str | None = None) -> dict:
    return {"kind": kind, "element_id": element_id, "expected": expected, "basis": "observed",
            "source": "requirement", "evidence": sentence, "question": None}


def _matched_steps(steps: list[dict], selected: list[dict]) -> str:
    by_id = {el["element_id"]: el for el in selected}
    labels = []
    for step in steps:
        element = by_id[step["element_id"]]
        label = element.get("accessible_name") or element.get("label_text") or step["element_id"]
        text = f'{step["action"]} {label}'
        if step["value"] is not None and not element.get("withheld") and element.get("attributes", {}).get("type") != "password":
            text += f' with {json.dumps(step["value"], ensure_ascii=False)}'
        labels.append(text)
    return ", then ".join(labels)


def answer(request: ProviderRequest) -> ProviderResult:
    """Use only the tester's quoted values and the data sent for this call."""
    started = time.perf_counter()
    context, block = request.prompt.split("\n<page_data>\n", 1)
    data = json.loads(block.removesuffix("\n</page_data>"))
    goal = json.loads(context.splitlines()[1].removeprefix("Tester's goal: "))
    if task_of(context) == "case_plan_revision":
        notes = {
            case_id: json.loads(note)
            for case_id, note in re.findall(r"^Feedback for (c[0-9]{2}): (.+)$", context, re.M)
        }
        result = revise_cases(data, notes, goal)
    else:
        prefix = "Tester's saved questions and answers: "
        requirements = next((json.loads(line[len(prefix):]) for line in context.splitlines() if line.startswith(prefix)), [])
        full_goal = "\n\n".join([goal, *[f'{item["question"]} {item["answer"]}' for item in requirements]])
        result = _propose(data, full_goal, requirements=requirements, original_goal=goal)
    text = json.dumps(result, ensure_ascii=False)
    inputs = estimate_tokens(request.system_instruction, request.prompt, json.dumps(request.response_schema))
    outputs = estimate_tokens(text)
    return ProviderResult(
        text, OFFLINE_MODEL, inputs, outputs, 0, inputs + outputs, (time.perf_counter() - started) * 1000, "STOP", provider_attempts=0
    )
