"""Provider-independent approval checks for representative email-format cases."""

import re

from wta.case_count import case_count_note
from wta.codeshape import blocked_submit_field
from wta.email_coverage import EXAMPLES, SCOPE_QUESTION, partition_for, sample_scope
from wta.goal_outcomes import UNCERTAIN_OUTCOME, message_kind

_ADDRESS = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_\x60{|}~-]+@"
                      r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
                      r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*")
_LABELED_EXAMPLES = re.compile(
    r'^ *(well-formed|malformed) examples: ("[^"\r\n]+"(?:, *"[^"\r\n]+")*)\.? *$', re.I | re.M,
)
_SUBMISSION_RESULTS = frozenset({"page_text", "page_text_exact", "text", "contains_text", "url", "visible",
                                "hidden", "enabled", "disabled", "checked", "count"})


def native_email_category(value: str) -> str:
    return "well-formed" if _ADDRESS.fullmatch(value) else "malformed"


_QUOTED_LITERAL = re.compile(r"""(?<!\w)(?:"[^"]*"|'[^']*'(?!\w)|“[^”]*”|‘[^’]*’|«[^»]*»)""")
_BUTTON = r"log[ -]?in|sign[ -]?in|submit|e\d{3,}"
_SUBMIT_ACTION = re.compile(
    r"\b(?:click(?:ing)?|press(?:ing)?|tap(?:ping)?|hit(?:ting)?)\s+(?:on\s+)?(?:the\s+)?"
    rf"(?:(?:button|link)\s+)?({_BUTTON})\b"
    r"|\b(?:after|upon|on)\s+submi(?:tting|ssion|t)\b|\bsubmit (?:the |this )?(?:login )?form\b", re.I)
_SKIP_SUBMIT = re.compile(
    r"\b(?:not|don['’]t|never|without|no|avoid|skip)\s+(?:any |the )?submi\w*\b"
    r"|\b(?:field[- ]only|before submission only|only before submission)\b", re.I)
_NEGATED_ACTION = re.compile(
    r"\b(?:not|don['’]t|never|without|no|avoid|skip|before)\s+(?:ever\s+)?$", re.I)
_SCOPE_QUESTION = "should this check browser validation"
_PASSWORD = re.compile(
    r"\b(?:(?:fill(?: in)?|enter|use|with)\s+(?:e-?mail(?: address)? and )?(?:(?:a|the|any)\s+)?"
    r"(?:(?:random|dummy|test|wrong|incorrect)\s+)?|(?:random|dummy|test)\s+)password\b", re.I)


def _submission_target(goal: str) -> str | None:
    """Return the requested button, an empty string for generic submit, or None.

    Only tester text can supply an action or a target. A narrow answer about a
    malformed example does not replace the workflow for the entire suite.
    """
    original, history = _user_requirements(goal)
    target = None
    for question, answer in [("", original), *history.items()]:
        text = _QUOTED_LITERAL.sub(
            lambda m: m[0][1:-1] if re.fullmatch(_BUTTON, m[0][1:-1], re.I) else " ", answer)
        if question.casefold().startswith(_SCOPE_QUESTION):
            short = text.strip(" .!").casefold()
            if short in {"before", "before submission", "native", "native browser field validity",
                         "native validity", "browser validation only"}:
                target = None
                continue
            if short in {"after", "submit", "submission", "both", "both checks"} and target is None:
                target = ""
        if _SKIP_SUBMIT.search(text):
            target = None
            continue
        for action in _SUBMIT_ACTION.finditer(text):
            if _NEGATED_ACTION.search(text[:action.start()]):
                target = None
            elif action[1] or target is None:
                target = action[1] or ""
    return target


def requests_submission(goal: str) -> bool:
    return _submission_target(goal) is not None


def _submission_buttons(inspection, named):
    def normalized(name):
        return re.sub(r"[-\s]", "", name or "").casefold()

    buttons = [e for e in inspection.elements if e.tag == "button" or e.role == "button"
               or e.attributes.get("type") == "submit"]
    if named:
        matches = {e.element_id for e in buttons if named.lower() == e.element_id
                   or normalized(e.accessible_name or e.label_text or e.text) == normalized(named)}
        if not matches and normalized(named) in {"login", "signin"}:
            aliases = {e.element_id for e in buttons if e.attributes.get("type") == "submit"
                       and normalized(e.accessible_name or e.label_text or e.text) in {"login", "signin"}}
            if len(aliases) == 1:
                return aliases
        if matches or named.lower() != "submit":
            return matches
    # Prefer actual submit controls over unrelated toggles when the tester names no button.
    submit = {e.element_id for e in buttons if e.attributes.get("type") == "submit"}
    return submit or {e.element_id for e in buttons}


def _requires_password(original, history):
    needed = False
    for text in [original, *history.values()]:
        text = _QUOTED_LITERAL.sub(" ", text)
        for match in _PASSWORD.finditer(text):
            needed = not _NEGATED_ACTION.search(text[:match.start()])
        if re.search(r"\b(?:leave (?:the )?password (?:empty|blank)|without (?:a )?password)\b", text, re.I):
            needed = False
    return needed


def submission_scope_notes(plan, inspection) -> list[str]:
    """Check the requested action independently of the actions a model happened to return."""
    from wta.mixed_email_review import mixed_email_notes

    if (mixed := mixed_email_notes(plan, inspection)) is not None:
        return mixed
    named = _submission_target(plan.goal)
    if named is None or not email_format_requirement(plan.goal):
        return []
    original, history = _user_requirements(plan.goal)
    instruction = _QUOTED_LITERAL.sub(" ", original)
    if not (asks_for_email_pattern(instruction) or re.search(
            r"\b(?:format(?:s|ting)?|fromat|syntax|malformed|well[- ]formed)\b|\b(?:in)?valid e-?mails?\b",
            instruction, re.I)):
        return []
    if set(_declared_phases(original, history)) == {"native", "submitted"}:
        return []  # Mixed suites have separate coverage checks for each phase.
    buttons = _submission_buttons(inspection, named)
    emails = {e.element_id for e in inspection.elements if e.tag == "input" and
              (e.attributes.get("type") == "email" or (e.accessible_name or "").lower() in {"email", "email address"})}
    passwords = {e.element_id for e in inspection.elements if e.attributes.get("type") == "password"}
    needs_password = _requires_password(original, history)
    notes = []
    active = [case for case in plan.cases if case.status == "active"]
    if note := case_count_note(plan):
        notes.append(note)
    checked = 0
    for case in active:
        fills = [i for i, step in enumerate(case.steps) if step.action == "fill" and step.element_id in emails]
        if not fills:
            continue
        checked += 1
        clicks = [i for i, step in enumerate(case.steps) if step.action == "click" and step.element_id in buttons]
        if not clicks or clicks[-1] < fills[-1]:
            notes.append(f"{case.case_id}: click {named or 'the submit button'} after filling the form. "
                         "Checking a field alone misses the requested submission.")
        elif needs_password and not any(
                next((s.value for s in reversed(case.steps[:clicks[-1]])
                      if s.action == "fill" and s.element_id == eid), None) for eid in passwords):
            notes.append(f"{case.case_id}: enter the requested test password before submitting.")
    if active and not checked:
        notes.append("Enter an email address before submitting the form.")
    return notes


def _user_requirements(goal):
    original, *saved = goal.split("\n\n")
    history = {}
    for entry in saved:
        if entry.startswith("Change request (all)\n"):
            history["Change request (all)"] = entry.partition("\n")[2].strip()
            continue
        question, separator, answer = entry.partition("? ")
        if separator:
            history[question + "?"] = answer.strip()
    return original, history


def _visible_result(description):
    literal = re.search(r'"([^"\n]+)"', description)
    if not literal:
        return None
    kind = message_kind(literal[1], description)
    if not kind and description.strip() == literal[0]:
        kind = "page_text_exact"
    return (kind, literal[1]) if kind else None


def _mask_values(text: str) -> str:
    """Preserve offsets and delimiters but never treat value contents as instructions."""
    return re.sub(r'"([^"\n]*)"', lambda match: '"' + ' ' * len(match[1]) + '"', text)


_INPUT_CLASS = r'(?:valid|invalid|accept|reject)\s+(?:(?:only|just)\s+)?(?=")'
_INPUT_END = re.compile(
    r"\b(?:sees?|shows?|displays?|messages?|confirmation|receipt|clicks?|press(?:es)?)\b", re.I,
)
_NEXT_CLASS = re.compile(
    rf"(?:[.!?;]\s+|\n+)(?:(?:(?:the\s+)?browser|it)\s+(?:should|must)\s+)?{_INPUT_CLASS}", re.I,
)


def _declared_inputs(texts):
    supplied = set()
    for text in texts:
        # A quoted message or button label can itself resemble an address. Resume
        # only when a new clause explicitly declares another class of examples.
        masked = _mask_values(text)
        start = 0
        while True:
            boundary = _INPUT_END.search(masked, start)
            values = text[start:boundary.start()] if boundary else text[start:]
            supplied.update(re.findall(r'"([^"\n]+)"', values))
            if not boundary or not (following := _NEXT_CLASS.search(masked, boundary.end())):
                break
            start = following.end()
    return supplied


def _declared_outcomes(texts):
    outcomes = {}
    for text in texts:
        masked = re.sub(r'"[^"]*"', lambda m: " " * len(m[0]), text)
        markers = list(re.finditer(r"\b(valid|invalid|well-formed|malformed)\s+(?:input|address)\b", masked, re.I))
        for i, match in enumerate(markers):
            end = markers[i + 1].start() if i + 1 < len(markers) else len(text)
            clause = text[match.end():end]
            if (clause.count('"') == 2 and not UNCERTAIN_OUTCOME.search(masked[match.end():end])
                    and (oracle := _visible_result(clause))):
                category = "well-formed" if match[1].lower() in {"valid", "well-formed"} else "malformed"
                outcomes.setdefault(category, set()).add(oracle)
    return {kind: next(iter(values)) for kind, values in outcomes.items() if len(values) == 1}


def _declared_phases(original, history):
    # Only enforce a phase when the tester clearly named it. Other language stays with the planner and review.
    scope = next((answer for question, answer in history.items()
                  if question.startswith("Should this check browser validation")), original)
    short = scope.strip().casefold().strip(".!")
    if short in {"both", "both checks"}:
        return ["native", "submitted"]
    pre_click = re.sub(r"\bnative (?:browser )?validation (?:(?:must|should|will) )?"
                       r"(?:blocks?|prevents?|stops?)\b", "", scope, flags=re.I)
    submitted = short == "after" or bool(re.search(r"\b(?:after|upon|on) (?:submi|clicking|pressing|tapping)", scope, re.I))
    native = (short == "before" or bool(re.search(r"\bbefore (?:submi|clicking|pressing|tapping|and after)", pre_click, re.I))
              or bool(re.search(r"\bnative\b", pre_click, re.I) and (not submitted or "both" in short)))
    return (["native"] if native else []) + (["submitted"] if submitted else [])


def asks_for_email_pattern(instruction: str) -> bool:
    return bool(re.search(r"\be-?mail(?: address)? (?:regex|regular expression)\b|"
                          r"\b(?:regex|regular expression) for (?:an? )?e-?mails?\b", instruction, re.I))


def email_format_requirement(goal: str) -> str:
    """Identify an email syntax requirement without inferring submission or server behavior."""
    requirement = goal.strip().partition("\n")[0].strip()
    # A typed fixture or a quoted error message can mention "invalid email" without
    # asking for a native email-format test.
    instruction = _QUOTED_LITERAL.sub(" ", requirement)
    if not re.search(r"\be-?mails?\b", instruction, re.I):
        return ""
    if asks_for_email_pattern(instruction):
        return requirement
    # A valid email can be a prerequisite for testing a password failure.
    # Keep independent format checks, including those in a following sentence.
    instruction = re.sub(
        r"\b(?:a\s+)?(?:valid|well[- ]formed)\s+e-?mail(?: address)?\s+(?:and|with)\s+"
        r"(?:(?:an?|the)\s+)?(?:wrong|incorrect|invalid|bad)\s+password\b",
        "credentials", instruction, flags=re.I,
    )
    if not re.search(r"\b(format(?:s|ted|ting)?|fromat|syntax|valid(?:ate|ation)?|invalid|malformed|well[- ]formed)\b",
                     instruction, re.I):
        return ""
    return requirement


class RepeatedFormat(str):
    """A safe diagnostic containing only case IDs and controlled category names."""


def email_coverage_notes(plan, inspection):
    from wta.mixed_email_review import mixed_email_notes

    if (mixed := mixed_email_notes(plan, inspection)) is not None:
        return mixed
    missing = submission_scope_notes(plan, inspection)
    if missing and _submission_target(plan.goal):
        return missing
    # Preserve category-specific explanations for generic submission requirements.
    return _format_coverage_notes(plan, inspection) or missing


def _format_coverage_notes(plan, inspection):
    original, history = _user_requirements(plan.goal)
    # A specific required/empty-field test may mention email validation without asking for a format suite.
    instruction = re.sub(r'"[^"]*"', "", original)
    if not asks_for_email_pattern(instruction) and not re.search(
            r"\b(?:format(?:s|ting)?|fromat|syntax|generally)\b|\b(?:malformed|well[- ]formed|invalid|valid)\s+"
            r"e-?mails?(?:\s+addresses)?\b", instruction, re.I):
        return []
    # Address allowlists, registration rules and custom patterns need their own tester-defined oracle.
    if re.search(r"\b(?:allowlist|denylist|corporate|registered|domain|domains|pattern|unicode|international)\b",
                 re.sub(r'"[^"]*"', "", original), re.I):
        return []
    scope = sample_scope(original, history)
    if scope == "unclear":
        return [SCOPE_QUESTION]
    ids = {s.element_id for case in plan.cases if case.status == "active" for s in case.steps}
    elements = [el for el in inspection.elements if el.element_id in ids]
    fields = [el for el in elements if el.tag == "input" and
              (el.attributes.get("type") == "email" or (el.accessible_name or "").lower() in {"email", "email address"})]
    if len(fields) != 1:
        return []
    field = fields[0]
    if any(key in field.attributes for key in ("pattern", "minlength", "maxlength", "multiple")):
        return []
    target = field.element_id
    buttons = {el.element_id for el in elements if el.tag == "button" or el.role == "button" or
               el.attributes.get("type") == "submit"}
    expected = _declared_outcomes([original, *history.values()])
    explicit = {kind: set() for kind in ("well-formed", "malformed")}
    for kind, values in _LABELED_EXAMPLES.findall(original):
        explicit[kind.casefold()].update(re.findall(r'"([^"\n]+)"', values))
    if explicit["well-formed"] & explicit["malformed"]:
        return ["An email example is listed as both well-formed and malformed. Give it one expected outcome."]
    covered = {"native": {}, "submitted": {}}
    examples = {"native": {}, "submitted": {}}
    notes = []
    for case in plan.cases:
        if case.status != "active":
            continue
        inputs = [s for s in case.steps if s.action == "fill" and s.element_id == target]
        if len(inputs) != 1 or not inputs[0].value:
            continue
        value = inputs[0].value
        native_category = native_email_category(value)
        category = native_category
        after = case.steps[case.steps.index(inputs[0]) + 1:]
        clicks = [s for s in after if s.action == "click"]
        if clicks:
            if clicks[-1].element_id not in buttons:
                continue
            phase = "submitted"
            examples[phase][case.case_id] = value
            category = next((kind for kind, values in explicit.items() if value in values), native_category)
            if (category == native_category == "malformed" and field.attributes.get("type") == "email"
                    and blocked_submit_field(case, plan.goal) == target and not expected.get(category)
                    and any(el.element_id == clicks[-1].element_id and el.tag in {"button", "input"}
                            and el.attributes.get("type", "submit" if el.tag == "button" else "") == "submit"
                            for el in elements)):
                covered[phase][value] = (category, partition_for(value, category))
                continue
            outcomes = [r for r in case.expected_results if r.kind in _SUBMISSION_RESULTS and
                        (r.source == "requirement" or r.answer == "confirmed")]
            if not outcomes:
                if all(r.kind not in _SUBMISSION_RESULTS for r in case.expected_results):
                    notes.append(f"{case.case_id}: add an observable result after submission, such as the form's "
                                 "message. Checking the email field's browser validity alone cannot verify submission.")
                continue
            oracle = expected.get(category)
            if oracle is not None and not any((r.kind, r.expected) == oracle for r in outcomes):
                notes.append(f"{case.case_id}: confirm and check the {category} submission's visible outcome.")
                continue
        else:
            phase = "native"
            state = "valid" if category == "well-formed" else "invalid"
            native = [r for r in case.expected_results if r.kind == "field_validity" and r.element_id == target]
            partition = partition_for(value, category)
            simple = partition != "other malformed format" and value == value.strip() and value.isascii()
            if simple and any(r.expected != state for r in native):
                notes.append(f"{case.case_id}: check the expected native validity for {partition}.")
            if not any(r.kind == "field_validity" and r.element_id == target and r.expected == state
                       for r in case.expected_results):
                continue
        examples[phase][case.case_id] = value
        covered[phase][value] = (category, partition_for(value, category))

    phases = _declared_phases(original, history)
    if requests_submission(plan.goal) and "submitted" not in phases:
        phases = ["submitted"]
    phases = phases or [key for key, cases in covered.items() if cases] or ["native"]
    sample_answers = [answer for q, answer in history.items() if "input should be entered" in q]
    declaration = re.search(
        r'\b(?:examples?\b|samples?\b|using\b|(?:only|just) (?:use|test|try)\b|'
        rf'{_INPUT_CLASS})',
        _mask_values(original), re.I,
    )
    direct = original[declaration.start():] if declaration else ""
    labeled = set().union(*explicit.values())
    supplied = (labeled or _declared_inputs([direct])) | _declared_inputs(sample_answers)
    for phase in phases:
        valid_cases = covered[phase]
        if supplied - valid_cases.keys():
            notes.append(f"Restore the supplied email examples and their expected outcomes for the {phase} check.")
        if scope == "limited":
            if supplied and valid_cases.keys() - supplied and not any("@" in re.sub(r'"[^"]*"', "", t)
                                                                      for t in [direct, *sample_answers]):
                notes.append(f"The {phase} check includes email examples beyond the tester's explicit list.")
        else:
            for category in ("well-formed", "malformed"):
                partitions = {part for kind, part in valid_cases.values() if kind == category}
                if len(partitions) < 2:
                    repeated = [cid for cid, sample in examples[phase].items()
                                if sample in valid_cases and valid_cases[sample][0] == category]
                    if len(repeated) > 1:
                        notes.append(RepeatedFormat(f"{', '.join(repeated)} repeat the same {category} format "
                                     f"({next(iter(partitions))}). Change one example to a different format."))
                    notes.append(f"Add representative email format cases for the {phase} check: use at least "
                                 f"two distinct {category} formats, or explicitly limit the goal to named examples.")
    return notes


def complete_submission_examples(plan, inspection):
    """Expand only a grounded wrong-password draft with two distinct, supplied outcomes.

    Leave missing, ambiguous or account-specific requirements for human review. All
    generated variants are part of the editable draft and need plan and run approval.
    """
    if plan.clarifying_questions or not 2 <= len(plan.cases) < 8:
        return 0
    goal = re.sub(r'"[^"]*"', "", plan.goal)
    if not re.search(r"\b(?:dummy|incorrect|wrong|invalid)\s+(?:dummy\s+)?password\b", goal, re.I):
        return 0
    missing = email_coverage_notes(plan, inspection)
    if not missing or any(not note.startswith("Add representative email format cases for the submitted check:")
                          for note in missing):
        return 0
    fields = {el.element_id: el for el in inspection.elements}
    templates = {}
    partitions = {"well-formed": set(), "malformed": set()}
    first = plan.cases[0]
    for case in plan.cases:
        if (case.status != "active" or case.grounding_notes or len(case.expected_results) != 1
                or [s.action for s in case.steps] != ["goto", "fill", "fill", "click"]):
            return 0
        navigate, email, password, submit = case.steps
        result = case.expected_results[0]
        if (navigate != first.steps[0] or email.element_id != first.steps[1].element_id
                or password != first.steps[2] or submit != first.steps[3]
                or email.element_id not in fields or fields[email.element_id].attributes.get("type") != "email"
                or password.element_id not in fields or fields[password.element_id].attributes.get("type") != "password"
                or not email.value or not password.value or result.source != "requirement" or result.basis != "observed"
                or result.kind not in {"page_text", "page_text_exact", "text", "contains_text"}
                or not result.expected or result.expected not in plan.goal or email.value in result.expected):
            return 0
        category = native_email_category(email.value)
        previous = templates.setdefault(category, case)
        if previous.expected_results != case.expected_results:
            return 0
        partitions[category].add(partition_for(email.value, category))
    if len({case.expected_results[0].expected.casefold() for case in templates.values()}) != 2:
        return 0
    used = {case.case_id for case in plan.cases}
    available = (f"c{i:02}" for i in range(1, 100) if f"c{i:02}" not in used)
    additions = []
    for sample in EXAMPLES:
        present = partitions[sample.category]
        if len(present) < 2 and sample.partition not in present:
            variant = templates[sample.category].model_copy(deep=True)
            variant.case_id = next(available)
            variant.steps[1].value = sample.value
            variant.name = f"Submit email with {sample.partition}"
            variant.intent = f"{sample.intent} Check the same post-submit message for this {sample.category} input."
            additions.append(variant)
            present.add(sample.partition)
    if len(plan.cases) + len(additions) > 8:
        return 0
    plan.cases.extend(additions)
    return len(additions)

