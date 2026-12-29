"""Read the steps and assertions back from generated specs, without running them.

The intent check compares what a spec does with what the approved plan says. This module reads the spec
with `ast` only: it finds each test function `test_<case_id>_<slug>`, follows the page objects the test
creates from the bundle's page modules, and turns each top-level statement of the test into a step
(`open()` and the page object's action methods) or an assertion (`expect(...).<matcher>(...)`).

Only the forms the code shape allows are read. A statement inside `if`, `try`, `with` or a loop is not
read, because it may never run; a form that is not allowed is left out rather than guessed. The pre-run
check (prerun.py) refuses those forms, so a spec that passes it is read completely. Nothing here ever
raises on bad code: a file that does not parse, or is nested too deeply to check, is skipped.

This module is pure: it imports only the standard library, `wta.models` and `wta.codeshape`.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from typing import Optional

from wta.codeshape import ACTION_TO_METHOD, KIND_TO_MATCHER
from wta.models import PAGE_KINDS, CodeBundle, ExtractedAssertion, ExtractedStep

# Generated test code is never nested more than a few dozen syntax levels deep. Deeper code is refused
# before any check walks it, so no check can run out of Python's recursion limit on hostile input.
MAX_NESTING = 100

# A test of one case: "test_c01_sign_in" or "test_c01".
TEST_NAME = re.compile(r"test_(c[0-9]{2})(?:_\w*)?")

# The step action each Playwright Locator method stands for.
METHOD_TO_ACTION: dict[str, str] = {method: action for action, method in ACTION_TO_METHOD.items()}

# The expectation kind each matcher checks on a page-object member. checked has two matchers: the
# second, not_to_be_checked, expects "false".
ELEMENT_MATCHERS: dict[str, str] = {
    (matcher[0] if isinstance(matcher, tuple) else matcher): kind
    for kind, matcher in KIND_TO_MATCHER.items()
    if kind not in PAGE_KINDS
}
CHECKED_FALSE_MATCHER = "not_to_be_checked"
URL_MATCHER = str(KIND_TO_MATCHER["url"])
TITLE_MATCHER = str(KIND_TO_MATCHER["title"])
PAGE_TEXT_MATCHER = str(KIND_TO_MATCHER["page_text"])
# Kinds that compare no text: their expected value is always "".
STATE_KINDS = frozenset({"visible", "hidden", "enabled", "disabled"})
TEXT_KINDS = frozenset({"text", "contains_text", "value"})

# The names the code shape gives a test's parameters and the page object's own attributes.
PAGE_PARAMETER = "page"
BASE_URL_PARAMETER = "base_url"
OPEN_METHOD = "open"
TEXT_ON_PAGE_METHODS = {"text_on_page": "text", "exact_text_on_page": "exact_text"}


def parse_code(text: str) -> tuple[Optional[ast.Module], Optional[tuple[int, str]]]:
    """The syntax tree of `text`, or None and (line, reason) when it cannot be read safely."""
    try:
        tree = ast.parse(text)
    except SyntaxError as error:
        return None, (error.lineno or 1, f"does not parse: {error.msg}")
    except (ValueError, RecursionError, MemoryError):
        return None, (1, "does not parse: it is too complex or holds a null byte")
    deep_line = _too_deep(tree)
    if deep_line is not None:
        return None, (deep_line, f"is nested more than {MAX_NESTING} syntax levels deep, which generated test "
                                 "code never is")
    return tree, None


def _too_deep(tree: ast.AST) -> Optional[int]:
    """The line of the first node nested deeper than MAX_NESTING, found without recursion."""
    stack: list[tuple[ast.AST, int]] = [(tree, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > MAX_NESTING:
            return getattr(node, "lineno", 1)
        stack.extend((child, depth + 1) for child in ast.iter_child_nodes(node))
    return None


def module_name(path: str) -> str:
    """The import name of a bundle file: "pages/login_page.py" -> "pages.login_page"."""
    return path.removesuffix(".py").replace("/", ".")


def without_docstring(body: list[ast.stmt]) -> list[ast.stmt]:
    """A module, class or function body without its leading docstring."""
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
            and isinstance(body[0].value.value, str):
        return body[1:]
    return body


def class_assignment(node: ast.ClassDef, name: str) -> Optional[ast.Assign]:
    """The last `name = ...` statement in a class body (the one Python keeps), or None."""
    found = None
    for statement in node.body:
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1 \
                and isinstance(statement.targets[0], ast.Name) and statement.targets[0].id == name:
            found = statement
    return found


def literal_str(node: Optional[ast.AST]) -> Optional[str]:
    """The text of a string literal, or None for anything else."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def literal_int(node: Optional[ast.AST]) -> Optional[int]:
    """The value of an int literal (not a bool), or None for anything else."""
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    return None


def elements_of(node: ast.ClassDef) -> dict[str, str]:
    """member -> element_id from the class's literal ELEMENTS dict; entries that are not two string
    literals are left out."""
    assignment = class_assignment(node, "ELEMENTS")
    if assignment is None or not isinstance(assignment.value, ast.Dict):
        return {}
    found: dict[str, str] = {}
    for key, value in zip(assignment.value.keys, assignment.value.values):
        member, element_id = literal_str(key), literal_str(value)
        if member is not None and element_id is not None:
            found[member] = element_id
    return found


def split_action_name(name: str, members: dict[str, str] | set[str]) -> Optional[tuple[str, str]]:
    """(action, member) for a method named "<action>_<member>" whose member exists, else None."""
    for action in ACTION_TO_METHOD:
        member = name.removeprefix(action + "_")
        if member != name and member in members:
            return action, member
    return None


def self_member(node: ast.AST) -> Optional[str]:
    """The member name of `self.<member>`, or None."""
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "self":
        return node.attr
    return None


def method_action(method: ast.FunctionDef, elements: dict[str, str]) -> Optional[tuple[str, str]]:
    """(action, member) of an action method: from its one-line body `self.<member>.<method>(...)` when it
    has that form (the body is what runs), otherwise from its name."""
    body = without_docstring(method.body)
    if len(body) == 1 and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Call):
        func = body[0].value.func
        if isinstance(func, ast.Attribute) and func.attr in METHOD_TO_ACTION:
            member = self_member(func.value)
            if member is not None:
                return METHOD_TO_ACTION[func.attr], member
    return split_action_name(method.name, elements)


@dataclass
class PageClass:
    """A page-object class read from a page module of the bundle."""

    module: str
    path: str
    name: str
    node: ast.ClassDef
    site_path: Optional[str]
    elements: dict[str, str]
    actions: dict[str, tuple[str, str]]


def read_page_class(path: str, node: ast.ClassDef) -> PageClass:
    """The facts the extractor needs from one class of a page module."""
    elements = elements_of(node)
    actions: dict[str, tuple[str, str]] = {}
    for statement in node.body:
        if isinstance(statement, ast.FunctionDef):
            action = method_action(statement, elements)
            if action is not None:
                actions[statement.name] = action
    site_path = class_assignment(node, "path")
    return PageClass(
        module=module_name(path),
        path=path,
        name=node.name,
        node=node,
        site_path=literal_str(site_path.value) if site_path is not None else None,
        elements=elements,
        actions=actions,
    )


def page_classes(bundle: CodeBundle) -> dict[tuple[str, str], PageClass]:
    """(module, class name) -> PageClass for every top-level class of every page module that parses."""
    found: dict[tuple[str, str], PageClass] = {}
    for item in bundle.files:
        if item.role != "page_object":
            continue
        tree, _ = parse_code(item.text)
        if tree is None:
            continue
        for statement in tree.body:
            if isinstance(statement, ast.ClassDef):
                page_class = read_page_class(item.path, statement)
                found[(page_class.module, page_class.name)] = page_class
    return found


@dataclass
class StepRecord:
    """A step read from a test, with the position of its statement in the test body and the page class
    whose method it calls."""

    step: ExtractedStep
    index: int
    owner: Optional[PageClass] = None
    rejection_field: Optional[str] = None
    rejection_sample: Optional[str] = None


@dataclass
class AssertionRecord:
    """An `expect(...).<matcher>(...)` statement read from a test, with everything the intent check needs.

    `kind` is None when the target and matcher are not a form of the code shape. `negated` is True for a
    `not_` matcher other than not_to_be_checked. `literal` is False when the expected value is not a plain
    literal, so it cannot be compared. `timeout_ms` is the literal int timeout; `timeout_unreadable` is True
    when a timeout is given in any other form. `keywords` names every other keyword argument. `owner` is the
    page class of the member or text_on_page the assertion checks, if any.
    """

    case_id: Optional[str]
    matcher: str
    kind: Optional[str]
    negated: bool
    member: Optional[str]
    element_id: Optional[str]
    expected: str
    literal: bool
    timeout_ms: Optional[int]
    timeout_unreadable: bool
    keywords: list[str]
    path: str
    line: int
    index: int
    owner: Optional[PageClass] = None

    def public(self) -> Optional[ExtractedAssertion]:
        """The ExtractedAssertion this record stands for, or None for a form that names no expectation
        (an unknown form, or a `not_` matcher that inverts one)."""
        if self.kind is None or self.negated or self.case_id is None:
            return None
        return ExtractedAssertion(
            case_id=self.case_id,
            kind=self.kind,  # type: ignore[arg-type]
            member=self.member,
            element_id=self.element_id,
            expected=self.expected,
            timeout_ms=self.timeout_ms,
            path=self.path,
            line=self.line,
        )


@dataclass
class SpecTest:
    """One top-level test function of a spec, read in statement order."""

    path: str
    name: str
    line: int
    case_id: Optional[str]
    steps: list[StepRecord] = field(default_factory=list)
    assertions: list[AssertionRecord] = field(default_factory=list)

    @property
    def members(self) -> list[str]:
        """The page-object members the test acts on or asserts on, in the order the test first uses them."""
        used = sorted([(record.index, record.step.member) for record in self.steps]
                      + [(record.index, record.member) for record in self.assertions], key=lambda pair: pair[0])
        return list(dict.fromkeys(member for _, member in used if member is not None))

    @property
    def last_step_index(self) -> int:
        """The statement position of the test's last step, or -1 when it has none."""
        return self.steps[-1].index if self.steps else -1


def imported_page_classes(tree: ast.Module, classes: dict[tuple[str, str], PageClass]) -> dict[str, PageClass]:
    """name -> PageClass for each `from pages.<module> import <Class>` at the top of a spec."""
    imported: dict[str, PageClass] = {}
    for statement in tree.body:
        if isinstance(statement, ast.ImportFrom) and statement.level == 0 and statement.module:
            for alias in statement.names:
                page_class = classes.get((statement.module, alias.name))
                if page_class is not None and alias.asname is None:
                    imported[alias.name] = page_class
    return imported


def page_object_assignment(statement: ast.stmt, imported: dict[str, PageClass]) -> Optional[tuple[str, PageClass]]:
    """(variable, class) for `<variable> = <PageClass>(page)`, else None."""
    if not (isinstance(statement, ast.Assign) and len(statement.targets) == 1
            and isinstance(statement.targets[0], ast.Name) and isinstance(statement.value, ast.Call)):
        return None
    call = statement.value
    if isinstance(call.func, ast.Name) and call.func.id in imported and not call.keywords \
            and len(call.args) == 1 and isinstance(call.args[0], ast.Name) and call.args[0].id == PAGE_PARAMETER:
        return statement.targets[0].id, imported[call.func.id]
    return None


def rejection_members(call: ast.Call, page_class: PageClass) -> Optional[tuple[str, str]]:
    """Only two direct locators on the very same page object may enter the trusted helper."""
    func = call.func
    if (not isinstance(func, ast.Attribute) or not isinstance(func.value, ast.Name)
            or func.attr != "verify_blocked_submit" or call.keywords or len(call.args) != 3
            or not literal_str(call.args[2])):
        return None
    for arg in call.args[:2]:
        if (not isinstance(arg, ast.Attribute) or not isinstance(arg.value, ast.Name)
                or arg.value.id != func.value.id or arg.attr not in page_class.elements):
            return None
    return call.args[0].attr, call.args[1].attr


def read_step(call: ast.Call, objects: dict[str, PageClass], case_id: str) -> Optional[ExtractedStep]:
    """The step of `<object>.open()` or `<object>.<action method>(...)` on a known page object, else None."""
    func = call.func
    if not (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id in objects):
        return None
    page_class = objects[func.value.id]
    if pair := rejection_members(call, page_class):
        return ExtractedStep(case_id=case_id, action="click", member=pair[0],
                             element_id=page_class.elements[pair[0]], value=None, line=call.lineno)
    if func.attr == OPEN_METHOD:
        return ExtractedStep(case_id=case_id, action="goto", member=None, element_id=None,
                             value=page_class.site_path, line=call.lineno)
    if func.attr not in page_class.actions:
        return None
    action, member = page_class.actions[func.attr]
    return ExtractedStep(
        case_id=case_id,
        action=action,  # type: ignore[arg-type]
        member=member,
        element_id=page_class.elements.get(member),
        value=literal_str(call.args[0]) if call.args else None,
        line=call.lineno,
    )


def url_path(node: Optional[ast.AST]) -> Optional[str]:
    """The path of `base_url + "<path>"`, or None for any other form."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add) and isinstance(node.left, ast.Name) \
            and node.left.id == BASE_URL_PARAMETER:
        return literal_str(node.right)
    return None


def expect_target(call: ast.Call, objects: dict[str, PageClass]) -> tuple[str, Optional[str], Optional[PageClass]]:
    """What `expect(<target>)` checks: ("member", member, class), ("page", None, None), ("text", text or
    None, class) for text_on_page, or ("other", None, None)."""
    if len(call.args) != 1 or call.keywords:
        return "other", None, None
    target = call.args[0]
    if isinstance(target, ast.Name) and target.id == PAGE_PARAMETER:
        return "page", None, None
    if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id in objects:
        return "member", target.attr, objects[target.value.id]
    if isinstance(target, ast.Call) and isinstance(target.func, ast.Attribute) \
            and target.func.attr in TEXT_ON_PAGE_METHODS and isinstance(target.func.value, ast.Name) \
            and target.func.value.id in objects and len(target.args) == 1 and not target.keywords:
        return TEXT_ON_PAGE_METHODS[target.func.attr], literal_str(target.args[0]), objects[target.func.value.id]
    return "other", None, None


def read_assertion(call: ast.Call, objects: dict[str, PageClass], case_id: Optional[str], path: str,
                   index: int) -> Optional[AssertionRecord]:
    """The record of an `expect(<target>).<matcher>(...)` call, or None when the call has another form."""
    func = call.func
    if not (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Call)
            and isinstance(func.value.func, ast.Name) and func.value.func.id == "expect"):
        return None
    matcher = func.attr
    target, name, page_class = expect_target(func.value, objects)
    validity_matchers = KIND_TO_MATCHER["field_validity"]
    negated = matcher.startswith("not_") and matcher not in (CHECKED_FALSE_MATCHER, validity_matchers[1])
    base = matcher.removeprefix("not_") if negated else matcher
    argument = call.args[0] if call.args else None
    kind: Optional[str] = None
    expected: Optional[str] = ""
    member = element_id = None
    if target == "member":
        member = name
        element_id = page_class.elements.get(name) if page_class and name else None
        if matcher in validity_matchers:
            kind = "field_validity"
            expected = "valid" if matcher == validity_matchers[0] else "invalid"
            if [literal_str(arg) for arg in call.args] != ["validationMessage", ""]:
                expected = None
        elif matcher == CHECKED_FALSE_MATCHER:
            kind, expected = "checked", "false"
        elif base in ELEMENT_MATCHERS:
            kind = ELEMENT_MATCHERS[base]
            if kind == "checked":
                expected = "true"
            elif kind in TEXT_KINDS:
                expected = literal_str(argument)
            elif kind == "count":
                count = literal_int(argument)
                expected = None if count is None else str(count)
    elif target == "page" and base == URL_MATCHER:
        kind, expected = "url", url_path(argument)
    elif target == "page" and base == TITLE_MATCHER:
        kind, expected = "title", literal_str(argument)
    elif target in {"text", "exact_text"} and base == PAGE_TEXT_MATCHER:
        kind, expected = ("page_text_exact" if target == "exact_text" else "page_text"), name
    timeout_ms, timeout_unreadable, keywords = None, False, []
    for keyword in call.keywords:
        if keyword.arg == "timeout":
            timeout_ms = literal_int(keyword.value)
            timeout_unreadable = timeout_ms is None
        else:
            keywords.append(keyword.arg or "**")
    return AssertionRecord(
        case_id=case_id,
        matcher=matcher,
        kind=kind,
        negated=negated,
        member=member,
        element_id=element_id,
        expected=expected or "",
        literal=expected is not None,
        timeout_ms=timeout_ms,
        timeout_unreadable=timeout_unreadable,
        keywords=keywords,
        path=path,
        line=call.lineno,
        index=index,
        owner=page_class,
    )


def read_test(function: ast.FunctionDef, path: str, imported: dict[str, PageClass]) -> SpecTest:
    """The steps and assertions of one test function, from its top-level statements in order."""
    matched = TEST_NAME.fullmatch(function.name)
    case_id = matched.group(1) if matched else None
    test = SpecTest(path=path, name=function.name, line=function.lineno, case_id=case_id)
    objects: dict[str, PageClass] = {}
    for index, statement in enumerate(function.body):
        created = page_object_assignment(statement, imported)
        if created is not None:
            objects[created[0]] = created[1]
            continue
        if not (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call)):
            continue
        step = read_step(statement.value, objects, case_id or "")
        if step is not None:
            owner = objects[statement.value.func.value.id]
            pair = rejection_members(statement.value, owner)
            test.steps.append(StepRecord(step=step, index=index, owner=owner,
                                         rejection_field=owner.elements[pair[1]] if pair else None,
                                         rejection_sample=literal_str(statement.value.args[2]) if pair else None))
            continue
        record = read_assertion(statement.value, objects, case_id, path, index)
        if record is not None:
            test.assertions.append(record)
    return test


def spec_tests(bundle: CodeBundle) -> list[SpecTest]:
    """Every top-level `def test_...` of every spec that parses, in bundle and source order."""
    classes = page_classes(bundle)
    tests: list[SpecTest] = []
    for item in bundle.files:
        if item.role != "spec":
            continue
        tree, _ = parse_code(item.text)
        if tree is None:
            continue
        imported = imported_page_classes(tree, classes)
        for statement in tree.body:
            if isinstance(statement, ast.FunctionDef) and statement.name.startswith("test_"):
                tests.append(read_test(statement, item.path, imported))
    return tests


def extract_steps(bundle: CodeBundle) -> list[ExtractedStep]:
    """The steps of every test named after a case, in order: `open()` is a goto whose value is the page
    object's `path`; each action method gives its action, member, element_id (from ELEMENTS) and literal
    value (None when the call passes none or something other than a string literal)."""
    return [record.step for test in spec_tests(bundle) if test.case_id is not None for record in test.steps]


def extract_assertions(bundle: CodeBundle) -> list[ExtractedAssertion]:
    """The assertions of every test named after a case, in order, as the expectation each one checks.

    A `not_` matcher (other than not_to_be_checked, which is `checked` with expected "false") and any form
    outside the code shape are left out: they check no expectation the plan can have. An expected value
    that is not a plain literal is given as "", which no plan expectation of that kind can have.
    """
    found: list[ExtractedAssertion] = []
    for test in spec_tests(bundle):
        for record in test.assertions:
            public = record.public()
            if public is not None:
                found.append(public)
    return found
