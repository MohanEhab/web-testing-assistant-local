"""Clarify ordinary email-format goals using observed controls and the tester's own answers."""

import re
from dataclasses import dataclass, field

from wta.llm.grounding import ids_in_text


@dataclass
class EmailAdvice:
    questions: list[str] = field(default_factory=list)
    target: dict | None = None
    submit: dict | None = None
    mode: str = ""
    examples: dict[str, str] = field(default_factory=dict)
    example_values: dict[str, list[str]] = field(default_factory=dict)
    outcomes: dict[str, str] = field(default_factory=dict)
    answered: bool = False


def label(element: dict) -> str:
    name = element.get("accessible_name") or element.get("label_text")
    eid = element["element_id"]
    return f"{name} ({eid})" if name and not ids_in_text(name) else eid


def meaningful(text: str) -> bool:
    return bool(text.strip()) and not re.search(
        r"\b(?:not sure|unsure|don.t know|unknown|undecided|no idea|maybe)\b|^(?:yes|no|ok|n/a)[.!?]?$",
        text.strip(), re.I,
    )


def _mode(text: str) -> str:
    if not meaningful(text):
        return ""
    native = re.search(r"\bnative\b|\bbrowser (?:field|validity|validation)|\b(?:before|without) "
                       r"(?:submi\w+|clicking|pressing|signing in)", text, re.I)
    after = re.search(r"\b(?:after|on|upon) (?:submi\w+|clicking|pressing|sign(?:ing)? in)|\bserver[- ]side\b|"
                      r"\bpost[- ]submission\b|^(?:form )?submi(?:t|ssion)[.! ]*$", text, re.I)
    if native and re.search(r"\b(?:not|no|skip)\s+(?:the\s+)?(?:native|browser)", text, re.I):
        native = None
    if native and after:
        return "both" if re.search(r"\bboth\b|\band\b", text, re.I) else ""
    return "native" if native else "submitted" if after else ""


def _choose(choices, goal, history, question):
    if len(choices) == 1:
        return choices[0]
    answer = history.get(question, "")
    for text in (answer, goal):
        named = [e for e in choices if any(re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", text, re.I)
                                             for name in (e.get("accessible_name"), e["element_id"]) if name)]
        if len(named) == 1:
            return named[0]
    return None


_DOMAIN_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_ADDRESS = re.compile(rf"[a-z0-9.!#$%&'*+/=?^_\x60{{|}}~-]+@{_DOMAIN_LABEL}(?:\.{_DOMAIN_LABEL})*", re.I | re.ASCII)
_QUOTED = re.compile(r"""["']([^"'\n]+)["']""")


def concerns_email_format(goal: str) -> bool:
    plain = _QUOTED.sub(" ", goal)
    return bool(re.search(r"\be-?mail(?:\s+(?:address(?:es)?|field|input))?\s+(?:format|syntax|validity|validation)\b|"
                          r"\b(?:valid|invalid|malformed|well[- ]formed)\s+e-?mails?\b|"
                          r"\b(?:validate|validating|validation of|format of|syntax of)\s+(?:the\s+|an?\s+)?e-?mail\b|"
                          r"\be-?mail\b[^.!?]{0,40}\b(?:is|are|must be|should be)\s+(?:valid|well[- ]formed)\b",
                          plain, re.I))


def email_input_examples(text: str, *, direct: bool) -> dict[str, list[str]]:
    """Recognize concrete literal examples, never classify arbitrary prose as a malformed address."""
    examples = {}
    # Quoted UI copy can itself look like an address. Only read the input clause of a goal.
    text = re.split(r"\b(?:show(?:s)?|display(?:s)?|reads?|says?|visible message)\b", text, maxsplit=1, flags=re.I)[0]
    literals = _QUOTED.findall(text)
    quoted = set(literals)
    unquoted = _QUOTED.sub(" ", text)
    literals.extend(token.strip(".,;()") for token in re.findall(r"[^\s,:;()]+@[^\s,:;()]*", unquoted))
    if direct:
        # A reply can confirm the scope and list examples in the same sentence.
        # Ignore bare acknowledgments and scope choices, keeping quoted inputs like "Yes".
        clauses = re.split(r"\s+(?:and|or|then|versus|vs\.?)\s+|[,;\n]", text.strip(" ."), flags=re.I)
        literals.extend(clause for clause in clauses if not re.fullmatch(
            r"(?:yes|no|ok(?:ay)?|sure|correct|please|thanks|yep|nope|not sure|maybe|"
            r"(?:use\s+)?(?:native|browser|html5?|default))[.!?]*",
            clause.strip(), re.I))
    else:
        literals.extend(re.findall(r"\b(?:malformed|invalid)\s+(?:input\s+|address\s+)?"
                                   r"(?:is\s+|=\s*|:\s*)?([\w@.+-]+)", text, re.I))
    prose = {"valid", "invalid", "email", "input", "address", "and", "example", "addresses", "format", "only",
             "is", "one", "examples", "should", "then", "use", "versus", "emails", "e-mails", "dots", "numbers",
             "letters", "symbols", "digits", "formats"}
    for literal in literals:
        value = re.sub(r"^(?:use|valid|invalid|well-formed|malformed)[:\s]+", "", literal.strip(), flags=re.I)
        value = value.strip(' "\'')
        if _ADDRESS.fullmatch(value):
            category = "well-formed"
        elif re.fullmatch(r"[\w.+@-]+", value) and (value in quoted or value.casefold() not in prose):
            category = "malformed"
        else:
            continue
        samples = examples.setdefault(category, [])
        if value not in samples:
            samples.append(value)
    return examples


def _outcome(text: str) -> bool:
    return meaningful(text) and bool(re.search(r"\b(?:show|display|open|redirect|navigate|remain|stay|"
                                               r"disable|enable|visible|hidden|says?|reads?)\b", text, re.I))


def email_message_question(category: str) -> str:
    return (f"For the {category} input after submission, which complete message should appear, "
            "or which quoted words should the visible message contain?")


def _outcome_description(text: str) -> str:
    """Keep the exact instruction. Drop only separate sentences explaining the test evidence."""
    quoted = _QUOTED.search(text)
    if quoted is None:
        return text.strip()
    tail = text[quoted.end():].strip(" .;!\r\n\t")
    if not tail:
        return text.strip()
    comments = re.split(r"(?<=[.!?])\s+|\n+", tail)
    for comment in comments:
        if not re.fullmatch(
            r"(?:(?:these|those) are the (?:actual|exact|real) messages?"
            r"(?: (?:displayed|shown|used)(?: (?:by|on|in) (?:the |our )?(?:demo |test )?"
            r"(?:website|site|app|page|form|application))?)?"
            r"|(?:your (?:reasoning|assessment|interpretation) is (?:correct|right)[,;]?\s*(?:but|and)\s+)?"
            r"(?:providing|using|recording|specifying) (?:precise|exact|accurate) (?:messages|expected results|wording) "
            r"(?:allows|helps|enables) (?:the |our )?(?:generated )?tests? (?:to )?"
            r"(?:verify|check|assert) (?:the )?(?:behaviou?r|result|outcome)s? (?:accurately|precisely)"
            r"|your (?:reasoning|assessment|interpretation) is (?:correct|right)"
            r"|(?:this|that) (?:makes|keeps) (?:the |our )?tests? (?:more )?accurate)[.!]?",
            comment.strip(), re.I,
        ):
            return text.strip()
    return text[:quoted.end()].strip()


def _stated_outcomes(text: str, *, direct: bool = False) -> dict[str, str]:
    """Each outcome must belong to its own explicitly labeled input category."""
    masked = _QUOTED.sub(lambda match: " " * len(match[0]), text)
    markers = list(re.finditer(r"\b(well[- ]formed|valid|accepted|malformed|invalid|rejected)\b", masked, re.I))
    result = {}
    conflicts = set()
    for i, marker in enumerate(markers):
        clause = text[marker.end():markers[i + 1].start() if i + 1 < len(markers) else None]
        if _outcome(clause) or (direct and meaningful(clause) and _QUOTED.search(clause)):
            kind = "malformed" if marker[1].lower() in {"invalid", "malformed", "rejected"} else "well-formed"
            description = _outcome_description(re.sub(
                r"\b(?:for the|for an?|for|and)\s*$", "", clause, flags=re.I).strip(" ,;:"))
            if kind in result and description != result[kind]:
                conflicts.add(kind)
            result[kind] = description
    for kind in conflicts:
        del result[kind]
    return result


def email_advice(goal: str, elements: list[dict], history: dict[str, str]) -> EmailAdvice:
    advice = EmailAdvice()
    fields = [e for e in elements if e.get("tag") == "input" and
              (e.get("attributes", {}).get("type") == "email" or
               re.search(r"\be-?mail\b", e.get("accessible_name") or "", re.I))]
    choices = ", ".join(map(label, fields))
    choose = f"Which email field should be tested among {choices}?" if fields else "Which email field can you select in Findings?"
    advice.answered = choose in history
    target = advice.target = _choose(fields, goal, history, choose)
    if not target:
        advice.questions.append(choose)
        return advice
    field_name = label(target)
    buttons = [e for e in elements if e.get("attributes", {}).get("type") == "submit"
               or ((e.get("role") == "button" or e.get("tag") == "button") and
                   (e.get("accessible_name") or "").casefold() and
                   (e.get("accessible_name") or "").casefold() in goal.casefold())]
    button_question = ("Which submission control should be used among " + ", ".join(map(label, buttons)) + "?"
                       if buttons else "Which button submits this form? Select it in Findings.")
    button = advice.submit = _choose(buttons, goal, history, button_question)
    submit = label(button) if button else "submitting the form"
    scope = f"Should this check browser validation of {field_name} before submission, or the result after {submit}?"
    scope_answer = history.get(scope, "")
    advice.answered |= scope in history or button_question in history
    short_scope = {"before": "native", "after": "submitted", "both": "both"}
    advice.mode = short_scope.get(scope_answer.strip(" .!").casefold()) or _mode(scope_answer) or _mode(goal)
    if re.fullmatch(r"both(?: checks)?[.! ]*", scope_answer, re.I):
        advice.mode = "both"

    def examples(kinds):
        return f"Which {' and '.join(kinds)} input should be entered in {field_name}?"

    def outcome(kinds):
        return f"What should the tester see after {submit} for the {' and '.join(kinds)} input?"

    categories = ["well-formed", "malformed"]
    samples = advice.example_values
    samples.update(email_input_examples(goal, direct=False))
    samples.update(email_input_examples(scope_answer, direct=False))
    outcomes = advice.outcomes
    outcomes.update(_stated_outcomes(goal))
    outcomes.update(_stated_outcomes(scope_answer))
    groups = (categories, categories[:1], categories[1:])
    sample_questions = {examples(kinds): kinds for kinds in groups}
    outcome_questions = {outcome(kinds): kinds for kinds in groups}
    outcome_questions.update({email_message_question(kind): [kind] for kind in categories})
    attempted = False
    for question, value in history.items():
        if question in sample_questions:
            advice.answered = True
            for kind in sample_questions[question]:
                samples.pop(kind, None)
            if meaningful(value):
                samples.update(email_input_examples(value, direct=True))
                advice.mode = advice.mode or _mode(value)
                outcomes.update(_stated_outcomes(value))
        if question in outcome_questions:
            advice.answered = attempted = True
            kinds = outcome_questions[question]
            for kind in kinds:
                outcomes.pop(kind, None)
            stated = _stated_outcomes(value, direct=True)
            if stated:
                outcomes.update(stated)
            elif len(kinds) == 1:
                if meaningful(value) and _QUOTED.search(value):
                    outcomes[kinds[0]] = _outcome_description(value)
    advice.examples = {kind: values[0] for kind, values in samples.items()}
    if not advice.mode:
        advice.questions.append(scope)
    elif advice.mode in {"submitted", "both"} and not button:
        advice.questions.append(button_question)
    missing = [kind for kind in categories if kind not in samples]
    if missing:
        advice.questions.append(examples(missing))
    if advice.mode in {"submitted", "both"}:
        missing = [kind for kind in categories if not _QUOTED.search(outcomes.get(kind, ""))]
        if missing:
            if attempted and len(missing) == 2:
                advice.questions.append(email_message_question("malformed"))
            else:
                advice.questions.append(outcome(missing))
    return advice
