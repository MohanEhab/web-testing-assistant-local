"""Bind supported tester instructions to observed controls.

This small grammar accepts named field assignments, ordered clicks and checkbox actions,
search requests and a contact form's name/address/message. Quoted values are literal.
A missing or ambiguous operand produces a question. Selecting a control alone requests
no action. The caller adds the initial navigation and grounds the separate outcome.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from wta.goal_outcomes import DESTINATION_CUE, MESSAGE_COMMAND, TITLE_CUE
from wta.models import ElementFinding


@dataclass
class ActionBinding:
    steps: list[dict] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    outcome_text: str = ""
    # Advice may show a usable prefix while the tester resolves the next action.
    prefix_length: int | None = None


_QUOTE = re.compile(r""""[^"\n]*"|(?<!\w)'[^'\n]*'(?=\s|[,.!?;]|$)""")
# Recognize additional user actions at clause boundaries so an unsupported action
# becomes a question instead of being appended to the preceding field's value.
_VERB = (
    r"enter|type|fill|write|use|click|press|tap|submit|clear|leave|tick|untick|check|uncheck|search|send|compose|"
    r"select|choose|open|visit|reset|delete|remove|upload|download|drag|scroll|navigate"
)
_OUTCOME = re.compile(
    r"(?:^|[.!?;]\s+|,\s*|\s+(?:and|then)\s+)"
    r"(?P<cue>(?:check|confirm)\s+(?:that|whether|if)\b|verify\b|expect\b|ensure\b|assert\b|"
    rf"{MESSAGE_COMMAND}(?=_{{2,}})|"
    r"(?:check|confirm)\s+_{2,}\s+is\s+(?:visible|displayed|shown)\b|"
    r"(?:the\s+)?(?:message|notice|text|receipt|confirmation|error)\s+(?:is|equals?)\b|"
    r"(?:the\s+)?(?:exact\s+)?(?:message|notice|warning|error)\s+_{2,}\s+(?:(?:must|should)\s+)?(?:newly\s+)?appears?\b|"
    r"(?:the\s+)?(?:page|form|list|result|message|screen|button)\s+(?:should|must|shows?|says?|displays?)\b|"
    rf"after\s+(?:submission|submitting|clicking)\b|(?:also\s+)?(?:show|display)\b|{TITLE_CUE}|{DESTINATION_CUE})",
    re.I,
)
_SEPARATOR = re.compile(
    rf"[.!?;](?=\s|$)\s*|(?:,\s*(?:(?:and|then)\s+)?|\s+(?:and\s+then|and|then)\s+)(?=(?:{_VERB})\b)",
    re.I,
)
_EMAIL = re.compile(r"[^\s@,;]+@[^\s@,;]+\.[^\s@,;]+")
_LATE_ACTION = re.compile(
    rf"(?:[.!?;,]\s*(?:then\s+)?|\s+(?:then|and\s+then)\s+|\s+and\s+(?!navigate\s+to\b))"
    rf"(?!(?:check\s+(?:that|if|whether)|navigate\s+to)\b)(?:{_VERB})\b",
    re.I,
)
_CONTACT = re.compile(
    r"(?:send|submit|compose)\s+.+?\s+as\s+(.+?)\s+(?:using|with)\s+([^\s,]+@[^\s,]+)"
    r"\s+(?:and|with)\s+(?:the\s+)?(?:message|note|body)\s+(.+)",
    re.I,
)


def _masked(text: str) -> str:
    """Mask literal contents without moving the original string offsets."""
    return _QUOTE.sub(lambda match: "_" * len(match[0]), text)


def _literal(text: str) -> str:
    text = text.strip()
    return text[1:-1] if _QUOTE.fullmatch(text) else text


def _name(text: str) -> str:
    text = re.sub(r"^(?:the|your|my|a|an)\s+", "", _literal(text).casefold()).strip()
    return re.sub(r"\s+(?:field|button|box|link)$", "", text).strip()


def _kind(element: dict) -> str:
    role = element.get("role")
    tag = element.get("tag")
    typ = element.get("attributes", {}).get("type", "").lower()
    if role == "checkbox" or typ == "checkbox":
        return "checkbox"
    if (
        tag in {"a", "button"}
        or role in {"link", "button"}
        or typ in {"submit", "reset", "button"}
    ):
        return "click"
    if (
        role in {"textbox", "searchbox", "spinbutton"}
        or tag == "textarea"
        or (
            tag == "input"
            and typ
            in {"", "email", "password", "search", "text", "tel", "url", "number"}
        )
    ):
        return "field"
    return ""


def _names(element: dict) -> set[str]:
    attrs = element.get("attributes", {})
    names = {
        _name(text)
        for text in (
            element.get("accessible_name"),
            element.get("label_text"),
            attrs.get("placeholder"),
            attrs.get("aria-label"),
        )
        if text
    }
    if not names and attrs.get("name"):
        names.add(_name(attrs["name"]))
    typ = attrs.get("type", "").lower()
    if typ == "email" or any(
        n in names for n in ("email", "email address", "e-mail", "e-mail address")
    ):
        names.update(("email", "email address"))
    if typ == "password" or element.get("withheld", "").startswith("password field:"):
        names.add("password")
    if names.intersection({"contact message", "message body", "note", "notes"}):
        names.add("message")
    if (
        typ == "search"
        or element.get("role") == "searchbox"
        or any(n.startswith("search ") for n in names)
    ):
        names.update(("search", "query"))
    if "full name" in names:
        names.add("name")
    return names - {""}


class _Actions:
    def __init__(self, selected: list[dict], result: ActionBinding, values: dict[str, str] | None = None):
        self.selected = [
            el
            for el in selected
            if el.get("visible") is not False and el.get("enabled") is not False
        ]
        self.result = result
        self.values = values or {}
        self.submit_buttons = [
            el
            for el in self.selected
            if _kind(el) == "click"
            and (
                el.get("attributes", {}).get("type", "").lower() == "submit"
                or "submit" in _names(el)
            )
        ]
        self.last_field = None
        self.last_checkbox = None

    def choose(self, kind: str, target: str = "") -> dict | None:
        choices = [el for el in self.selected if _kind(el) == kind]
        if kind == "field":
            choices = [el for el in choices if el.get("editable") is not False]
        named = re.fullmatch(r"(.+?)\s+\((e\d+)\)", target)
        if named:
            choices = [el for el in choices if el["element_id"] == named[2]]
        key = _name(named[1] if named else target)
        if key and key not in {"field", "box", "checkbox", "button", "link"}:
            choices = [el for el in choices if key in _names(el)]
        if len(choices) == 1:
            return choices[0]
        self.result.questions.append(
            f"Which selected {kind if kind != 'click' else 'button or link'} should be used"
            + (f' for "{target}"?' if target else "?")
        )
        return None

    def add(self, action: str, el: dict | None, value: str | None = None) -> None:
        if el is None:
            return
        if len(self.result.steps) >= 11:
            self.result.questions.append(
                "Which actions should be included in this case's eleven-action limit?"
            )
            return
        self.result.steps.append(
            {"action": action, "element_id": el["element_id"], "value": value}
        )
        if action == "fill":
            self.last_field = el
        elif action in {"check", "uncheck"}:
            self.last_checkbox = el

    def submit(self) -> None:
        if len(self.submit_buttons) == 1:
            self.add("click", self.submit_buttons[0])
        else:
            self.result.questions.append(
                "Which selected Submit button sends this form?"
            )

    def fill(self, operand: str) -> None:
        # Use quoted pair syntax only when the email identifies one observed field and the other
        # value identifies its paired password input. Selection order never determines identity.
        pair = re.fullmatch(
            rf"({_QUOTE.pattern})\s+and\s+({_QUOTE.pattern})", operand, re.I
        )
        if pair:
            values = list(map(_literal, pair.groups()))
            emails = [i for i, value in enumerate(values) if _EMAIL.fullmatch(value)]
            if len(emails) == 1:
                for i, value in enumerate(values):
                    self.add(
                        "fill",
                        self.choose("field", "email" if i == emails[0] else "password"),
                        value,
                    )
            else:
                self.result.questions.append(
                    "Which selected field should receive each quoted value?"
                )
            return

        if _EMAIL.fullmatch(_literal(operand)):
            self.add("fill", self.choose("field", "email"), _literal(operand))
            return
        # In a list of named assignments a second "fill" can be implicit.
        plain = _masked(operand)
        pair = re.search(r"\s+and\s+(?=[\w -]+\s+with\s+)", plain, re.I)
        if pair and re.search(r"\s+with\s+", plain[:pair.start()], re.I):
            self.fill(operand[:pair.start()])
            self.fill(operand[pair.end():])
            return
        if re.search(r"\b(?:and|or|then|maybe|unknown|unsure)\b", plain, re.I):
            self.result.questions.append("Which single input value should be used? Quote the entire value.")
            return
        if re.search(r"\s+(?:with|in|into|as|=)$", _masked(operand), re.I):
            self.result.questions.append(
                f'Which field and value should be used for "{operand}"?'
            )
            return
        separator = re.search(r"\s+(?:in|into|as)\s+", _masked(operand), re.I)
        if separator:
            self.add(
                "fill",
                self.choose("field", operand[separator.end() :]),
                _literal(operand[: separator.start()]),
            )
            return
        separator = re.search(r"\s+with\s+|\s*=\s*", _masked(operand), re.I)
        if separator:
            self.add(
                "fill",
                self.choose("field", operand[: separator.start()]),
                _literal(operand[separator.end() :]),
            )
            return

        # Match a named field at the start, e.g. "the name River Lane". Prefer the longest
        # observed name so "Email address" cannot be mistaken for "Email" plus a value.
        plain = re.sub(r"^(?:the|your|my)\s+", "", operand, flags=re.I)
        if re.match(r"(?:wrong|incorrect|invalid)\s+password\b", plain, re.I):
            plain = re.sub(r"^\w+\s+", "", plain)
        if re.match(r"password\b", plain, re.I) and not any(
                "password" in _names(el) for el in self.selected):
            self.result.questions.append("Select the password field and give a synthetic value to enter.")
            return
        names = sorted(
            {n for el in self.selected if _kind(el) == "field" for n in _names(el)},
            key=len,
            reverse=True,
        )
        for name in names:
            match = re.match(re.escape(name) + r"(?=\s|$)", plain, re.I)
            if match:
                value = plain[match.end() :].strip()
                if not value:
                    question = f'What value should be entered in "{name}"?'
                    if question in self.values:
                        self.add("fill", self.choose("field", name), self.values[question])
                    else:
                        self.result.questions.append(question)
                else:
                    self.add("fill", self.choose("field", name), _literal(value))
                return
        if re.match(r"^(?:the|your|my)\s+", operand, re.I):
            self.result.questions.append(
                f'Which selected field and input value do you mean by "{operand}"?'
            )
            return
        self.add("fill", self.choose("field"), _literal(operand))

    def apply(self, clause: str, following: str) -> None:
        if re.search(r"\b(?:do not|don't|never|without)\b", _masked(clause), re.I):
            self.result.questions.append(
                f'Which action should be performed for "{clause}"?'
            )
            return
        trigger = re.match(
            r"(?:submit\b|press\s+enter$|(?:click|tap|press)\s+(.+))", following, re.I
        )
        explicit_submit = trigger and (
            trigger[1] is None
            or any(_name(trigger[1]) in _names(el) for el in self.submit_buttons)
        )
        contact = _CONTACT.fullmatch(clause)
        if contact:
            for target, value in zip(
                ("name", "email", "message"), contact.groups(), strict=True
            ):
                self.add("fill", self.choose("field", target), _literal(value))
            if not explicit_submit and not clause.casefold().startswith("compose "):
                self.submit()
            return
        verb, _, operand = clause.partition(" ")
        verb, operand = verb.casefold(), operand.strip()
        if verb in {"enter", "type", "fill", "write", "use"} and operand:
            self.fill(operand)
        elif verb == "clear" or (
            verb == "leave" and re.search(r"\s+(?:empty|blank)$", operand, re.I)
        ):
            self.add(
                "fill",
                self.choose(
                    "field", re.sub(r"\s+(?:empty|blank)$", "", operand, flags=re.I)
                ),
                "",
            )
        elif verb in {"tick", "untick", "check", "uncheck"}:
            el = (
                self.last_checkbox
                if operand.casefold() == "it" and self.last_checkbox
                else self.choose("checkbox", operand)
            )
            self.add("uncheck" if verb in {"uncheck", "untick"} else "check", el)
        elif verb == "press" and operand.casefold() == "enter":
            self.add("press", self.last_field or self.choose("field"), "Enter")
        elif verb == "submit" and operand.casefold() in {"", "form", "the form"}:
            self.submit()
        elif verb in {"click", "press", "tap"} and operand:
            self.add("click", self.choose("click", operand))
        elif verb == "search" and (
            match := re.match(r"(?:.+?\s+)?for\s+(.+)", operand, re.I)
        ):
            value = re.sub(
                r"\s+using\s+(?:the\s+)?search\s+button$", "", match[1], flags=re.I
            )
            self.add("fill", self.choose("field", "search"), _literal(value))
            if not explicit_submit and not (
                trigger and trigger[1] and _name(trigger[1]) == "search"
            ):
                self.add("click", self.choose("click", "search"))
        else:
            self.result.questions.append(
                f'What action and selected control do you intend for "{clause}"?'
            )


def bind_feedback_action(clause: str, selected_elements: list[dict]) -> ActionBinding:
    """Bind a single, explicitly named revision action, without inferring a submit or outcome."""
    result = ActionBinding()
    _Actions(selected_elements, result).apply(clause, "")
    return result


def action_elements(elements: list[ElementFinding], selected_ids: Sequence[str] | None = None) -> list[dict]:
    """Project the observed control facts used by the local action binder."""
    selected = set(selected_ids) if selected_ids is not None else None
    return [element.model_dump(include={"element_id", "tag", "role", "accessible_name", "label_text", "attributes",
                                        "editable", "visible", "enabled"})
            for element in elements if selected is None or element.element_id in selected]


def bind_actions(goal: str, selected_elements: list[dict], *, require_outcome: bool = True,
                 values: dict[str, str] | None = None) -> ActionBinding:
    """Return concrete steps and questions; callers must resolve questions before approval."""
    goal = goal.strip()
    cue = _OUTCOME.search(_masked(goal))
    action_text = goal[: cue.start()].strip() if cue else goal
    result = ActionBinding(outcome_text=goal[cue.start("cue") :] if cue else "")
    actions = _Actions(selected_elements, result, values)
    start = 0
    clauses = []
    for end in [*_SEPARATOR.finditer(_masked(action_text)), None]:
        clause = action_text[start : end.start() if end else None].strip(" \t\r\n.,;")
        if clause:
            clauses.append(clause)
        if end:
            start = end.end()
    for clause, following in zip(clauses, clauses[1:] + [""]):
        start_step = len(result.steps)
        actions.apply(clause, following)
        if result.questions and result.prefix_length is None:
            result.prefix_length = start_step
    if not clauses and re.match(r"after\s+(?:submission|submitting)\b", result.outcome_text, re.I):
        actions.submit()
    if not result.steps and not result.questions:
        result.questions.append(
            "Which action should the tester perform, and on which selected control?"
        )
    if not result.outcome_text and require_outcome:
        result.questions.append(
            "What observable result should the tester verify after these actions?"
        )
    elif _LATE_ACTION.search(_masked(re.sub(r"\bFull message:.*?(?=\b(?:also verify|then)\b|$)", "",
                                             result.outcome_text, flags=re.I | re.S))):
        result.questions.append(
            "Which actions should run before the final expected result?"
        )
    # A request for a post-submission result implies submitting the form. Older quoted forms
    # also describe login/search using just their inputs and a unique selected submitting button.
    if (
        result.steps
        and not result.questions
        and all(step["action"] == "fill" for step in result.steps)
    ):
        field_ids = {step["element_id"] for step in result.steps}
        kinds = set().union(
            *(_names(el) for el in actions.selected if el["element_id"] in field_ids)
        )
        after_submit = re.match(
            r"after\s+(?:submission|submitting)\b", result.outcome_text, re.I
        )
        legacy_quoted_entry = len(clauses) == 1 and re.fullmatch(
            r'(?:enter|type)\s+"[^"]*"(?:\s+and\s+"[^"]*")?', clauses[0], re.I
        )
        if after_submit or (
            legacy_quoted_entry
            and ({"email", "password"} <= kinds or "search" in kinds)
        ):
            actions.submit()
    result.questions = list(dict.fromkeys(result.questions))[:3]
    return result


_RESULT_FIRST = re.compile(
    r'((?:show|display)\s+(?:the\s+)?(?:(?:warning|message|error|notice)\s+)?"[^"\n]+")'
    r'\s+after\s+(?:(?:the\s+)?(?:shopper|customer|user|tester)\s+)?(.+)', re.I,
)


def bind_proposal(text: str, selected: list[dict], values: dict[str, str] | None = None) -> ActionBinding:
    """Read an explicit result-first request without moving the evidence or changing input literals."""
    leading = _RESULT_FIRST.fullmatch(text.strip())
    if not leading:
        return bind_actions(text, selected, require_outcome=False, values=values)
    actions = leading[2]
    # Convert only command verbs at the start of a clause. Quoted text stays literal.
    verbs = re.finditer(r"(?:^|,\s*|\s+(?:and|then)\s+)(enter|type|fill|click|tick|untick|check|uncheck)s\b",
                        _masked(actions), re.I)
    for verb in reversed(list(verbs)):
        actions = actions[:verb.end() - 1] + actions[verb.end():]
    binding = bind_actions(actions, selected, require_outcome=False, values=values)
    if binding.outcome_text:
        binding.questions.append("Put all actions before the expected results in a single test goal.")
    binding.outcome_text = leading[1]
    return binding


def explicitly_ordered_workflow(
    goal: str, elements: list[ElementFinding], selected_ids: Sequence[str] | None = None,
) -> ActionBinding | None:
    """Return a complete action sequence only when the tester explicitly ordered it."""
    original = goal.partition("\n\nChange request (")[0].strip()
    cue = re.compile(r"\bthen\b", re.I)
    if not cue.search(_masked(original)):
        return None
    # The saved selection can disambiguate duplicate controls. Also keep a unique
    # workflow visible when one of its required controls was never selected.
    scopes = (selected_ids, None) if selected_ids is not None else (None,)
    for scope in scopes:
        binding = bind_actions(original, action_elements(elements, scope), require_outcome=False)
        action_text = original.removesuffix(binding.outcome_text)
        if not binding.questions and len(binding.steps) >= 2 and cue.search(_masked(action_text)):
            return binding
    return None
