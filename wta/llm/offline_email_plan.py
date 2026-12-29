"""Turn answered inspector email questions into independent, grounded offline cases."""

import re

from wta.email_coverage import SCOPE_QUESTION, reviewed_samples, sample_scope
from wta.goal_outcomes import message_kind
from wta.llm.offline_questions import email_advice, email_message_question
from wta.plan_grounding import requirement_sentences, text_citation_sources


def _clarify(questions):
    return {"summary": "Clarify the remaining email requirement.", "cases": [], "clarifying_questions": questions}


def _usable(element):
    return element and element.get("visible") and element.get("enabled") and any(
        locator.get("unique") for locator in element.get("locators", [])
    )


def _extra_requirement(original):
    for index, sentence in enumerate(requirement_sentences(original)):
        plain = re.sub(r""""[^"]*"|'[^']*'""", '""', sentence)
        if re.fullmatch(r"(?:(?:use|test|check)\s+)?(?:only|just)\s+(?:these|the supplied|the listed)\s+"
                        r"(?:(?:two|three|\d+)\s+)?(?:examples|inputs|addresses)[.!]?", plain.strip(), re.I):
            continue
        if re.search(r"\b(?:domains?|corporate|allowlist|denylist|whitelist|blacklist)\b|\bonly\s+@", plain, re.I):
            return "Which allowed and disallowed domains, example addresses and visible outcomes verify the domain rule?"
        if re.search(r"\b(?:open|visit|navigate|redirect|download|upload|delete|purchase)\b|"
                     r"\balso\b|\b(?:and|then)\s+(?:click|fill|verify|check|show|go)\b", plain, re.I):
            return f'How should this additional requirement be tested alongside email format: "{sentence}"?'
        if index and not re.fullmatch(
            r"(?:(?:use|check|test)\s+)?(?:native (?:browser )?(?:validation|validity)(?: only)?|before submission|"
            r'after (?:submission|submitting)(?: the form)?|""(?:\s+and\s+"")?)'
            r"[.!]?|(?:for (?:the )?)?(?:valid|invalid|well-formed|malformed) (?:input|address)\b.*", plain.strip(), re.I,
        ):
            return f'What observable check should cover this additional requirement: "{sentence}"?'
    return ""


def _submitted_result(description, goal):
    """Accept a single affirmative visible message. Unmodeled clauses require clarification."""
    quoted = re.fullmatch(r'([^"]*)"([^"\n]+)"[\s.;,!]*', description.strip())
    if not quoted:
        return None
    before, literal = quoted.groups()
    if before.strip():
        ordinary = re.fullmatch(
            r"(?:(?:the|an?|email|address|input|entry|page|form|result|message|notice|text|receipt|confirmation|error|"
            r"should|must|will|it|he|she|they|user|tester|see|sees|show|shows|display|displays|read|reads|say|says|contain|contains|include|includes|"
            r"is|equal|equals|exact|exactly|following)\b[\s,:=]*)+", before.strip(), re.I)
        if not ordinary:
            return None
        kind = message_kind(literal, description)
        seeing = r"(?:(?:he|she|they|the (?:user|tester)) (?:should|must|will) )?see"
        if not kind and re.fullmatch(seeing, before.strip(), re.I):
            kind = "page_text_exact"
        if not kind:
            return None
    else:
        # A quoted answer directly to "What should the tester see?" names the complete message.
        kind = "page_text_exact"
    sources = [sentence for sentence in text_citation_sources(goal, literal) if description.strip(" ,;.") in sentence]
    if not sources:
        return None
    return {"kind": kind, "element_id": None, "expected": literal, "basis": "observed",
            "source": "requirement", "evidence": sources[0]}


def clarified_email_plan(elements, original, goal, requirements, path):
    history = {item["question"]: item["answer"] for item in requirements}
    advice = email_advice(original, elements, history)
    if not advice.answered:
        return None
    if advice.questions:
        return _clarify(advice.questions)
    if extra := _extra_requirement(original):
        return _clarify([extra])
    field = advice.target
    if not _usable(field) or not field.get("editable"):
        return _clarify(["Which visible, editable email field has a unique locator in Findings?"])
    native = advice.mode in {"native", "both"}
    submitted = advice.mode in {"submitted", "both"}
    attrs = field.get("attributes", {})
    if native and (attrs.get("type") != "email" or
                   any(key in attrs for key in ("pattern", "minlength", "maxlength", "readonly", "multiple"))):
        return _clarify(["Which native email field checks email syntax alone, or which visible result proves the format on this field?"])
    if submitted and not _usable(advice.submit):
        return _clarify(["Which visible, enabled submission button has a unique locator in Findings?"])

    given = advice.example_values
    scope = sample_scope(original, history)
    if scope == "unclear":
        return _clarify([SCOPE_QUESTION])
    samples, question = reviewed_samples(given, limited=scope == "limited", both=native and submitted)
    if question:
        return _clarify([question])
    cases = []
    for phase in (["native"] if native else []) + (["submitted"] if submitted else []):
        results = {}
        for sample in samples:
            category = sample.category
            validity = "valid" if category == "well-formed" else "invalid"
            target = field["element_id"]
            steps = [{"action": "goto", "element_id": None, "value": path},
                     {"action": "fill", "element_id": target, "value": sample.value}]
            if phase == "native":
                result = {"kind": "field_validity", "element_id": target, "expected": validity,
                          "basis": "observed", "source": "requirement", "evidence": requirement_sentences(original)[0]}
                name = f"Check native validity for the {category} email input"
            else:
                result = _submitted_result(advice.outcomes[category], goal)
                if result is None:
                    return _clarify([email_message_question(category)])
                steps.append({"action": "click", "element_id": advice.submit["element_id"], "value": None})
                name = f"Check the visible result after submitting the {category} email input"
            results[category] = (result["kind"], result["expected"])
            cases.append({"case_id": f"c{len(cases) + 1:02}", "name": f"{name}: {sample.partition}", "intent": sample.intent,
                          "steps": steps, "expected_results": [result]})
        if phase == "submitted" and len(set(results.values())) == 1 and len(results) > 1:
            return _clarify(["What observable difference after submission distinguishes the two email inputs?"])
    return {"summary": "Review the email examples and the outcomes specified in your saved answers.",
            "cases": cases, "clarifying_questions": []}
