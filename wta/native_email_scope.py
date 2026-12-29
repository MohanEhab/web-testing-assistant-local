"""Prepare an explicit field-only alternative to an unresolved form-submission requirement."""

import json
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from wta.clarification_review import uncertain_statements
from wta.email_coverage import EXAMPLES, EmailSample, partition_for, reviewed_samples, sample_scope
from wta.email_plan_review import native_email_category
from wta.models import (
    CasePlan, CasePlanAnswer, ElementFinding, Inspection, ModelCall, TestCase, TesterSession,
    call_payload, plan_question_applies,
)
from wta.plan_grounding import email_format_requirement, requirement_sentences


@dataclass(frozen=True)
class NativeEmailChoice:
    element_id: str
    label: str
    goal: str
    unknown_outcome: bool
    samples: tuple[EmailSample, ...]


def native_email_draft(plan_id: str, inspection: Inspection, choice: NativeEmailChoice) -> CasePlan:
    """A separate, unapproved draft made solely from the displayed field and examples."""
    path = urlsplit(inspection.final_url or inspection.url).path or "/"
    evidence = requirement_sentences(choice.goal)[0]
    cases = []
    for index, sample in enumerate(choice.samples, 1):
        cases.append(TestCase(
            case_id=f"c{index:02}", name=f"Check native email validity for {sample.partition}", intent=sample.intent,
            steps=[{"action": "goto", "value": path},
                   {"action": "fill", "element_id": choice.element_id, "value": sample.value}],
            expected_results=[{"kind": "field_validity", "element_id": choice.element_id,
                               "expected": "valid" if sample.category == "well-formed" else "invalid",
                               "source": "requirement", "basis": "observed", "evidence": evidence}],
        ))
    return CasePlan(plan_id=plan_id, inspection_id=inspection.inspection_id, goal=choice.goal, cases=cases)


def complete_native_email_examples(plan: CasePlan, inspection: Inspection, selected_ids: list[str]) -> int:
    """Supply missing standard fixtures for a grounded, native-only draft with no custom rules."""
    if plan.clarifying_questions or not plan.cases or len(plan.cases) >= 8 or len(selected_ids) != 1:
        return 0
    element = next((item for item in inspection.elements if item.element_id == selected_ids[0]), None)
    if (not element or element.tag != "input" or element.attributes.get("type") != "email"
            or not element.visible or not element.enabled or not element.editable
            or {"pattern", "minlength", "maxlength", "multiple", "readonly"} & element.attributes.keys()):
        return 0
    if not plan.goal.strip():
        return 0
    evidence, *extra = requirement_sentences(plan.goal)
    instruction = re.fullmatch(r"(?:check|test|verify|validate) (?:the )?native (?:browser |html )?email "
                               r"(?:format(?: validity)?|syntax)(?: (?:in|on|for) (?:the )?([\w -]+?))? "
                               r"(?:before (?:form )?submi(?:ssion|tting)|without submitting)[.!]?", evidence, re.I)
    names = {name.casefold() for name in (element.element_id, element.accessible_name, element.label_text) if name}
    if (not instruction or (instruction[1] and instruction[1].casefold() not in names)
            or extra not in ([], ["Do not click Sign in."])):
        return 0
    route = urlsplit(inspection.final_url or inspection.url).path or "/"
    partitions: dict[str, set[str]] = {"well-formed": set(), "malformed": set()}
    for case in plan.cases:
        if case.status != "active" or len(case.steps) != 2 or len(case.expected_results) != 1:
            return 0
        navigate, fill = case.steps
        result, = case.expected_results
        if (navigate.action != "goto" or navigate.value != route or fill.action != "fill"
                or fill.element_id != element.element_id or not fill.value or not fill.value.isascii()
                or fill.value != fill.value.strip() or result.kind != "field_validity"
                or result.element_id != element.element_id or result.basis != "observed"
                or result.source != "requirement"):
            return 0
        category = native_email_category(fill.value)
        if result.expected != ("valid" if category == "well-formed" else "invalid"):
            return 0
        partitions[category].add(partition_for(fill.value, category))

    additions = []
    for sample in EXAMPLES:
        present = partitions[sample.category]
        if len(present) < 2 and sample.partition not in present:
            additions.append(sample)
            present.add(sample.partition)
    if len(plan.cases) + len(additions) > 8:
        return 0
    first = plan.cases[0]
    used = {case.case_id for case in plan.cases}
    available = (f"c{number:02}" for number in range(1, 100) if f"c{number:02}" not in used)
    for sample in additions:
        plan.cases.append(TestCase(
            case_id=next(available), name=f"Check native email validity for {sample.partition}", intent=sample.intent,
            steps=[first.steps[0].model_copy(), first.steps[1].model_copy(update={"value": sample.value})],
            expected_results=[first.expected_results[0].model_copy(update={
                "expected": "valid" if sample.category == "well-formed" else "invalid", "evidence": evidence,
            })],
        ))
    return len(additions)


_OUTCOME = re.compile(r"\b(?:redirects?|redirection|destination|url|message|feedback|outcome|confirmation|success|"
                      r"happens?|appear|see|displayed|shows?|shown|result|land|navigate)\b", re.I)
_LABELLED_INPUTS = re.compile(
    r"(?:^|[.!?;\n])\s*(?:try|use|test)\s+([\w@.+-]+(?:(?:,\s*|\s+and\s+)[\w@.+-]+)*)"
    r"\s+as\s+(?:a\s+|an\s+)?(invalid|malformed|valid|well[- ]formed)\s+(?:examples?|inputs?|addresses)\b",
    re.I,
)
_INPUT_EXAMPLE = re.compile(
    r"\b(invalid|malformed|valid|well[- ]formed)\s+(?:e-?mail(?:\s+(?:address|input|format))?|address|input)s?"
    r',?\s+(?:like|such as|for example|e\.g\.),?\s+("[\w@.+-]+"|[\w@.+-]+)(?=[\s.,;!?)]|$)', re.I,
)
_QUOTED = re.compile(r"""(?<!\w)(?:"[^"\n]*"|'[^'\n]*'(?!\w)|“[^”\n]*”|‘[^’\n]*’)""")


def _input_token(match: re.Match) -> str:
    """Only a single literal can be the input after a label. Discard quoted UI sentences."""
    value = match[0][1:-1]
    return f'"{value}"' if re.fullmatch(r"[\w@.+-]+", value) else " "


def is_success_outcome_question(question: str) -> bool:
    if re.search(r"\b(?:defer|narrow|field[- ]only|native (?:field|browser))\b", question, re.I):
        return False
    if re.search(r"\b(?:invalid|malformed|incorrect|rejected|bad|wrong|failure|failed|unsuccessful|both)\b|"
                 r"\bnot\s+(?:valid|accepted|successful)\b", question, re.I):
        return False
    return bool(_OUTCOME.search(question) and re.search(
        r"\b(?:success(?:ful(?:ly)?)?|valid|well[- ]formed|accepted|correctly formatted)\b", question, re.I))


def unknown_submission_outcome(question: str, answer: str) -> bool:
    """Recognize a tester explicitly saying they cannot supply the requested application outcome."""
    return bool(is_success_outcome_question(question) and uncertain_statements(answer))


def _unknown_success(goal: str, answers: dict[str, str]) -> bool:
    # A later, concrete answer to a success question supersedes uncertainty in the goal.
    for question, answer in reversed(answers.items()):
        if is_success_outcome_question(question):
            return unknown_submission_outcome(question, answer)
        if any(is_success_outcome_question(part) for part in uncertain_statements(answer)):
            return True
    return any(is_success_outcome_question(part) for part in uncertain_statements(goal))


def native_email_field(elements: list[ElementFinding]) -> ElementFinding | None:
    """A native-only alternative needs one suitable email input in the reviewed selection."""
    fields = [e for e in elements if e.tag == "input" and e.attributes.get("type", "").lower() == "email"]
    if len(fields) != 1:
        return None
    field = fields[0]
    if (not field.visible or not field.enabled or not field.editable or not any(loc.unique for loc in field.locators)
            or field.attributes.keys() & {"pattern", "multiple", "minlength", "maxlength", "readonly"}):
        return None
    return field


def native_email_choice(inspection: Inspection, session: TesterSession, call: ModelCall | None) -> NativeEmailChoice | None:
    if not call or call.inspection_id != inspection.inspection_id or not email_format_requirement(session.goal):
        return None
    if call.purpose == "case_plan" and plan_question_applies(call, session):
        reply = call_payload(call, CasePlanAnswer)
    elif (call.purpose == "suggest" and call.goal.strip() == session.goal.strip()
          and set(call.element_ids) == set(session.selected_element_ids)):
        reply = call.response
    else:
        return None
    # A partial proposal may omit both the malformed cases and the question.
    if not reply or not (reply.clarifying_questions or (isinstance(reply, CasePlanAnswer) and reply.cases)):
        return None

    field = native_email_field([e for e in inspection.elements if e.element_id in session.selected_element_ids])
    if field is None:
        return None

    # Page setup needs the question predicate, but only a scoped choice needs model helpers.
    from wta.llm.offline_questions import email_input_examples
    from wta.llm.prompt import answered_clarifications

    answers = {c.question: c.answer for c in answered_clarifications(session.clarifications, session.goal)}
    samples = email_input_examples(session.goal, direct=False)
    for question, answer in answers.items():
        # An uncertain outcome is not an uncertain input. Preserve explicitly labelled
        # examples in mixed answers, without treating quoted response copy as test data.
        if _OUTCOME.search(question) or uncertain_statements(answer):
            plain = _QUOTED.sub(_input_token, answer)
            for inputs, label in _LABELLED_INPUTS.findall(plain.replace('"', "")):
                category = "malformed" if label.lower() in {"invalid", "malformed"} else "well-formed"
                for value in re.split(r",\s*|\s+and\s+", inputs, flags=re.I):
                    if not email_input_examples(json.dumps(value), direct=False).get(category):
                        return None  # Don't offer to silently reverse a stated expectation.
                    samples.setdefault(category, []).append(value)
            for label, value in _INPUT_EXAMPLE.findall(plain):
                value = value.rstrip(".")
                if not value.startswith('"') and not any(char in value for char in "@."):
                    continue  # 'like the one above' is not an input.
                value = value.strip('"')
                category = "malformed" if label.lower() in {"invalid", "malformed"} else "well-formed"
                if not email_input_examples(json.dumps(value), direct=False).get(category):
                    return None
                samples.setdefault(category, []).append(value)
            continue
        if not re.search(r"\b(?:examples?|samples?|inputs?|values?|formats?|addresses)\b", question, re.I):
            continue
        # A format illustration describes the rule. Only concrete inputs belong in the preview.
        answer = re.sub(r"\bin the format (?:of )?\S+@\S+", "", answer, flags=re.I)
        for category, values in email_input_examples(answer, direct=True).items():
            samples.setdefault(category, []).extend(values)
    values = list(dict.fromkeys(value for group in samples.values() for value in group))
    scope = sample_scope(session.goal, answers)
    if scope == "unclear" or (scope == "limited" and not values):
        return None
    goal = f"Check native browser email format validity before submission on {field.element_id}."
    if values:
        instruction = "Only test these examples" if scope == "limited" else "Include these examples"
        goal += " " + instruction + ": " + ", ".join(json.dumps(v, ensure_ascii=False) for v in values) + "."
    proposed, problem = reviewed_samples(samples, limited=scope == "limited", both=False)
    if problem:
        return None
    selected = [sample for sample in proposed if sample.supplied]
    if scope == "general":
        for category in ("well-formed", "malformed"):
            partitions = {s.partition for s in selected if s.category == category}
            for sample in proposed:
                if len(partitions) >= 2:
                    break
                if sample.category == category and sample.partition not in partitions:
                    selected.append(sample)
                    partitions.add(sample.partition)
        goal += (" Include representative examples from at least two distinct well-formed and two distinct malformed"
                 " email format categories, using native field validity only.")
        for category in ("well-formed", "malformed"):
            examples = [json.dumps(s.value, ensure_ascii=False) for s in selected if s.category == category]
            goal += f" Fill and check native validity for each {category} example: {', '.join(examples)}."
    if len(goal) > 2000:
        return None
    # A path-only draft must not silently drop a stateful URL or predict browser
    # normalization for input outside this small, single-address fixture set.
    url = urlsplit(inspection.final_url or inspection.url)
    if (url.query or url.fragment or url.path.startswith("//") or "\\" in url.path
            or any(not s.value.isascii() or native_email_category(s.value) != s.category for s in selected)):
        selected = []
    return NativeEmailChoice(field.element_id, field.accessible_name or field.label_text or field.element_id,
                             goal, _unknown_success(session.goal, answers), tuple(selected))
