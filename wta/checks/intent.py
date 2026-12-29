"""The intent check: generated code does what the approved plan says, and a repair changes only locators.

`check_intent(plan, bundle)` compares each active case of the plan with the test named after it. The test's
steps must equal the plan's steps in order, and each expected result the plan checks (observed ones and
assumptions the tester confirmed) must have exactly one assertion of the same kind, element and expected
value, after the case's last step. What is left is an issue:

- `steps_changed`: the steps differ from the plan's steps.
- `missing`: an expected result has no assertion.
- `changed`: an assertion on the same target checks something else, or runs before the last step; also an
  assumption in the plan that the tester rejected or never answered (it must be edited or struck first), and
  a bundle written for another plan (reported first, with no case id).
- `weakened`: an assertion inverts or loosens its expected result (a `not_` matcher, hidden for visible,
  contains_text for text, a long or unreadable timeout, a loosening keyword).
- `moved`: an expected result of one case is asserted in another case's test.
- `extra`: an assertion the plan does not have, a second test for a case, or a test for a struck case or for
  no case of the plan.
- `missing_case`: an active case has no test.

`check_repair_intent(old_plan, old_bundle, new_plan, new_bundle, element_map)` proves that a repair after a
page change touched only locators. `element_map` maps an old element id to its new id; an id it leaves out
is unchanged, and "" marks an element the repair could not find again, which keeps its old id wherever the
map is applied (a plan cannot hold an empty id). The new plan must equal the old one with element ids
mapped (a case that uses an unrepairable element may be struck, and its test dropped). The new code may
remove the page-object member of an unrepairable element, but only as a whole: its ELEMENTS entry, its
__init__ assignment and its action methods together. Otherwise the new code must equal the old code once
each member's locator expression and its ELEMENTS id are masked, and each ELEMENTS id must be the mapped
old id. Any other difference, including a member removed only in part, is `changed` or `weakened`, with a
message that names the file and line.

This module is pure: it reads code with `ast` only and imports only the standard library, `wta.models` and
`wta.codeshape`.
"""

from __future__ import annotations

import ast
import difflib
import math
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Optional

from wta.codeshape import ACTION_TO_METHOD, MAX_EXPECT_TIMEOUT_MS, blocked_submit_field
from wta.models import (
    PAGE_KINDS,
    PAGE_TEXT_KINDS,
    CasePlan,
    CodeBundle,
    CodeFile,
    ExpectedResult,
    ExtractedAssertion,
    IntentIssue,
    IntentReport,
    TestCase,
)

from .extract import (
    CHECKED_FALSE_MATCHER,
    TEST_NAME,
    AssertionRecord,
    SpecTest,
    elements_of,
    literal_int,
    literal_str,
    parse_code,
    self_member,
    spec_tests,
)
from .prerun import SKIP_NAMES, SLEEP_NAMES, WEAKENING_MATCHER_KEYWORDS, shown

# (planned kind, asserted kind) pairs where the assertion inverts or loosens the expected result.
WEAKER_KINDS = frozenset({
    ("visible", "hidden"), ("hidden", "visible"), ("enabled", "disabled"), ("disabled", "enabled"),
    ("text", "contains_text"), ("page_text_exact", "page_text"),
})
NO_CASE = ""  # the case_id of an issue that belongs to no case of the plan


# ------------------------------------------------------------------------------------------ small helpers


def describe_result(result: ExpectedResult) -> str:
    """An expected result in a message, without repeating a value that looks like a key."""
    target = f" on {result.element_id}" if result.element_id else ""
    value = f" {shown(result.expected)}" if result.expected else ""
    return f"{result.kind}{target}{value}"


def describe_record(record: AssertionRecord) -> str:
    """An assertion in a message: where it is and what it checks."""
    if record.kind is None:
        return f"expect(...).{record.matcher} at {record.path} line {record.line}"
    target = f" on {record.element_id or record.member}" if record.member else ""
    value = f" {shown(record.expected)}" if record.expected else ""
    negated = " (inverted)" if record.negated else ""
    return f"{record.kind}{target}{value}{negated} at {record.path} line {record.line}"


def found_of(record: AssertionRecord, case_id: str) -> Optional[ExtractedAssertion]:
    """The assertion an issue shows as found, or None for a form that names no expectation kind."""
    if record.kind is None:
        return None
    return ExtractedAssertion(
        case_id=record.case_id or case_id,
        kind=record.kind,  # type: ignore[arg-type]
        member=record.member,
        element_id=record.element_id,
        expected=record.expected,
        timeout_ms=record.timeout_ms,
        path=record.path,
        line=record.line,
    )


def checks_exactly(record: AssertionRecord, result: ExpectedResult) -> bool:
    """True when the assertion checks the expected result itself: same kind, element and literal value."""
    return record.kind == result.kind and not record.negated and record.literal \
        and record.expected == result.expected and record.element_id == result.element_id


def same_target(record: AssertionRecord, result: ExpectedResult) -> bool:
    """True when the assertion checks the same element (or, for url and page_text, the same page property)."""
    if record.kind is None:
        return False
    if result.kind in PAGE_TEXT_KINDS:
        return record.kind in PAGE_TEXT_KINDS
    if result.kind in PAGE_KINDS:
        return record.kind == result.kind
    return record.kind not in PAGE_KINDS and record.element_id == result.element_id


def weakening(record: AssertionRecord) -> Optional[str]:
    """Why an assertion that checks the right thing can still let a failure pass, or None."""
    loosening = sorted(name for name in record.keywords if name in WEAKENING_MATCHER_KEYWORDS or name == "**")
    if loosening:
        names = ", ".join("keyword arguments unpacked with **" if name == "**" else f"the keyword {name}"
                          for name in loosening)
        return f"it passes {names}, which can loosen or invert what the matcher checks"
    if record.timeout_unreadable:
        return "its timeout is not a whole number of milliseconds"
    if record.timeout_ms is not None and not 0 < record.timeout_ms <= MAX_EXPECT_TIMEOUT_MS:
        return f"its timeout of {record.timeout_ms} ms is outside 1 to {MAX_EXPECT_TIMEOUT_MS} ms"
    return None


def paired_problem(record: AssertionRecord, result: ExpectedResult) -> tuple[str, str]:
    """The problem and reason for an assertion on the expected result's target that does not check it."""
    if record.negated:
        return "weakened", "it inverts the expected result with a not_ matcher"
    if (result.kind, record.kind) in WEAKER_KINDS:
        return "weakened", f"it checks {record.kind} where the plan expects {result.kind}"
    if result.kind == record.kind == "checked" and record.expected != result.expected:
        return "weakened", "it checks the opposite checked state"
    if not record.literal:
        return "changed", "its expected value is not a plain literal"
    return "changed", "it checks something other than the expected result"


def step_text(step: tuple[str, Optional[str], Optional[str]]) -> str:
    action, element_id, value = step
    parts = [action] + ([element_id] if element_id else []) + ([shown(value)] if value is not None else [])
    return " ".join(parts)


# ------------------------------------------------------------------------------------------ check_intent


@dataclass
class CaseCheck:
    """The intent check of one active case and its test."""

    case: TestCase
    test: SpecTest
    expected: list[ExpectedResult]
    unmatched: list[int] = field(default_factory=list)  # indexes into expected
    unused: list[AssertionRecord] = field(default_factory=list)
    result_issues: dict[int, IntentIssue] = field(default_factory=dict)

    @property
    def case_id(self) -> str:
        return self.case.case_id


def check_steps(case: TestCase, test: SpecTest, goal: str = "") -> Optional[IntentIssue]:
    """steps_changed when the test's steps differ from the plan's steps in order."""
    planned = [(step.action, step.element_id, step.value) for step in case.steps]
    found = [(record.step.action, record.step.element_id, record.step.value) for record in test.steps]
    if planned == found:
        field_id = blocked_submit_field(case, goal)
        checks = [(i, r.rejection_field, r.rejection_sample) for i, r in enumerate(test.steps) if r.rejection_field]
        sample = next((s.value for s in case.steps if s.action == "fill" and s.element_id == field_id), None)
        if checks != ([(len(planned) - 1, field_id, sample)] if field_id else []):
            return IntentIssue(case_id=case.case_id, problem="steps_changed",
                               message="The click must preserve the exact reviewed browser submission check.")
        return None
    parts = []
    if len(found) != len(planned):
        parts.append(f"{test.name} ({test.path} line {test.line}) has {len(found)} steps where the plan has "
                     f"{len(planned)}")
    for index, (step, planned_step) in enumerate(zip(found, planned)):
        if step != planned_step:
            line = test.steps[index].step.line
            parts.append(f"step {index + 1} (line {line}) is {step_text(step)} where the plan's step "
                         f"{index + 1} is {step_text(planned_step)}")
            break
    return IntentIssue(case_id=case.case_id, problem="steps_changed", message="; ".join(parts) + ".")


def match_exactly(check: CaseCheck) -> int:
    """Pair each expected result with an assertion that checks it; return how many fully match."""
    matched = 0
    unused = list(check.test.assertions)
    for index, result in enumerate(check.expected):
        record = next((record for record in unused if checks_exactly(record, result)), None)
        if record is None:
            check.unmatched.append(index)
            continue
        unused.remove(record)
        reason = weakening(record)
        if reason is not None:
            check.result_issues[index] = IntentIssue(
                case_id=check.case_id, problem="weakened", expected=result, found=found_of(record, check.case_id),
                message=f"the assertion of {describe_result(result)} ({describe_record(record)}) is weakened: "
                        f"{reason}.")
        elif record.index < check.test.last_step_index:
            check.result_issues[index] = IntentIssue(
                case_id=check.case_id, problem="changed", expected=result, found=found_of(record, check.case_id),
                message=f"the assertion of {describe_result(result)} ({describe_record(record)}) runs before the "
                        "case's last step; expected results are checked after the steps.")
        else:
            matched += 1
    check.unused = unused
    return matched


def match_moved(checks: list[CaseCheck]) -> None:
    """An expected result left in one case that another case's test asserts exactly is moved."""
    for check in checks:
        for index in list(check.unmatched):
            result = check.expected[index]
            for other in checks:
                record = next((record for record in other.unused if other is not check
                               and checks_exactly(record, result)), None)
                if record is not None:
                    other.unused.remove(record)
                    check.unmatched.remove(index)
                    check.result_issues[index] = IntentIssue(
                        case_id=check.case_id, problem="moved", expected=result,
                        found=found_of(record, other.case_id),
                        message=f"{describe_result(result)} belongs to {check.case_id}, but it is asserted in the "
                                f"test of {other.case_id} ({describe_record(record)}).")
                    break


def match_pairs(check: CaseCheck) -> None:
    """An expected result left over and an assertion left over on the same target: changed or weakened.
    What is still left is missing."""
    for index in check.unmatched:
        result = check.expected[index]
        candidates = sorted((record for record in check.unused if same_target(record, result)),
                            key=lambda record: (record.kind != result.kind, record.index))
        if candidates:
            record = candidates[0]
            check.unused.remove(record)
            problem, reason = paired_problem(record, result)
            check.result_issues[index] = IntentIssue(
                case_id=check.case_id, problem=problem, expected=result,  # type: ignore[arg-type]
                found=found_of(record, check.case_id),
                message=f"the plan expects {describe_result(result)}, but the test has {describe_record(record)}: "
                        f"{reason}.")
        else:
            check.result_issues[index] = IntentIssue(
                case_id=check.case_id, problem="missing", expected=result,
                message=f"the plan expects {describe_result(result)}, but {check.test.name} ({check.test.path}) "
                        "has no assertion of it.")


def extra_issue(record: AssertionRecord, case_id: str) -> IntentIssue:
    if record.kind is None:
        message = (f"{describe_record(record)} is not a form any expected result has; the plan does not have "
                   "it.")
    else:
        message = f"the plan of {case_id} does not have the assertion {describe_record(record)}."
    return IntentIssue(case_id=case_id, problem="extra", found=found_of(record, case_id), message=message)


def check_intent(plan: CasePlan, bundle: CodeBundle) -> IntentReport:
    """Whether the bundle's specs keep every step and expected result of the approved plan (see the module
    docstring for each problem). `matched` counts the expected results asserted exactly as planned."""
    tests_by_case: dict[str, list[SpecTest]] = defaultdict(list)
    orphans: list[SpecTest] = []
    case_ids = {case.case_id for case in plan.cases}
    for test in spec_tests(bundle):
        if test.case_id in case_ids:
            tests_by_case[test.case_id].append(test)  # type: ignore[index]
        else:
            orphans.append(test)
    leading: dict[str, list[IntentIssue]] = defaultdict(list)
    checks: list[CaseCheck] = []
    matched = 0
    for case in plan.cases:
        tests = tests_by_case.get(case.case_id, [])
        if case.status != "active":
            for test in tests:
                leading[case.case_id].append(IntentIssue(
                    case_id=case.case_id, problem="extra",
                    message=f"{case.case_id} was struck from the plan, but {test.name} ({test.path} line "
                            f"{test.line}) still tests it."))
            continue
        expected: list[ExpectedResult] = []
        for result in case.expected_results:
            if result.basis == "assumption" and result.answer != "confirmed":
                state = "rejected" if result.answer == "rejected" else "not answered"
                leading[case.case_id].append(IntentIssue(
                    case_id=case.case_id, problem="changed", expected=result,
                    message=f"the plan still has the assumption {describe_result(result)}, which the tester "
                            f"{state}; it must be edited or struck before approval, so it is not checked."))
            else:
                expected.append(result)
        if not tests:
            leading[case.case_id].append(IntentIssue(
                case_id=case.case_id, problem="missing_case",
                message=f"{case.case_id} is an active case of the plan, but no spec has a test named "
                        f"test_{case.case_id}_<slug>."))
            continue
        test, *others = tests
        for other in others:
            leading[case.case_id].append(IntentIssue(
                case_id=case.case_id, problem="extra",
                message=f"{other.name} ({other.path} line {other.line}) is a second test of {case.case_id}; "
                        f"{test.name} ({test.path} line {test.line}) is the one checked."))
        steps = check_steps(case, test, plan.goal)
        if steps is not None:
            leading[case.case_id].append(steps)
        check = CaseCheck(case=case, test=test, expected=expected)
        matched += match_exactly(check)
        checks.append(check)
    match_moved(checks)
    for check in checks:
        match_pairs(check)
    by_case = {check.case_id: check for check in checks}
    issues: list[IntentIssue] = []
    if bundle.plan_id != plan.plan_id:
        issues.append(IntentIssue(
            case_id=NO_CASE, problem="changed",
            message=f"the code was written for the plan {shown(bundle.plan_id)}, but it is checked against the plan "
                    f"{shown(plan.plan_id)}."))
    for case in plan.cases:
        issues.extend(leading.get(case.case_id, []))
        check = by_case.get(case.case_id)
        if check is not None:
            issues.extend(check.result_issues[index] for index in sorted(check.result_issues))
            issues.extend(extra_issue(record, check.case_id) for record in check.unused)
    for test in orphans:
        what = f"{test.case_id} is not a case of plan {plan.plan_id}" if test.case_id else "it names no case"
        issues.append(IntentIssue(case_id=test.case_id or NO_CASE, problem="extra",
                                  message=f"{test.name} ({test.path} line {test.line}) tests nothing the plan has: "
                                          f"{what}."))
    return IntentReport(ok=not issues, issues=issues, matched=matched)


# ------------------------------------------------------------------------------------------ repairs


def mapped_ids(case: TestCase, element_map: dict[str, str]) -> dict:
    """The case as a dict with each element id moved through the map. An id the map leaves out is kept, and
    so is an id the map marks unrepairable (""), as `remap_plan` keeps it: a plan cannot hold an empty id."""
    dumped = case.model_dump()
    for item in [*dumped["steps"], *dumped["expected_results"]]:
        if item["element_id"] is not None:
            item["element_id"] = element_map.get(item["element_id"]) or item["element_id"]
    return dumped


def unrepairable_ids(case: TestCase, element_map: dict[str, str]) -> list[str]:
    return sorted({item.element_id for item in [*case.steps, *case.expected_results]
                   if item.element_id is not None and element_map.get(item.element_id) == ""})


def checked_results(case: TestCase) -> int:
    return sum(1 for result in case.expected_results if result.basis == "observed" or result.answer == "confirmed")


def compare_case(old: TestCase, new: TestCase, element_map: dict[str, str]) -> tuple[Optional[IntentIssue], bool]:
    """The issue of a case the repair changed beyond its element ids (or None), and whether the case was
    struck because it uses an element the repair could not find again."""
    case_id = old.case_id
    lost = unrepairable_ids(old, element_map)
    if old.status == "active" and lost:
        if new.status == "struck":
            return None, True
        return IntentIssue(case_id=case_id, problem="changed",
                           message=f"{case_id} uses {', '.join(lost)}, which the repair could not find again; the "
                                   "case must be struck with a reason."), False
    if old.status == "active" and new.status == "struck":
        return IntentIssue(case_id=case_id, problem="weakened",
                           message=f"the repair strikes {case_id}, though every element it uses was found again."), \
            False
    expected, found = mapped_ids(old, element_map), new.model_dump()
    if expected == found:
        return None, False
    fields = [name for name in expected if expected[name] != found[name]]
    if fields == ["steps"]:
        return IntentIssue(case_id=case_id, problem="steps_changed",
                           message=f"the repair changes the steps of {case_id} beyond the element ids the element "
                                   "map moves."), False
    return IntentIssue(case_id=case_id, problem="changed",
                       message=f"the repair changes {', '.join(fields)} of {case_id}; a repair may change only the "
                               "element ids the element map moves."), False


def mask_page(tree: ast.Module) -> dict[str, dict[str, tuple[Optional[str], int]]]:
    """Replace each member's locator expression and ELEMENTS id with a placeholder, in place; return
    class -> member -> (element id literal, line) for the ELEMENTS ids."""
    found: dict[str, dict[str, tuple[Optional[str], int]]] = {}
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        members = found.setdefault(node.name, {})
        for statement in node.body:
            if isinstance(statement, ast.Assign) and len(statement.targets) == 1 \
                    and isinstance(statement.targets[0], ast.Name) and statement.targets[0].id == "ELEMENTS" \
                    and isinstance(statement.value, ast.Dict):
                values = statement.value.values
                for index, (key, value) in enumerate(zip(statement.value.keys, values)):
                    member = literal_str(key)
                    if member is not None:
                        members[member] = (literal_str(value), value.lineno)
                        values[index] = ast.Constant(value="<element id>")
        for statement in node.body:
            if isinstance(statement, ast.FunctionDef) and statement.name == "__init__":
                for item in statement.body:
                    if isinstance(item, ast.Assign) and len(item.targets) == 1 \
                            and self_member(item.targets[0]) in members:
                        item.value = ast.Constant(value="<locator>")
    return found


def is_elements_dict(statement: ast.stmt) -> bool:
    """True for `ELEMENTS = {...}` with a literal dict."""
    return isinstance(statement, ast.Assign) and len(statement.targets) == 1 \
        and isinstance(statement.targets[0], ast.Name) and statement.targets[0].id == "ELEMENTS" \
        and isinstance(statement.value, ast.Dict)


def assigns_member(statement: ast.stmt, member: str) -> bool:
    """True for `self.<member> = ...`."""
    return isinstance(statement, ast.Assign) and len(statement.targets) == 1 \
        and self_member(statement.targets[0]) == member


def action_method_names(member: str) -> set[str]:
    return {f"{action}_{member}" for action in ACTION_TO_METHOD}


def has_member_part(node: ast.ClassDef, member: str) -> bool:
    """True when the class still has any part of the member: its ELEMENTS entry, an assignment to it in
    __init__ or one of its action methods."""
    methods = action_method_names(member)
    for statement in node.body:
        if is_elements_dict(statement) \
                and member in [literal_str(key) for key in statement.value.keys]:  # type: ignore[attr-defined]
            return True
        if isinstance(statement, ast.FunctionDef):
            if statement.name in methods:
                return True
            if statement.name == "__init__" and any(assigns_member(item, member) for item in statement.body):
                return True
    return False


def remove_member(node: ast.ClassDef, member: str) -> None:
    """Remove, in place, the member's ELEMENTS entry, its __init__ assignment and its action methods."""
    methods = action_method_names(member)
    kept: list[ast.stmt] = []
    for statement in node.body:
        if isinstance(statement, ast.FunctionDef) and statement.name in methods:
            continue
        if is_elements_dict(statement):
            entries = statement.value  # type: ignore[attr-defined]
            pairs = [(key, value) for key, value in zip(entries.keys, entries.values) if literal_str(key) != member]
            entries.keys, entries.values = [key for key, _ in pairs], [value for _, value in pairs]
        elif isinstance(statement, ast.FunctionDef) and statement.name == "__init__":
            statement.body = [item for item in statement.body if not assigns_member(item, member)]
        kept.append(statement)
    node.body = kept


def drop_removed_members(old_tree: ast.Module, new_tree: ast.Module, element_map: dict[str, str]) -> None:
    """Take out of the old page module, in place, each member of an element the repair could not find
    again ("" in the map) that the new version removed completely, so that removal is no difference. Any
    other member stays, as does one the new version removed only in part, so the comparison reports what
    was removed."""
    new_classes = {node.name: node for node in new_tree.body if isinstance(node, ast.ClassDef)}
    for node in old_tree.body:
        new_class = new_classes.get(node.name) if isinstance(node, ast.ClassDef) else None
        if new_class is None:
            continue
        for member, element_id in elements_of(node).items():  # type: ignore[arg-type]
            if element_map.get(element_id) == "" and not has_member_part(new_class, member):
                remove_member(node, member)  # type: ignore[arg-type]


def drop_tests(tree: ast.Module, case_ids: set[str]) -> None:
    """Remove, in place, the top-level tests of the given cases."""
    def keep(statement: ast.stmt) -> bool:
        matched = TEST_NAME.fullmatch(statement.name) if isinstance(statement, ast.FunctionDef) else None
        return matched is None or matched.group(1) not in case_ids
    tree.body = [statement for statement in tree.body if keep(statement)]


@dataclass
class Statement:
    """One statement of a file, keyed by where it sits and what it is without its nested statements."""

    key: str
    line: int
    node: ast.stmt


def nested_holders(node: ast.stmt) -> list[ast.AST]:
    """The statement and its except handlers and match cases: the nodes that hold statement lists."""
    holders: list[ast.AST] = [node]
    for _, value in ast.iter_fields(node):
        if isinstance(value, list):
            holders.extend(item for item in value if isinstance(item, (ast.excepthandler, ast.match_case)))
    return holders


def statement_lists(holder: ast.AST) -> list[tuple[str, list[ast.stmt]]]:
    return [(name, value) for name, value in ast.iter_fields(holder)
            if isinstance(value, list) and value and isinstance(value[0], ast.stmt)]


def statement_key(node: ast.stmt) -> str:
    """ast.dump of the statement with its nested statement lists left out (they are listed on their own)."""
    saved: list[tuple[ast.AST, str, list[ast.stmt]]] = []
    for holder in nested_holders(node):
        for name, value in statement_lists(holder):
            saved.append((holder, name, value))
            setattr(holder, name, [])
    try:
        return ast.dump(node)
    finally:
        for holder, name, value in saved:
            setattr(holder, name, value)


def flatten(tree: ast.Module) -> list[Statement]:
    """Every statement of the file in source order, each keyed with the chain of blocks it sits in."""
    found: list[Statement] = []
    stack: list[tuple[list[ast.stmt], str]] = [(tree.body, "")]
    while stack:
        body, context = stack.pop()
        for node in body:
            found.append(Statement(key=f"{context}|{statement_key(node)}", line=node.lineno, node=node))
            for holder in nested_holders(node):
                for name, value in statement_lists(holder):
                    stack.append((value, f"{context}/{type(node).__name__}.{type(holder).__name__}.{name}"))
    found.sort(key=lambda item: (item.line, item.node.col_offset))
    return found


def weakening_marks(statements: list[Statement]) -> tuple[set[str], float, int]:
    """What in these statements can let a failing test pass: the weakening forms used, the longest timeout
    (infinite when one cannot be read) and the number of assertions."""
    marks: set[str] = set()
    timeout = 0.0
    assertions = 0
    for statement in statements:
        for node in ast.walk(statement.node):
            if isinstance(node, (ast.Try, ast.TryStar)):
                marks.add("a try block")
            elif isinstance(node, (ast.Assert, ast.Return)):
                marks.add(f"a bare {type(node).__name__.lower()}")
            elif isinstance(node, ast.Attribute):
                if node.attr.startswith("not_") and node.attr != CHECKED_FALSE_MATCHER:
                    marks.add("an inverted not_ matcher")
                if node.attr in SKIP_NAMES or node.attr in SLEEP_NAMES:
                    marks.add(f"{node.attr}()")
                if isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name) \
                        and node.value.func.id == "expect":
                    assertions += 1
            elif isinstance(node, ast.Name) and node.id in SLEEP_NAMES:
                marks.add(f"{node.id}()")
            elif isinstance(node, ast.keyword):
                if node.arg == "timeout":
                    value = literal_int(node.value)
                    timeout = max(timeout, math.inf if value is None or value <= 0 else value)
                elif node.arg is None or node.arg in WEAKENING_MATCHER_KEYWORDS or node.arg == "force":
                    marks.add(f"{node.arg}=" if node.arg else "**")
    return marks, timeout, assertions


def repair_problem(old: list[Statement], new: list[Statement]) -> tuple[str, str]:
    """changed, or weakened with the reason, for one block of differing statements."""
    old_marks, old_timeout, old_assertions = weakening_marks(old)
    new_marks, new_timeout, new_assertions = weakening_marks(new)
    reasons = sorted(new_marks - old_marks)
    if new_timeout > old_timeout:
        reasons.append("a longer timeout")
    if new_assertions < old_assertions:
        reasons.append("fewer assertions")
    if reasons:
        return "weakened", f"; it weakens the test with {', '.join(reasons)}"
    return "changed", ""


def statements_text(statements: list[Statement]) -> str:
    return "1 statement" if len(statements) == 1 else f"{len(statements)} statements"


def case_at(tree: ast.Module, line: int) -> str:
    """The case whose test holds the line, or "" when no test does."""
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.lineno <= line <= (node.end_lineno or node.lineno):
            matched = TEST_NAME.fullmatch(node.name)
            return matched.group(1) if matched else NO_CASE
    return NO_CASE


def compare_file(path: str, old: CodeFile, new: CodeFile, element_map: dict[str, str],
                 dropped: set[str]) -> list[IntentIssue]:
    """The differences between two versions of one file beyond the locators and ELEMENTS ids. The two
    versions share a path, so they share a role (the model ties a file's role to its folder)."""
    old_tree, old_problem = parse_code(old.text)
    new_tree, new_problem = parse_code(new.text)
    if old_tree is None or new_tree is None:
        which, problem = ("old", old_problem) if old_tree is None else ("new", new_problem)
        line, reason = problem  # type: ignore[misc]
        return [IntentIssue(case_id=NO_CASE, problem="changed",
                            message=f"{path} line {line}: the {which} version {reason}, so the repair cannot be "
                                    "compared.")]
    issues: list[IntentIssue] = []
    if old.role == "page_object":
        drop_removed_members(old_tree, new_tree, element_map)
        old_ids, new_ids = mask_page(old_tree), mask_page(new_tree)
        for class_name, members in old_ids.items():
            for member, (old_id, _) in members.items():
                if member not in new_ids.get(class_name, {}) or old_id is None:
                    continue  # the code comparison reports a member that is gone or an id that is no literal
                new_id, line = new_ids[class_name][member]
                wanted = element_map.get(old_id) or old_id  # an unrepairable element ("") keeps its old id
                if new_id != wanted:
                    names = "no element id written as a plain string" if new_id is None else shown(new_id)
                    moves = (f"the repair could not find {old_id} again, so a member that stays keeps {old_id}"
                             if element_map.get(old_id) == "" else f"the element map moves {old_id} to {wanted}")
                    issues.append(IntentIssue(
                        case_id=NO_CASE, problem="changed",
                        message=f"{path} line {line}: the member {member} names {names}, but {moves}."))
    else:
        drop_tests(old_tree, dropped)
        drop_tests(new_tree, dropped)
    old_statements, new_statements = flatten(old_tree), flatten(new_tree)
    matcher = difflib.SequenceMatcher(None, [item.key for item in old_statements],
                                      [item.key for item in new_statements], autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        removed, added = old_statements[i1:i2], new_statements[j1:j2]
        problem, reason = repair_problem(removed, added)
        if added:
            line, case_id = added[0].line, case_at(new_tree, added[0].line)
            what = "changes this code" if removed else f"adds {statements_text(added)} here"
        else:
            line, case_id = removed[0].line, case_at(old_tree, removed[0].line)
            what = f"removes {statements_text(removed)} that the old version had here"
        issues.append(IntentIssue(
            case_id=case_id, problem=problem,  # type: ignore[arg-type]
            message=f"{path} line {line}: the repair {what}; a repair may change only locators and ELEMENTS "
                    f"ids{reason}."))
    return issues


def compare_bundles(old: CodeBundle, new: CodeBundle, element_map: dict[str, str],
                    dropped: set[str]) -> list[IntentIssue]:
    old_files = {item.path: item for item in old.files}
    new_files = {item.path: item for item in new.files}
    issues: list[IntentIssue] = []
    for path in sorted(old_files.keys() | new_files.keys()):
        if path not in new_files:
            issues.append(IntentIssue(case_id=NO_CASE, problem="changed",
                                      message=f"{path} line 1: the repair removes this file."))
        elif path not in old_files:
            issues.append(IntentIssue(case_id=NO_CASE, problem="changed",
                                      message=f"{path} line 1: the repair adds this file."))
        else:
            issues.extend(compare_file(path, old_files[path], new_files[path], element_map, dropped))
    return issues


def check_repair_intent(old_plan: CasePlan, old_bundle: CodeBundle, new_plan: CasePlan, new_bundle: CodeBundle,
                        element_map: dict[str, str]) -> IntentReport:
    """Whether a repair changed only locators (see the module docstring). `matched` counts the expected
    results of the new plan's active cases that the repair kept unchanged."""
    issues: list[IntentIssue] = []
    if old_plan.goal != new_plan.goal:
        issues.append(IntentIssue(case_id=NO_CASE, problem="changed", message="the repair changes the plan's goal."))
    new_cases = {case.case_id: case for case in new_plan.cases}
    old_ids = {case.case_id for case in old_plan.cases}
    dropped: set[str] = set()
    matched = 0
    for old in old_plan.cases:
        new = new_cases.get(old.case_id)
        if new is None:
            issues.append(IntentIssue(case_id=old.case_id, problem="missing_case",
                                      message=f"the repair removes {old.case_id} from the plan."))
            continue
        issue, struck = compare_case(old, new, element_map)
        if issue is not None:
            issues.append(issue)
        elif struck:
            dropped.add(old.case_id)
        elif new.status == "active":
            matched += checked_results(new)
    for new in new_plan.cases:
        if new.case_id not in old_ids:
            issues.append(IntentIssue(case_id=new.case_id, problem="extra",
                                      message=f"the repair adds {new.case_id} to the plan."))
    issues.extend(compare_bundles(old_bundle, new_bundle, element_map, dropped))
    return IntentReport(ok=not issues, issues=issues, matched=matched)
