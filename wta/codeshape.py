"""The fixed shape of generated test code, shared by the pre-run check, code generation and repairs.

Generated code is a set of page objects in `pages/` and pytest specs in `specs/`. Every page object
inherits from `BasePage`, whose source (`BASE_PAGE_SOURCE`) the assistant writes into each run folder as
`wta_base.py`; the model never writes it. A page object names each observed element it uses with a
member name made here from the inspection, so the names are the same whichever model call wrote the
code. The text renderings and the content hash let the version history show and compare plans and code.

This module is pure: it imports only the standard library and `wta.models`, and it never reads or runs
generated code.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Optional, Union, get_args

from wta.models import CasePlan, CodeBundle, ElementFinding, Inspection, StepAction, TestCase


@dataclass(frozen=True)
class ResultGroup:
    """A count uses a repeated observed label, never one card's position."""

    element_id: str
    label: str
    expression: str
    initial: int

    @property
    def question(self) -> str:
        return (f'Does each result have exactly one "{self.label}" marker and should the count '
                f'fall from {self.initial} to zero after these steps?')


def asks_empty_results(goal: str) -> bool:
    """Recognise explicit empty-list requirements outside quoted inputs and UI messages."""
    plain = re.sub(r'''"[^"\n]*"|“[^”\n]*”|(?<!\w)'[^'\n]+'(?!\w)''', " ", goal.lower())
    for clause in re.split(r"[.?!;\n]", plain):
        if re.search(r"\b(?:never|unless|not|if|instead of|more than|at least|or)\b", clause):
            continue
        if re.search(
            r"\b(?:number of|count of)\s+(?:matching [\w-]+|(?:search )?(?:results?|products?|items?|rows?|matches|records?|listings?|cards?|entries))"
            r"\s+(?:is|must be|should be|equals?)\s+(?:0|zero)\b"
            r"|\b(?:returns?|shows?|displays?)\s+an empty (?:list|table|grid|result set)\b"
            r"|\b(?:no|zero|0)\s+(?:(?:matching|search|visible|available)\s+)?"
            r"(?:results?|products?|items?|rows?|matches|records?|listings?|cards?|entries)\b"
            r"|\b(?:result(?:s| list)?|product|item|row|list|table|grid)\s+(?:count\s+)?(?:must be|is|should be|equals?)\s+(?:empty|zero|0)\b",
            clause,
        ):
            return True
    return False


def marker_question_case(plan: CasePlan) -> str | None:
    """Bind a single marker-only clarification to a single active case."""
    active = [c.case_id for c in plan.cases if c.status == "active"]
    if len(active) == 1 and len(plan.clarifying_questions) == 1 and re.fullmatch(
        r"(?:what|which) (?:repeated )?(?:marker|label|link) appears once per result"
        r"(?: in the app)?(?: to (?:confirm|check|verify) (?:a zero count|"
        r"(?:zero|no|0) (?:matching )?(?:products|items|results|records|rows)))?\?",
        plan.clarifying_questions[0].strip(), re.I,
    ):
        return active[0]
    return None


def result_groups(plan: CasePlan, inspection: Inspection) -> dict[str, ResultGroup]:
    """Resolve only complete, initially visible groups. Reserve one count-only member per group."""
    if not asks_empty_results(plan.goal):
        return {}
    reserved = {item.element_id for case in plan.cases if case.status == "active"
                for item in [*case.steps, *case.expected_results] if getattr(item, "kind", None) != "count"}
    candidates = {}
    for element in inspection.elements:
        if not element.visible or not element.text or not element.text.strip():
            continue
        for loc in element.locators:
            if loc.strategy != "text" or loc.unique or loc.match_count < 2 or loc.score <= 0:
                continue
            if "exact=True" not in loc.expression:
                continue
            candidates.setdefault(loc.expression, {})[element.element_id] = (element.text, loc.match_count)
    groups = {}
    for expression, peers in candidates.items():
        label, size = next(iter(peers.values()))
        if len(peers) != size or len(set(peers.values())) != 1:
            continue
        eid = next((item for item in peers if item not in reserved), None)
        if eid and eid not in groups:
            groups[eid] = ResultGroup(eid, label, expression, size)
    return groups


def count_bindings(plan: CasePlan, inspection: Inspection) -> dict[str, ResultGroup]:
    """Constrain code generation and independent validation to the same reviewed locator."""
    groups = result_groups(plan, inspection)
    return {r.element_id: groups[r.element_id] for c in plan.cases if c.status == "active"
            for r in c.expected_results if r.kind == "count" and r.expected == "0" and r.element_id in groups
            and r.basis == "assumption" and r.answer == "confirmed" and r.question == groups[r.element_id].question}

# The Playwright Locator method each step action calls. goto has no element: it becomes the page
# object's open().
ACTION_TO_METHOD: dict[str, str] = {
    "fill": "fill",
    "click": "click",
    "check": "check",
    "uncheck": "uncheck",
    "select": "select_option",
    "press": "press",
}

# The `expect(...)` matcher each expectation kind uses. checked uses the first for "true" and the second
# for "false"; page_text checks `text_on_page(...)` and url and title check the page itself.
KIND_TO_MATCHER: dict[str, Union[str, tuple[str, str]]] = {
    "visible": "to_be_visible",
    "hidden": "to_be_hidden",
    "text": "to_have_text",
    "contains_text": "to_contain_text",
    "value": "to_have_value",
    "enabled": "to_be_enabled",
    "disabled": "to_be_disabled",
    "checked": ("to_be_checked", "not_to_be_checked"),
    "count": "to_have_count",
    "url": "to_have_url",
    "title": "to_have_title",
    "page_text": "to_be_visible",
    "page_text_exact": "to_be_visible",
    "field_validity": ("to_have_js_property", "not_to_have_js_property"),
}

# The only imports generated code may make: module -> the names it may import ("*" for any name).
# "pages.*" lets a spec import from any generated page object module.
ALLOWED_IMPORTS: dict[str, Union[set[str], str]] = {
    "playwright.sync_api": {"Page", "expect"},
    "wta_base": {"BasePage"},
    "pages.*": "*",
}

# The longest timeout an expect(...) call may ask for, in milliseconds.
MAX_EXPECT_TIMEOUT_MS = 5000

_NATIVE_BLOCK = re.compile(
    r"(?:for (?:malformed|invalid) (?:emails?|email addresses|inputs?),? )?"
    r"(?:(?:verify|check|ensure|confirm|assert) (?:that )?)?(?:the )?"
    r"(?:browser(?:'s)?(?: native)?(?: validation)?|native (?:browser )?validation) "
    r"(?:(?:must|should|will) )?(?:blocks?|prevents?|stops?) (?:the )?(?:form )?submission"
    r"(?: for (?:malformed|invalid) (?:emails?|email addresses|inputs?))?[.!]?", re.I,
)


def blocked_submit_field(case: TestCase, goal: str) -> Optional[str]:
    """Bind a native rejection check to an explicit requirement and a single final submit click."""
    if (case.status != "active" or not case.steps or case.steps[-1].action != "click"
            or any(s.action not in {"goto", "fill"} for s in case.steps[:-1])
            or len(case.expected_results) != 1):
        return None
    result = case.expected_results[0]
    if (result.kind != "field_validity" or result.expected != "invalid" or result.source != "requirement"
            or not result.evidence or not re.search(r"\be-?mails?\b", goal, re.I)):
        return None
    # A fragment of a question, a negation or an uncertain request is not an affirmative requirement.
    original, *saved = goal.split("\n\n")
    statements = [original, *(entry.split("? ", 1)[-1] for entry in saved)]
    clause = " ".join(result.evidence.split()).rstrip(".!")
    if not _NATIVE_BLOCK.fullmatch(clause) or not any(
        clause == " ".join(sentence.split()).rstrip(".!")
        for statement in statements for sentence in re.split(r"(?<=[.!?])\s+|\n", statement)
    ):
        return None
    fills = [s for s in case.steps if s.action == "fill" and s.element_id == result.element_id]
    return result.element_id if len(fills) == 1 and fills[0].value else None


# wta_base.py, written into every run folder by the runner.
BASE_PAGE_SOURCE: str = '''\
"""The base class of every generated page object.

The web testing assistant writes this file into each run folder itself. It is fixed code: the model
never writes or changes it.
"""

from playwright.sync_api import Locator, Page


class BasePage:
    """One page of the site under test, found by its path on the site."""

    path = "/"

    def __init__(self, page: Page) -> None:
        """Keep the Playwright page that every locator of this page object is built from."""
        self.page = page

    def open(self) -> None:
        """Go to this page. The run sets Playwright's base URL, so the path is relative to it."""
        self.page.goto(self.path)

    def text_on_page(self, text: str) -> Locator:
        """Require a visible occurrence, even when a card and its overlay repeat the text."""
        return self.page.get_by_text(text).filter(visible=True).first

    def exact_text_on_page(self, text: str) -> Locator:
        """Find a visible element whose complete normalized text is the required message."""
        return self.page.get_by_text(text, exact=True).filter(visible=True).first

    def verify_blocked_submit(self, button: Locator, field: Locator, sample: str) -> None:
        """Click once and observe native rejection on this field during that submit attempt."""
        attempts = []

        def observe(request):
            if (request.is_navigation_request() or request.method not in ("GET", "HEAD", "OPTIONS")
                    or request.resource_type in ("fetch", "xhr")):
                attempts.append(True)

        control = button.element_handle(timeout=5000)
        state = field.evaluate_handle("""(input, [button, sample]) => {
            const form = input.form;
            if (!form || button.form !== form || button.type !== 'submit' || button.formNoValidate ||
                form.noValidate || !input.willValidate || input.type !== 'email' || input.value !== sample ||
                !input.validity.typeMismatch)
                throw Error('Expected a malformed email and a native submit button on the same validating form');
            const state = {clicked: false, invalid: false, submitted: false};
            const click = event => {
                if (!event.isTrusted) return;
                state.clicked = true;
                state.click = event;
            };
            const invalid = event => {
                if (state.clicked && event.isTrusted && input.value === sample && input.validity.typeMismatch)
                    state.invalid = true;
            };
            const submit = () => { state.submitted = true; };
            button.addEventListener('click', click, true);
            input.addEventListener('invalid', invalid, true);
            form.addEventListener('submit', submit, true);
            state.finish = () => {
                button.removeEventListener('click', click, true);
                input.removeEventListener('invalid', invalid, true);
                form.removeEventListener('submit', submit, true);
                return state.clicked && !state.click.defaultPrevented && state.invalid && !state.submitted
                    && input.isConnected && input.form === form && input.value === sample && input.validity.typeMismatch;
            };
            return state;
        }""", [control, sample])
        self.page.on("request", observe)
        try:
            control.click(timeout=5000)
            rejected = state.evaluate("state => state.finish()")
        finally:
            self.page.remove_listener("request", observe)
            state.dispose()
            control.dispose()
        if not rejected or attempts:
            raise AssertionError("Could not verify native email rejection without a submit event, "
                                 "navigation or data request during the click.")
'''

# ---------------------------------------------------------------------------------------------
# Member names
# ---------------------------------------------------------------------------------------------

# At most this many characters before the kind suffix, so a name stays readable.
_MAX_MEMBER_BASE = 40

_WORD = re.compile(r"[a-z0-9]+")
# The point between a lower-case letter or digit and an upper-case letter, as in "searchQuery".
_CAMEL_CASE_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")

# Input types that are not typed into. Every other type, including an unknown one (which browsers treat
# as text), is a field.
_INPUT_SUFFIX = {
    "checkbox": "_checkbox",
    "radio": "_radio",
    "submit": "_button",
    "button": "_button",
    "reset": "_button",
    "image": "_button",
    "file": "_element",
    "range": "_element",
    "color": "_element",
    "hidden": "_element",
}
_FORM_TAG_SUFFIX = {"textarea": "_field", "select": "_select"}
# For every other tag the ARIA role decides first, so a link styled and announced as a button is a button.
_ROLE_SUFFIX = {
    "button": "_button",
    "link": "_link",
    "checkbox": "_checkbox",
    "switch": "_checkbox",
    "radio": "_radio",
    "combobox": "_select",
    "listbox": "_select",
    "textbox": "_field",
    "searchbox": "_field",
}
_TAG_SUFFIX = {"button": "_button", "a": "_link"}

# The members BasePage already has and the page object's ELEMENTS table: an instance attribute with one
# of these names would hide them.
_BASE_PAGE_NAMES = frozenset({"page", "path", "open", "text_on_page", "exact_text_on_page",
                              "verify_blocked_submit", "ELEMENTS"})
# A page object's action method for a member is named "<action>_<member>".
_ACTION_PREFIXES = tuple(f"{action}_" for action in get_args(StepAction))


def _ascii_words(text: Optional[str]) -> list[str]:
    """The lower-case ASCII words of `text`: accents are dropped and other scripts are left out."""
    if not text:
        return []
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return _WORD.findall(ascii_text.lower())


def _base_words(element: ElementFinding) -> list[str]:
    """The words of the first source that has any: accessible name, label, id attribute (camelCase split
    into words), placeholder, then the element id."""
    sources = (
        element.accessible_name,
        element.label_text,
        _CAMEL_CASE_BOUNDARY.sub(" ", element.attributes.get("id", "")),
        element.attributes.get("placeholder"),
        element.element_id,
    )
    for text in sources:
        words = _ascii_words(text)
        if words:
            return words
    return ["unnamed"]


def _kind_suffix(element: ElementFinding) -> str:
    tag = element.tag.lower()
    if tag == "input":
        return _INPUT_SUFFIX.get(element.attributes.get("type", "text").strip().lower(), "_field")
    if tag in _FORM_TAG_SUFFIX:
        return _FORM_TAG_SUFFIX[tag]
    return _ROLE_SUFFIX.get((element.role or "").lower()) or _TAG_SUFFIX.get(tag, "_element")


def member_name(element: ElementFinding) -> str:
    """A readable snake_case page-object member name for an observed element, such as "sign_in_button".

    The name is made of ASCII words from the element's accessible name, label, id attribute, placeholder
    or element id (the first that has any), at most _MAX_MEMBER_BASE characters cut at a word boundary,
    then a suffix for the kind of element. A name that would start with a digit starts with "el_". Because
    every name ends with a suffix such as "_button", it can never be a Python keyword or a BasePage
    attribute (page, path, open, text_on_page) or ELEMENTS.
    """
    words = _base_words(element)
    if words[0][0].isdigit():
        words[0] = "el_" + words[0]
    base = words[0][:_MAX_MEMBER_BASE]
    for word in words[1:]:
        if len(base) + 1 + len(word) > _MAX_MEMBER_BASE:
            break
        base += "_" + word
    return base + _kind_suffix(element)


def _clashes(name: str, used: set[str]) -> bool:
    """True when `name` is taken, is a BasePage member or ELEMENTS, or would hide an action method: either
    `name` is "<action>_<member>" for a member in `used`, or a member in `used` is "<action>_<name>"."""
    if name in used or name in _BASE_PAGE_NAMES:
        return True
    for prefix in _ACTION_PREFIXES:
        if name.startswith(prefix) and name[len(prefix):] in used:
            return True
        if prefix + name in used:
            return True
    return False


def member_names(elements: list[ElementFinding]) -> dict[str, str]:
    """element_id -> member name for the elements of one page, unique on the page.

    When an element's name would clash with an earlier one (the same name, or one that is the other's
    action method, such as "select_country_select" next to "country_select"), the later element in list
    order gets "_2", or "_3" and so on until nothing clashes, so the same elements always get the same
    names. No name is a BasePage member or ELEMENTS.
    """
    names: dict[str, str] = {}
    used: set[str] = set()
    for element in elements:
        base = member_name(element)
        name, number = base, 1
        while _clashes(name, used):
            number += 1
            name = f"{base}_{number}"
        used.add(name)
        names[element.element_id] = name
    return names


# ---------------------------------------------------------------------------------------------
# Text renderings for version differences, and the content hash
# ---------------------------------------------------------------------------------------------

# Line breaks that json.dumps leaves as they are when it keeps non-ASCII characters; str.splitlines
# would split on them.
_UNESCAPED_LINE_BREAKS = {0x85: "\\u0085", 0x2028: "\\u2028", 0x2029: "\\u2029"}


def _quoted(text: str) -> str:
    """`text` in double quotes on one line: quotes, backslashes and every line break are escaped."""
    return json.dumps(text, ensure_ascii=False).translate(_UNESCAPED_LINE_BREAKS)


def _bare(text: str) -> str:
    """An id on one line, escaped like `_quoted` but without the quotes."""
    return _quoted(text)[1:-1]


def _target(element_id: Optional[str]) -> str:
    return "page" if element_id is None else _bare(element_id)


def _case_lines(case: TestCase) -> list[str]:
    lines = [
        "",
        f"case {_bare(case.case_id)}",
        f"  name: {_quoted(case.name)}",
        f"  intent: {_quoted(case.intent)}",
    ]
    status = f"  status: {case.status}"
    if case.struck_reason:
        status += f", reason: {_quoted(case.struck_reason)}"
    lines.append(status)
    for number, step in enumerate(case.steps, start=1):
        line = f"  step {number}: {step.action} {_target(step.element_id)}"
        if step.value is not None:
            line += f" = {_quoted(step.value)}"
        lines.append(line)
    for number, result in enumerate(case.expected_results, start=1):
        lines.append(
            f"  expect {number}: {result.kind} {_target(result.element_id)} {_quoted(result.expected)} "
            f"({result.basis}, {result.source or 'none'}: {_quoted(result.evidence)})"
        )
        if result.question is not None:
            lines.append(f"  expect {number} question: {_quoted(result.question)}")
        if result.answer is not None:
            lines.append(f"  expect {number} answer: {result.answer}")
    lines.extend(f"  grounding note: {_quoted(note)}" for note in case.grounding_notes)
    return lines


def render_plan_text(plan: CasePlan) -> str:
    """A stable, line-by-line text of a plan for showing the difference between two plan versions.

    Every fact sits on its own line and every free text is quoted on one line, so the same plan always
    gives the same text and a change to one field changes one line.
    """
    lines = [
        f"plan_id: {_bare(plan.plan_id)}",
        f"inspection_id: {_bare(plan.inspection_id)}",
        f"goal: {_quoted(plan.goal)}",
    ]
    for case in plan.cases:
        lines.extend(_case_lines(case))
    if plan.clarifying_questions:
        lines.append("")
        lines.extend(f"clarifying question: {_quoted(question)}" for question in plan.clarifying_questions)
    return "\n".join(lines) + "\n"


def render_code_text(bundle: CodeBundle) -> str:
    """The files of a code version in path order, each under a "### <path> (<role>)" line and ending in
    exactly one newline, for showing the difference between two code versions."""
    parts: list[str] = []
    for item in sorted(bundle.files, key=lambda file: file.path):
        parts.append(f"### {item.path} ({item.role})\n")
        parts.append(item.text.rstrip("\r\n") + "\n")
    return "".join(parts)


def content_hash(text: str) -> str:
    """The SHA-256 hex digest of the UTF-8 text: the identity of an exact plan or code version."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
