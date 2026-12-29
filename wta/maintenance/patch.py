"""The page-object patch: an approved repair, or the removal of an unrepairable member, as an exact edit.

A page object in the code shape of `wta/codeshape.py` names each element it uses twice: once as an entry
of its literal `ELEMENTS` dict (member name -> element id) and once as a `self.<member> = <locator>`
assignment in `__init__`. Its action methods are named `<action>_<member>`, for example
`fill_email_address_field`.

- `patch_member` rewrites only the locator expression of the one `__init__` assignment and the element id
  of the one `ELEMENTS` entry. Every other byte of every file stays as it was.
- `remove_member` removes only that `ELEMENTS` entry, that assignment and the member's action methods.
- `remap_plan` moves a plan to the new inspection: element ids follow the element map and the cases the
  tester could not repair are struck with their reasons.

The edits are found with `ast` and applied as text spans, never by printing a rewritten tree, so comments
and formatting outside the edited spans survive. `ast` reports columns in UTF-8 bytes; they are turned
into character offsets line by line, so a non-ASCII name before an edit never shifts it.

`page_members` and `locator_of` are shared with drift.py, which reads the same members.

This module is pure: it imports only the standard library and `wta.models`, reads no file and never runs
the code it edits.
"""

from __future__ import annotations

import ast
import json
import re
import tokenize
from collections.abc import Callable
from dataclasses import dataclass
from typing import Optional, get_args

from wta.models import CaseStep, CasePlan, CodeBundle, CodeFile, ExpectedResult, StepAction, TestCase

# A member's action methods: "<action>_<member>" for every step action.
ACTION_PREFIXES: tuple[str, ...] = tuple(f"{action}_" for action in get_args(StepAction))

# What may follow an ELEMENTS entry on its last line for the entry to own that line.
_ENTRY_LINE_END = re.compile(r"\s*,?\s*(#.*)?")


@dataclass(frozen=True)
class _PageClass:
    """One class of a page-object module, as far as members are concerned."""

    path: str
    name: str
    entries: list[tuple[ast.Constant, ast.Constant]]  # ELEMENTS (key, value) nodes, in source order
    assignments: dict[str, list[ast.Assign]]  # member -> its `self.<member> = ...` statements in __init__
    methods: list[ast.FunctionDef]  # every method of the class body


@dataclass(frozen=True)
class MemberSource:
    """Where one page-object member is written: its file and class, its ELEMENTS entry and its assignment."""

    member: str
    path: str
    class_name: str
    element_id: str
    locator: str  # the assignment's value, as written
    entry: tuple[ast.Constant, ast.Constant]
    assignment: ast.Assign
    methods: list[ast.FunctionDef]  # the member's action methods


def parse_file(item: CodeFile) -> ast.Module:
    """Parse a generated file with its path in any diagnostic."""
    try:
        return ast.parse(item.text, filename=item.path)
    except SyntaxError as error:
        raise ValueError(f"{item.path} does not parse: {error.msg} (line {error.lineno})") from None


def _string(node: Optional[ast.expr]) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def _elements_entries(path: str, class_node: ast.ClassDef) -> list[tuple[ast.Constant, ast.Constant]]:
    entries: list[tuple[ast.Constant, ast.Constant]] = []
    for statement in class_node.body:
        if not (isinstance(statement, ast.Assign) and len(statement.targets) == 1
                and isinstance(statement.targets[0], ast.Name) and statement.targets[0].id == "ELEMENTS"):
            continue
        value = statement.value
        if not (isinstance(value, ast.Dict) and all(_string(key) for key in value.keys)
                and all(_string(item) for item in value.values)):
            raise ValueError(f"ELEMENTS of {class_node.name} in {path} is not a literal dict of member names to "
                             f"element ids")
        entries.extend(zip(value.keys, value.values))
    return entries


def _self_assignments(class_node: ast.ClassDef) -> dict[str, list[ast.Assign]]:
    found: dict[str, list[ast.Assign]] = {}
    for method in class_node.body:
        if not (isinstance(method, ast.FunctionDef) and method.name == "__init__"):
            continue
        for statement in method.body:
            if not (isinstance(statement, ast.Assign) and len(statement.targets) == 1):
                continue
            target = statement.targets[0]
            if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == "self":
                found.setdefault(target.attr, []).append(statement)
    return found


def _page_classes(bundle: CodeBundle) -> list[_PageClass]:
    classes: list[_PageClass] = []
    for item in bundle.files:
        if item.role != "page_object":
            continue
        for node in parse_file(item).body:
            if isinstance(node, ast.ClassDef):
                classes.append(_PageClass(
                    path=item.path,
                    name=node.name,
                    entries=_elements_entries(item.path, node),
                    assignments=_self_assignments(node),
                    methods=[method for method in node.body if isinstance(method, ast.FunctionDef)],
                ))
    return classes


def _locate(classes: list[_PageClass], texts: dict[str, str], member: str) -> MemberSource:
    entries = [(page_class, entry) for page_class in classes for entry in page_class.entries
               if entry[0].value == member]
    assignments = [(page_class, node) for page_class in classes for node in page_class.assignments.get(member, [])]
    if not entries and not assignments:
        raise ValueError(f"the page objects have no member {member!r}")
    if len(entries) > 1 or len(assignments) > 1:
        raise ValueError(f"member {member!r} is defined more than once in the page objects")
    if not entries:
        raise ValueError(f"member {member!r} has a self.{member} = ... assignment but no ELEMENTS entry")
    if not assignments:
        raise ValueError(f"member {member!r} has an ELEMENTS entry but no self.{member} = ... assignment in "
                         f"__init__")
    (entry_class, entry), (assignment_class, assignment) = entries[0], assignments[0]
    if entry_class is not assignment_class:
        raise ValueError(f"member {member!r} has its ELEMENTS entry and its assignment in different classes "
                         f"({entry_class.name} and {assignment_class.name})")
    names = {prefix + member for prefix in ACTION_PREFIXES}
    raw_locator = ast.get_source_segment(texts[entry_class.path], assignment.value)
    # The AST omits surrounding parentheses; a multiline chain needs them to parse by itself.
    locator = raw_locator if raw_locator and _single_expression(raw_locator.strip()) else ast.unparse(assignment.value)
    return MemberSource(
        member=member,
        path=entry_class.path,
        class_name=entry_class.name,
        element_id=entry[1].value,
        locator=locator,
        entry=entry,
        assignment=assignment,
        methods=[method for method in entry_class.methods if method.name in names],
    )


def page_members(bundle: CodeBundle) -> list[MemberSource]:
    """Every member of the bundle's page objects, in the order of their ELEMENTS entries, file by file.

    Raises ValueError when a page object does not parse, when an ELEMENTS dict is not a literal dict of
    strings, or when a member's entry and its single `__init__` assignment cannot both be found once in
    one class.
    """
    classes = _page_classes(bundle)
    texts = {item.path: item.text for item in bundle.files}
    return [_locate(classes, texts, key.value) for page_class in classes for key, _ in page_class.entries]


def locator_of(expression: str) -> str:
    """A locator expression in one canonical spelling (ast.unparse), so that quoting and spacing never make
    two equal locators look different; the trimmed text when it does not parse."""
    try:
        # AST source spans omit outer grouping, which a multiline method chain needs to parse.
        return ast.unparse(ast.parse(f"(\n{expression.strip()}\n)", mode="eval").body)
    except SyntaxError:
        return expression.strip()


# ------------------------------------------------------------------------------------------- spans


class _Text:
    """A file's text with the conversion from ast positions (line, UTF-8 byte column) to text offsets."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.lines = text.split("\n")
        self.starts: list[int] = []
        offset = 0
        for line in self.lines:
            self.starts.append(offset)
            offset += len(line) + 1

    def offset(self, lineno: int, byte_column: int) -> int:
        line = self.lines[lineno - 1]
        return self.starts[lineno - 1] + len(line.encode("utf-8")[:byte_column].decode("utf-8"))

    def start(self, node: ast.AST) -> int:
        return self.offset(node.lineno, node.col_offset)

    def end(self, node: ast.AST) -> int:
        return self.offset(node.end_lineno, node.end_col_offset)

    def line_start(self, lineno: int) -> int:
        return self.starts[lineno - 1]

    def token_offset(self, position: tuple[int, int]) -> int:
        """Token columns count characters, including non-ASCII characters."""
        line, column = position
        return self.line_start(line) + column

    def line_end(self, lineno: int) -> int:
        """The offset just after the line's line break (or the end of the text on the last line)."""
        return min(self.starts[lineno - 1] + len(self.lines[lineno - 1]) + 1, len(self.text))

    def before(self, offset: int, lineno: int) -> str:
        return self.text[self.line_start(lineno):offset]

    def after(self, offset: int, lineno: int) -> str:
        return self.text[offset:self.starts[lineno - 1] + len(self.lines[lineno - 1])]


def _apply(text: str, edits: list[tuple[int, int, str]]) -> str:
    """`text` with each (start, end, replacement) applied; the spans never overlap."""
    for start, end, replacement in sorted(edits, reverse=True):
        text = text[:start] + replacement + text[end:]
    return text


def _with_file(bundle: CodeBundle, path: str, text: str) -> CodeBundle:
    files = [CodeFile(path=item.path, role=item.role, text=text) if item.path == path else item
             for item in bundle.files]
    return CodeBundle(**{**dict(bundle), "files": files})


def _whole_lines(source: _Text, first_lineno: int, node: ast.AST, what: str) -> tuple[int, int]:
    """The span of the whole lines from `first_lineno` to the end of `node`, which must own those lines:
    nothing but indentation before it and nothing but a comment after it."""
    if source.before(source.offset(first_lineno, _first_column(node, first_lineno)), first_lineno).strip():
        raise ValueError(f"{what} shares its line with other code")
    rest = source.after(source.end(node), node.end_lineno).strip()
    if rest and not rest.startswith("#"):
        raise ValueError(f"{what} shares its line with other code")
    return source.line_start(first_lineno), source.line_end(node.end_lineno)


def _first_column(node: ast.AST, first_lineno: int) -> int:
    decorators = [item for item in getattr(node, "decorator_list", []) if item.lineno == first_lineno]
    # A decorator's node starts after its "@".
    return decorators[0].col_offset - 1 if decorators else node.col_offset


def _method_span(source: _Text, method: ast.FunctionDef) -> tuple[int, int]:
    first = min([method.lineno] + [item.lineno for item in method.decorator_list])
    start, end = _whole_lines(source, first, method, f"method {method.name}")
    # Take the blank lines that separate the method from the statement above it, so that removing a method
    # leaves one blank line between its neighbours rather than two.
    lineno = first - 1
    while lineno >= 1 and not source.lines[lineno - 1].strip():
        start = source.line_start(lineno)
        lineno -= 1
    return start, end


def _physical_readline(text: str) -> Callable[[], str]:
    """Feed tokenize only LF-delimited source lines; Unicode separators inside comments are text."""
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]] + [parts[-1]]
    cursor = iter(lines)
    return lambda: next(cursor, "")


def _entry_spans(source: _Text, located: MemberSource) -> list[tuple[int, int]]:
    # Each key and value is a string literal. Its AST span excludes grouping parentheses. Find
    # the surrounding dictionary delimiters in the token stream, ignoring commas inside comments.
    tokens = [t for t in tokenize.generate_tokens(_physical_readline(source.text))
              if t.type in (tokenize.STRING, tokenize.OP)]
    key, value = located.entry
    key_start, value_end = source.start(key), source.end(value)
    first = next(i for i, t in enumerate(tokens) if source.token_offset(t.start) == key_start)
    last = next(i for i, t in enumerate(tokens) if source.token_offset(t.end) == value_end)
    while tokens[first - 1].string == "(":
        first -= 1
    while tokens[last + 1].string == ")":
        last += 1
    opening, closing = tokens[first], tokens[last]
    before, after = tokens[first - 1], tokens[last + 1]
    start, end = source.token_offset(opening.start), source.token_offset(closing.end)
    first_line, last_line = opening.start[0], closing.end[0]
    owns_lines = (not source.before(start, first_line).strip()
                  and _ENTRY_LINE_END.fullmatch(source.after(end, last_line)) is not None)
    trailing_comma = after.string == ","
    if owns_lines:
        spans = [(source.line_start(first_line), source.line_end(last_line))]
        if trailing_comma and after.start[0] > last_line:
            spans.append((source.token_offset(after.start), source.token_offset(after.end)))
        return spans
    if trailing_comma and tokens[last + 2].string != "}" and tokens[last + 2].start[0] == last_line:
        return [(start, source.token_offset(tokens[last + 2].start))]
    if before.string == "," and before.start[0] == first_line and (
            not trailing_comma or tokens[last + 2].string == "}"):
        return [(source.token_offset(before.start), end)]
    spans = [(start, end)]
    if trailing_comma:
        spans.append((source.token_offset(after.start), source.token_offset(after.end)))
    return spans


def _single_expression(text: str) -> bool:
    try:
        ast.parse(text, mode="eval")
    except SyntaxError:
        return False
    tokens = tokenize.generate_tokens(_physical_readline(text))
    return all(token.type != tokenize.COMMENT for token in tokens)


# ------------------------------------------------------------------------------------- public API


def patch_member(bundle: CodeBundle, member: str, new_locator: str, new_element_id: str) -> CodeBundle:
    """The bundle with only `member`'s locator expression and ELEMENTS element id rewritten.

    Raises ValueError when the new locator is not one Python expression without a comment (spaces around it are
    trimmed), when the element id is empty, or when the member is missing or written more than once.
    """
    locator = new_locator.strip()
    if not _single_expression(locator):
        raise ValueError(f"the new locator must be one Python expression without a comment "
                         f"(got {new_locator!r})")
    if not new_element_id.strip():
        raise ValueError("the new element id is empty")
    classes = _page_classes(bundle)
    texts = {item.path: item.text for item in bundle.files}
    located = _locate(classes, texts, member)
    source = _Text(texts[located.path])
    value = located.entry[1]
    edits = [
        (source.start(located.assignment.value), source.end(located.assignment.value), locator),
        (source.start(value), source.end(value), json.dumps(new_element_id)),
    ]
    return _with_file(bundle, located.path, _apply(source.text, edits))


def remove_member(bundle: CodeBundle, member: str) -> CodeBundle:
    """The bundle without `member`: its ELEMENTS entry, its `__init__` assignment and its action methods
    `<action>_<member>` are removed, and nothing else.

    Raises ValueError when the member is missing or written more than once, or when the assignment or an
    action method shares its line with other code.
    """
    classes = _page_classes(bundle)
    texts = {item.path: item.text for item in bundle.files}
    located = _locate(classes, texts, member)
    source = _Text(texts[located.path])
    spans = _entry_spans(source, located)
    spans.append(_whole_lines(source, located.assignment.lineno, located.assignment, f"the assignment of {member!r}"))
    spans.extend(_method_span(source, method) for method in located.methods)
    return _with_file(bundle, located.path, _apply(source.text, [(start, end, "") for start, end in spans]))


def remap_plan(plan: CasePlan, element_map: dict[str, str], new_inspection_id: str,
               struck: dict[str, str]) -> CasePlan:
    """The plan moved to the new inspection.

    Every element id in every case, active or struck, is replaced by its entry in `element_map`; an id
    that is not in the map, or whose entry is "" (an unrepairable member), keeps its old id. Each case
    named in `struck` is struck with the reason given. Raises ValueError for a struck case id the plan
    does not have, and for an empty reason.
    """
    unknown = sorted(set(struck) - {case.case_id for case in plan.cases})
    if unknown:
        raise ValueError(f"cannot strike {', '.join(unknown)}: the plan has no such case")

    def mapped(element_id: Optional[str]) -> Optional[str]:
        if element_id is None:
            return None
        return element_map.get(element_id) or element_id

    cases: list[TestCase] = []
    for case in plan.cases:
        steps = [CaseStep(action=step.action, element_id=mapped(step.element_id), value=step.value)
                 for step in case.steps]
        expected = [ExpectedResult(**{**dict(result), "element_id": mapped(result.element_id)})
                    for result in case.expected_results]
        status, reason = ("struck", struck[case.case_id]) if case.case_id in struck else (case.status,
                                                                                          case.struck_reason)
        cases.append(TestCase(**{**dict(case), "steps": steps, "expected_results": expected, "status": status,
                                 "struck_reason": reason}))
    return CasePlan(**{**dict(plan), "inspection_id": new_inspection_id, "cases": cases})
