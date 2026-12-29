"""The pre-run check: what generated test code must pass before it may run.

`check_bundle` reads every file of a code bundle with `ast` and never imports, compiles or runs it. It
proves that the code has the code shape of wta/codeshape.py, calls only what an allow-list names, uses
only locators the inspector observed for the element each member names (unique where an action or a
non-count assertion uses them), cannot weaken a test, and holds nothing that looks like a key. Each problem
is a CheckIssue with the file and line; the report is ok only when no issue is an error.

The rules, by name:

- `syntax`: a file does not parse, or is nested too deeply to check.
- `forbidden_import`: an import outside ALLOWED_IMPORTS (`pages.*` only in specs, only a page module of
  the bundle and a class it defines).
- `forbidden_call`: disallowed calls, names that reach Python's internals, underscore
  attributes, and Playwright calls that leave the page object's control (goto, evaluate, route, first,
  last, nth, filter and others).
- `not_allowed_method`: a call the allow-list does not name for that place.
- `not_allowed_kwarg`: a keyword argument the allow-list does not name.
- `shape`: the module, class and function layout of the code shape, file names included; also a bundle
  written for another inspection or plan than the one it is checked against (path "", line 0), and an
  observed locator expression that is not a plain locator chain (see `is_locator_chain`), which is then
  checked as ordinary code instead of being exempt.
- `unobserved_locator`: a member's locator is not an observed expression of its ELEMENTS element.
- `not_unique`: an action or a non-count assertion uses a member whose locator matched several elements.
- `raw_locator_in_spec`: a spec builds a locator itself.
- `weakened`: code that can make a failing test pass (skips, try, bare asserts, sleeps, force, long or
  unreadable timeouts, inverted or loosened matchers, an expect with no matcher, an early return).
- `secret`: a string or comment that looks like a key, a read of the environment, or a file whose comments
  cannot be read (it fails closed).
- `unused_member` (a warning): a member that no test of an active case uses.

This module is pure: it imports only the standard library, `wta.models` and `wta.codeshape`.
"""

from __future__ import annotations

import ast
import io
import keyword
import re
import sys
import tokenize
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Optional, get_args

from wta.codeshape import (
    ACTION_TO_METHOD,
    ALLOWED_IMPORTS,
    KIND_TO_MATCHER,
    MAX_EXPECT_TIMEOUT_MS,
    content_hash,
    count_bindings,
    render_code_text,
)
from wta.models import CasePlan, CheckIssue, CodeBundle, CodeFile, Inspection, Locator, PreRunReport, StepAction

from .extract import (
    BASE_URL_PARAMETER,
    OPEN_METHOD,
    PAGE_PARAMETER,
    TEXT_KINDS,
    TEXT_ON_PAGE_METHODS,
    PageClass,
    elements_of,
    expect_target,
    imported_page_classes,
    literal_int,
    literal_str,
    module_name,
    page_classes,
    page_object_assignment,
    parse_code,
    read_assertion,
    rejection_members,
    self_member,
    spec_tests,
    split_action_name,
    url_path,
    without_docstring,
)

# ------------------------------------------------------------------------------------------ file names

# The path each role must have (as CodeFile requires; checked again here for bundles built without
# validation) and how the rule reads in a message.
FILE_PATTERNS = {
    "page_object": (re.compile(r"pages/[a-z][a-z0-9_]*_page\.py"), "pages/<name>_page.py"),
    "spec": (re.compile(r"specs/test_[a-z0-9_]+\.py"), "specs/test_<name>.py"),
}
FOLDER_ROLES = {"pages": "page_object", "specs": "spec"}
# File names that pytest or Python treat specially, or that would replace a module the run imports.
SPECIAL_FILE_NAMES = {
    "conftest": "pytest loads it by itself, so it could change how every test runs",
    "__init__": "it turns the folder into a package",
    "__main__": "Python runs it when the folder is run",
    "wta_base": "it would replace the assistant's BasePage",
    "pages": "it would replace the pages package",
    "specs": "it would replace the specs folder",
    "sitecustomize": "Python runs it at start-up",
    "usercustomize": "Python runs it at start-up",
}
# The top-level modules installed with the assistant (requirements.txt and their dependencies). A
# generated file with one of these names would be imported in its place.
INSTALLED_MODULES = frozenset({
    "PIL", "_cffi_backend", "_pytest", "_yaml", "annotated_doc", "annotated_types", "anyio", "certifi", "cffi",
    "charset_normalizer", "click", "colorama", "coverage", "cryptography", "distro", "dotenv", "fastapi",
    "filelock", "flatbuffers", "fsspec", "google", "greenlet", "h11", "hf_xet", "httpcore", "httptools", "httpx",
    "huggingface_hub", "idna", "iniconfig", "jinja2", "markupsafe", "numpy", "onnxruntime", "opentelemetry",
    "packaging", "pip", "playwright", "pluggy", "py", "pyasn1", "pyasn1_modules", "pycparser", "pydantic",
    "pydantic_core", "pygments", "pytest", "pytest_asyncio", "pytest_cov", "pytest_playwright", "requests",
    "slugify", "sniffio", "starlette", "tenacity", "text_unidecode", "tokenizers", "tqdm", "truststore",
    "typing_extensions", "typing_inspection", "urllib3", "uvicorn", "watchfiles", "websockets", "yaml",
    "wta", "tests", "scripts",
})

# ------------------------------------------------------------------------------------------ code shape

SITE_PATH = re.compile(r"/(?![/\\])[^\\\x00-\x1f\x7f]*")  # as wta.models: one "/", then no "\" or control
SPEC_TEST_NAME = re.compile(r"test_(c[0-9]{2})_[a-z0-9][a-z0-9_]*")
CLASS_NAME = re.compile(r"[A-Z][A-Za-z0-9]*")
MEMBER_NAME = re.compile(r"[a-z][a-z0-9_]*")
# Names BasePage already has, and the ELEMENTS table: a member with one of these names would hide them.
BASE_PAGE_NAMES = frozenset({"page", "path", "open", "verify_blocked_submit", *TEXT_ON_PAGE_METHODS, "ELEMENTS"})
STEP_ACTIONS: tuple[str, ...] = get_args(StepAction)
VALUE_ACTIONS = frozenset({"fill", "select", "press"})
ACTION_METHODS = frozenset(ACTION_TO_METHOD.values())
ALLOWED_MATCHERS = frozenset(
    name for matcher in KIND_TO_MATCHER.values() for name in (matcher if isinstance(matcher, tuple) else (matcher,))
)
# The Playwright locator constructors a page object's __init__ may call, and the keywords each one takes.
LOCATOR_CONSTRUCTORS: dict[str, frozenset[str]] = {
    "get_by_role": frozenset({"name", "exact", "include_hidden"}),
    "get_by_label": frozenset({"exact"}),
    "get_by_placeholder": frozenset({"exact"}),
    "get_by_text": frozenset({"exact"}),
    "get_by_test_id": frozenset(),
    "get_by_alt_text": frozenset({"exact"}),
    "get_by_title": frozenset({"exact"}),
    "locator": frozenset(),
}
SPEC_IMPORTED_NAMES = ("expect", "Page")
PAGE_IMPORTED_NAMES = ("Page", "BasePage")

# ------------------------------------------------------------------------------------------ refusals

FORBIDDEN_NAMES = {
    "getattr": "reads attributes by a name built at run time, which hides what the code calls",
    "setattr": "changes attributes by a name built at run time",
    "delattr": "deletes attributes by a name built at run time",
    "vars": "exposes an object's internals",
    "globals": "exposes and can change the module's names",
    "locals": "exposes the function's names",
    "compile": "builds code at run time",
    "exec": "runs code built at run time",
    "eval": "runs code built at run time",
    "open": "reads or writes files on the disk",
    "breakpoint": "stops the run for a debugger",
    "input": "waits for typed input",
}
FORBIDDEN_ATTRIBUTES = {
    "set_input_files": "uploads files from the disk",
    "save_as": "writes a download to the disk",
    "launch": "starts a browser of its own",
    "launch_persistent_context": "starts a browser of its own",
    "connect": "connects to another browser",
    "connect_over_cdp": "connects to another browser",
    "new_context": "opens a browser context outside the one the runner controls",
    "new_page": "opens a page outside the one the runner controls",
    "request": "sends HTTP requests outside the page",
    "goto": "navigates anywhere; a test opens its page with the page object's open()",
    "evaluate": "runs JavaScript in the page",
    "evaluate_handle": "runs JavaScript in the page",
    "eval_on_selector": "runs JavaScript in the page",
    "eval_on_selector_all": "runs JavaScript in the page",
    "add_init_script": "adds JavaScript to the page",
    "add_script_tag": "adds JavaScript to the page",
    "add_style_tag": "changes the page's styles",
    "expose_function": "lets the page call Python code",
    "expose_binding": "lets the page call Python code",
    "route": "changes the page's network traffic",
    "route_from_har": "changes the page's network traffic",
    "unroute": "changes the page's network traffic",
    "unroute_all": "changes the page's network traffic",
    "first": "picks one of several matches instead of using a unique observed locator",
    "last": "picks one of several matches instead of using a unique observed locator",
    "nth": "picks one of several matches instead of using a unique observed locator",
    "filter": "narrows a locator into one the inspector did not observe",
}
SLEEP_NAMES = frozenset({"sleep", "wait_for_timeout"})
SKIP_NAMES = frozenset({"skip", "skipif", "xfail", "importorskip"})
ENVIRONMENT_NAMES = frozenset({"environ", "environb", "getenv", "getenvb", "putenv"})
PATH_KEYWORDS = frozenset({"path", "executable_path"})
# Matcher keywords that loosen or invert what the matcher checks.
WEAKENING_MATCHER_KEYWORDS = frozenset({"ignore_case", "visible", "enabled", "checked", "editable", "hidden",
                                        "attached", "indeterminate"})

GOOGLE_KEY = re.compile(r"AIza[0-9A-Za-z_-]{30,}")
HEX_RUN = re.compile(r"[0-9a-fA-F]{32,}")
# "/" is left out so a long URL path is not one run; base64url keys ("-" and "_") stay in.
BASE64_RUN = re.compile(r"[A-Za-z0-9+_-]{32,}={0,2}")
# The ends of a secret message: a key-like literal or comment can come from a plan value the code repeats, so
# the tester is told which kind of plan entry to edit; an environment read never comes from the plan.
PLAN_ENTRY = "(a step's value or an expected result), edit that entry of the plan."
NOT_FROM_PLAN = "No plan value can cause this; the code has to be generated again."


def secret_kind(text: str) -> Optional[str]:
    """What a key-like run in `text` looks like, or None when it has none."""
    if GOOGLE_KEY.search(text):
        return "a Google API key"
    if HEX_RUN.search(text):
        return "a run of 32 or more hexadecimal digits"
    for match in BASE64_RUN.finditer(text):
        run = match.group()
        if any(c.isdigit() for c in run) and any(c.isupper() for c in run) and any(c.islower() for c in run):
            return "a run of 32 or more base64 characters"
    return None


def shown(text: str) -> str:
    """`text` quoted for a message, unless it looks like a key: a message never repeats a secret."""
    return "a value that looks like a key" if secret_kind(text) else repr(text)


def place(path: str, line: Optional[int] = None) -> str:
    """Where a value is, for a message: the file (unless its name looks like a key) and the line."""
    name = "a file whose name looks like a key" if secret_kind(path) else path
    return name if line is None else f"{name} line {line}"


def is_dunder(name: str) -> bool:
    return len(name) > 4 and name.startswith("__") and name.endswith("__")


def is_super_call(node: ast.AST) -> bool:
    """True for `super()` with no arguments."""
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "super" \
        and not node.args and not node.keywords


def is_expect_call(node: ast.AST) -> bool:
    """True for a call of `expect(...)`."""
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "expect"


def is_matcher_call(node: ast.Call) -> bool:
    """True for `expect(...).<allowed matcher or its not_ form>(...)`."""
    func = node.func
    return isinstance(func, ast.Attribute) and is_expect_call(func.value) \
        and (func.attr in ALLOWED_MATCHERS or func.attr.removeprefix("not_") in ALLOWED_MATCHERS)


def refused_attribute(attr: str) -> bool:
    """True for an attribute that visit_Attribute reports with a rule of its own."""
    return attr.startswith("_") or attr in FORBIDDEN_ATTRIBUTES or attr in SLEEP_NAMES or attr in SKIP_NAMES \
        or attr in ENVIRONMENT_NAMES


def refused_name(name: str) -> bool:
    """True for a name that visit_Name reports with a rule of its own."""
    return name in FORBIDDEN_NAMES or is_dunder(name) or name in SLEEP_NAMES or name in ENVIRONMENT_NAMES


def describe_call(func: ast.expr) -> str:
    """How a message names a call, without repeating any of its arguments."""
    if isinstance(func, ast.Name):
        return f"`{func.id}()`"
    if isinstance(func, ast.Attribute):
        return f"`.{func.attr}()`"
    return "this call"


def assigns_name(statement: ast.stmt, name: str) -> bool:
    """True for `<name> = ...` with one plain target."""
    return isinstance(statement, ast.Assign) and len(statement.targets) == 1 \
        and isinstance(statement.targets[0], ast.Name) and statement.targets[0].id == name


def is_name(node: Optional[ast.AST], name: str) -> bool:
    return isinstance(node, ast.Name) and node.id == name


def returns_none(function: ast.FunctionDef) -> bool:
    """True when a function has no return annotation or `-> None`."""
    returns = function.returns
    return returns is None or (isinstance(returns, ast.Constant) and returns.value is None)


def has_parameters(function: ast.FunctionDef, names: list[str], annotations: dict[str, str]) -> bool:
    """True when the function takes exactly these positional parameters, without defaults, and each one is
    unannotated or annotated with the name in `annotations`."""
    arguments = function.args
    if arguments.posonlyargs or arguments.vararg or arguments.kwonlyargs or arguments.kwarg or arguments.defaults:
        return False
    if [argument.arg for argument in arguments.args] != names:
        return False
    return all(argument.annotation is None or is_name(argument.annotation, annotations.get(argument.arg, ""))
               for argument in arguments.args)


def normalised(node: ast.expr) -> str:
    """The expression's text in one canonical form, so spacing and quotes never matter."""
    return ast.unparse(node)


def is_plain_literal(node: ast.expr) -> bool:
    """True for a string, number or boolean literal (bytes and None are not)."""
    return isinstance(node, ast.Constant) and type(node.value) in (str, int, float, bool)


def is_locator_chain(node: ast.expr) -> bool:
    """True for a chain of LOCATOR_CONSTRUCTORS and `filter` calls rooted at the name `page`, whose arguments
    (keyword arguments included, `*` and `**` refused) are all plain literals. Only such an expression is
    exempt from the allow-list and the secret scan when the inspection observed it: the inspection is data,
    so an observed expression of any other form is checked as ordinary code."""
    if not isinstance(node, ast.Call):
        return False
    while isinstance(node, ast.Call):
        func = node.func
        if not isinstance(func, ast.Attribute) or (func.attr not in LOCATOR_CONSTRUCTORS and func.attr != "filter"):
            return False
        if any(item.arg is None for item in node.keywords) \
                or not all(is_plain_literal(argument) for argument in [*node.args, *(k.value for k in node.keywords)]):
            return False
        node = func.value
    return isinstance(node, ast.Name) and node.id == PAGE_PARAMETER


def observed_expressions(inspection: Inspection) -> dict[str, list[tuple[str, Locator]]]:
    """element_id -> (normalised expression, locator) for every observed locator that parses."""
    found: dict[str, list[tuple[str, Locator]]] = {}
    for element in inspection.elements:
        pairs = found.setdefault(element.element_id, [])
        for locator in element.locators:
            try:
                pairs.append((normalised(ast.parse(locator.expression, mode="eval").body), locator))
            except (SyntaxError, ValueError, RecursionError, MemoryError):
                continue
    return found


# ------------------------------------------------------------------------------------------ the checker


@dataclass
class PageFacts:
    """What the usage checks need from a page module's class."""

    owner: tuple[str, str]
    path: str
    element_lines: dict[str, int] = field(default_factory=dict)
    member_lines: dict[str, int] = field(default_factory=dict)
    member_locators: dict[str, list[Locator]] = field(default_factory=dict)


class Issues:
    """The issues found so far."""

    def __init__(self) -> None:
        self.items: list[CheckIssue] = []

    def add(self, rule: str, path: str, line: int, message: str, severity: str = "error") -> None:
        self.items.append(CheckIssue(rule=rule, severity=severity, path=path, line=line, message=message))  # type: ignore[arg-type]


class CallChecker(ast.NodeVisitor):
    """Walks one file and reports refused names and attributes, calls and keyword arguments the allow-list
    does not name, weakening statements and key-like strings. The structure is checked elsewhere.

    With `check_calls` False (a spec whose page module does not parse), calls are not checked against the
    allow-list, which needs the page classes; every other rule still applies."""

    def __init__(self, issues: Issues, path: str, role: str, *, exempt: set[int], elements: dict[str, str],
                 page_class_names: set[str], action_methods: set[str], check_calls: bool = True) -> None:
        self.issues = issues
        self.path = path
        self.role = role
        self.exempt = exempt
        self.elements = elements
        self.page_class_names = page_class_names
        self.action_methods = action_methods
        self.check_calls = check_calls
        self.context = "module"

    def add(self, rule: str, node: ast.AST, message: str) -> None:
        self.issues.add(rule, self.path, getattr(node, "lineno", 1), message)

    def secret(self, node: ast.AST, message: str) -> None:
        """A `secret` issue whose message starts with the file and line, so the tester can find the value."""
        self.add("secret", node, f"{place(self.path, getattr(node, 'lineno', 1))}: {message}")

    def visit(self, node: ast.AST) -> None:
        if id(node) not in self.exempt:  # an observed locator expression, checked as observed instead
            super().visit(node)

    # ---------------------------------------------------------------- where the code is

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for child in [*node.decorator_list, *node.bases, *node.keywords]:
            self.visit(child)
        saved = self.context
        self.context = "class" if saved == "module" else "other"
        for statement in node.body:
            self.visit(statement)
        self.context = saved

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for child in [*node.decorator_list, node.args, *([node.returns] if node.returns else [])]:
            self.visit(child)
        saved = self.context
        self.context = self.function_context(node.name, saved)
        for statement in node.body:
            self.visit(statement)
        self.context = saved

    visit_AsyncFunctionDef = visit_FunctionDef

    def function_context(self, name: str, outer: str) -> str:
        if self.role == "page_object" and outer == "class":
            if name == "__init__":
                return "init"
            return "action" if split_action_name(name, self.elements) else "other"
        if self.role == "spec" and outer == "module" and name.startswith("test_"):
            return "test"
        return "other"

    # ---------------------------------------------------------------- names, attributes and constants

    def visit_Name(self, node: ast.Name) -> None:
        name = node.id
        if name in FORBIDDEN_NAMES:
            self.add("forbidden_call", node, f"`{name}` is refused: it {FORBIDDEN_NAMES[name]}.")
        elif is_dunder(name):
            self.add("forbidden_call", node, f"`{name}` is refused: names with double underscores reach Python's "
                                             "internals.")
        elif name in SLEEP_NAMES:
            self.add("weakened", node, f"`{name}` waits a fixed time; Playwright's expect already waits for the "
                                       "page, and a fixed wait only hides a slow or failing step.")
        elif name in ENVIRONMENT_NAMES:
            self.secret(node, f"`{name}` reads the environment, where the assistant keeps its keys; generated "
                              f"code never reads it. {NOT_FROM_PLAN}")

    def visit_Attribute(self, node: ast.Attribute) -> None:
        attr = node.attr
        if attr.startswith("_"):
            if not (attr == "__init__" and self.context == "init" and is_super_call(node.value)):
                self.add("forbidden_call", node, f"`.{attr}` is refused: attributes that start with an underscore "
                                                 "reach internals (only super().__init__ in __init__ is allowed).")
        elif attr in FORBIDDEN_ATTRIBUTES:
            self.add("forbidden_call", node, f"`.{attr}` is refused: it {FORBIDDEN_ATTRIBUTES[attr]}.")
        elif attr in SLEEP_NAMES:
            self.add("weakened", node, f"`.{attr}` waits a fixed time; Playwright's expect already waits for the "
                                       "page, and a fixed wait only hides a slow or failing step.")
        elif attr in SKIP_NAMES:
            self.add("weakened", node, f"`.{attr}` skips the test or expects it to fail, so it can never fail.")
        elif attr in ENVIRONMENT_NAMES:
            self.secret(node, f"`.{attr}` reads the environment, where the assistant keeps its keys; generated "
                              f"code never reads it. {NOT_FROM_PLAN}")
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        value = node.value
        if isinstance(value, bytes):
            value = value.decode("latin-1")
        if isinstance(value, str):
            kind = secret_kind(value)
            if kind:
                self.secret(node, f"a literal looks like {kind}; keys never belong in test code. If it is a value "
                                  f"from the plan {PLAN_ENTRY}")

    # ---------------------------------------------------------------- statements that weaken a test

    def visit_Assert(self, node: ast.Assert) -> None:
        self.add("weakened", node, "a bare assert is refused: assertions use expect(...) with a matcher, which "
                                   "checks the page and waits for it.")
        self.generic_visit(node)

    def visit_Try(self, node: ast.Try | ast.TryStar) -> None:
        self.add("weakened", node, "try is refused: it can catch the failure of an action or an assertion and "
                                   "let the test pass.")
        self.generic_visit(node)

    visit_TryStar = visit_Try

    # ---------------------------------------------------------------- calls and keyword arguments

    def visit_Call(self, node: ast.Call) -> None:
        if self.check_calls:
            self.check_call(node)
        self.check_keywords(node)
        self.generic_visit(node)

    def check_call(self, node: ast.Call) -> None:
        func = node.func
        if isinstance(func, ast.Name) and refused_name(func.id):
            return  # visit_Name reports it
        if isinstance(func, ast.Attribute) and refused_attribute(func.attr):
            return  # visit_Attribute reports it (or allows super().__init__ in __init__)
        if self.allowed(node):
            return
        rule, message = self.refusal(node)
        self.add(rule, node, message)

    def allowed(self, node: ast.Call) -> bool:
        func = node.func
        if self.role == "page_object":
            if self.context == "init":
                return is_super_call(node) or (isinstance(func, ast.Attribute) and func.attr in LOCATOR_CONSTRUCTORS)
            return self.context == "action" and isinstance(func, ast.Attribute) and func.attr in ACTION_METHODS \
                and self_member(func.value) is not None
        if self.context != "test":
            return False
        if isinstance(func, ast.Name):
            return func.id in self.page_class_names or func.id == "expect"
        if isinstance(func, ast.Attribute):
            if isinstance(func.value, ast.Name) and func.value.id not in (PAGE_PARAMETER, BASE_URL_PARAMETER, "expect"):
                return func.attr in (OPEN_METHOD, "verify_blocked_submit", *TEXT_ON_PAGE_METHODS) \
                    or func.attr in self.action_methods
            return is_expect_call(func.value) and func.attr in ALLOWED_MATCHERS
        return False

    def refusal(self, node: ast.Call) -> tuple[str, str]:
        func = node.func
        attr = func.attr if isinstance(func, ast.Attribute) else None
        name = describe_call(func)
        if self.role == "spec":
            if attr in LOCATOR_CONSTRUCTORS:
                return "raw_locator_in_spec", (f"{name} builds a locator in the spec; a spec uses the page object's "
                                               "members and text_on_page, whose locators were observed.")
            if attr is not None and is_matcher_call(node):
                return "weakened", (f"{name} inverts the assertion; the plan's expectation is checked with its own "
                                    "matcher (KIND_TO_MATCHER).")
            if attr in ACTION_METHODS:
                return "not_allowed_method", (f"{name} acts on a locator directly; a spec calls the page object's "
                                              "action method instead.")
            where = "in a test function" if self.context == "test" else "outside a test function"
            return "not_allowed_method", (f"{name} is not allowed {where}: a test creates page objects and calls "
                                          "open(), their action methods, text_on_page and expect(...) with the "
                                          "matchers of KIND_TO_MATCHER.")
        if attr in LOCATOR_CONSTRUCTORS:
            return "not_allowed_method", f"{name} builds a locator outside __init__; only __init__ builds locators."
        if attr in ACTION_METHODS:
            return "not_allowed_method", (f"{name} is allowed only in the action method of a member, on "
                                          "self.<member>.")
        return "not_allowed_method", (f"{name} is not allowed in a page module: it calls the locator constructors "
                                      "in __init__, super().__init__ and one action on self.<member> per action "
                                      "method.")

    def check_keywords(self, node: ast.Call) -> None:
        func = node.func
        matcher = is_matcher_call(node)
        constructor = isinstance(func, ast.Attribute) and func.attr in LOCATOR_CONSTRUCTORS
        for item in node.keywords:
            argument = item.arg
            if argument is None:
                self.add("not_allowed_kwarg", item, "`**` arguments are refused: they hide which keywords are passed.")
            elif argument in PATH_KEYWORDS:
                self.add("forbidden_call", item, f"`{argument}=` is refused: it reads or writes a file on the disk.")
            elif argument == "force":
                if isinstance(item.value, ast.Constant) and item.value.value is False:
                    self.add("not_allowed_kwarg", item, "`force=` is not on the allow-list of keyword arguments.")
                else:
                    self.add("weakened", item, "`force=` skips Playwright's checks that the element is visible, "
                                               "stable and enabled before it acts.")
            elif matcher and argument == "timeout":
                self.check_timeout(item)
            elif matcher and argument in WEAKENING_MATCHER_KEYWORDS:
                self.add("weakened", item, f"`{argument}=` loosens or inverts what the matcher checks.")
            elif constructor and argument in LOCATOR_CONSTRUCTORS[func.attr]:  # type: ignore[union-attr]
                continue
            else:
                self.add("not_allowed_kwarg", item, f"`{argument}=` is not on the allow-list of keyword arguments "
                                                    "for this call.")

    def check_timeout(self, item: ast.keyword) -> None:
        value = literal_int(item.value)
        if value is None:
            self.add("weakened", item, "a timeout that is not a whole number of milliseconds cannot be checked.")
        elif value <= 0:
            self.add("weakened", item, "a timeout of 0 or less waits without limit.")
        elif value > MAX_EXPECT_TIMEOUT_MS:
            self.add("weakened", item, f"timeout={value} is above the {MAX_EXPECT_TIMEOUT_MS} ms limit; a longer "
                                       "wait can let a slow failure pass.")


class BundleCheck:
    """One run of the pre-run check over a bundle."""

    def __init__(self, bundle: CodeBundle, inspection: Inspection, plan: CasePlan) -> None:
        self.bundle = bundle
        self.inspection = inspection
        self.plan = plan
        self.issues = Issues()
        self.observed = observed_expressions(inspection)
        self.count_groups = count_bindings(plan, inspection)
        self.classes = page_classes(bundle)
        self.page_modules: dict[str, set[str]] = defaultdict(set)
        for module, name in self.classes:
            self.page_modules[module].add(name)
        # Page modules that do not parse: their syntax issue is reported, and a spec that imports from one
        # is not checked against classes that cannot be read, so it gets no follow-on issues.
        self.unreadable_modules = {module_name(item.path) for item in bundle.files
                                   if item.role == "page_object" and parse_code(item.text)[0] is None}
        self.case_status = {case.case_id: case.status for case in plan.cases}
        self.tested_cases: dict[str, tuple[str, int]] = {}
        self.facts: list[PageFacts] = []

    def add(self, rule: str, path: str, line: int, message: str, severity: str = "error") -> None:
        self.issues.add(rule, path, line, message, severity)

    # ---------------------------------------------------------------- the whole bundle

    def run(self) -> PreRunReport:
        if self.bundle.inspection_id != self.inspection.inspection_id:
            self.add("shape", "", 0, f"the bundle was written for the inspection {shown(self.bundle.inspection_id)}, "
                                     f"but it is checked against {shown(self.inspection.inspection_id)}.")
        if self.bundle.plan_id != self.plan.plan_id:
            self.add("shape", "", 0, f"the bundle was written for the plan {shown(self.bundle.plan_id)}, but it is "
                                     f"checked against {shown(self.plan.plan_id)}.")
        roles = [item.role for item in self.bundle.files]
        if "page_object" not in roles:
            self.add("shape", "", 0, "the bundle has no page module (pages/<name>_page.py).")
        if "spec" not in roles:
            self.add("shape", "", 0, "the bundle has no spec (specs/test_<name>.py).")
        seen_paths: set[str] = set()
        for item in self.bundle.files:
            if item.path in seen_paths:
                self.add("shape", item.path, 0, f"{shown(item.path)} appears twice in the bundle.")
            seen_paths.add(item.path)
            self.check_file(item)
        tests = spec_tests(self.bundle)
        self.check_usage(tests)
        case_members: dict[str, list[str]] = {}
        for test in tests:
            if test.case_id is not None:
                members = case_members.setdefault(test.case_id, [])
                members.extend(member for member in test.members if member not in members)
        issues = tidy(self.issues.items, self.bundle)
        return PreRunReport(
            ok=not any(issue.severity == "error" for issue in issues),
            issues=issues,
            content_hash=content_hash(render_code_text(self.bundle)),
            case_members=case_members,
        )

    def check_file(self, item: CodeFile) -> None:
        self.check_path(item)
        tree, problem = parse_code(item.text)
        if tree is None:
            line, reason = problem  # type: ignore[misc]
            self.add("syntax", item.path, line, f"the file {reason}; nothing else in it was checked.")
            return
        self.check_imports(item, tree)
        exempt: set[int] = set()
        elements: dict[str, str] = {}
        readable = True
        if item.role == "page_object":
            elements, exempt = self.check_page_module(item, tree)
            imported: dict[str, PageClass] = {}
        else:
            imported = imported_page_classes(tree, self.classes)
            readable = not any(isinstance(statement, ast.ImportFrom) and statement.module in self.unreadable_modules
                               for statement in tree.body)
            if readable:
                self.check_spec_module(item, tree, imported)
        checker = CallChecker(
            self.issues, item.path, item.role, exempt=exempt, elements=elements,
            page_class_names=set(imported),
            action_methods={name for page_class in imported.values() for name in page_class.actions},
            check_calls=readable,
        )
        checker.visit(tree)
        self.check_comments(item)

    def check_path(self, item: CodeFile) -> None:
        stem = item.path.rsplit("/", 1)[-1].removesuffix(".py")
        if stem in SPECIAL_FILE_NAMES:
            self.add("shape", item.path, 0, f"a generated file may not be named {stem}.py: "
                                            f"{SPECIAL_FILE_NAMES[stem]}.")
        elif stem in sys.stdlib_module_names or stem in sys.builtin_module_names or stem in INSTALLED_MODULES:
            self.add("shape", item.path, 0, f"a generated file may not be named {stem}.py: it would be imported "
                                            f"in place of the module {stem}.")
        else:
            folder = item.path.split("/", 1)[0]
            pattern, rule = FILE_PATTERNS[item.role]
            if folder in FOLDER_ROLES and FOLDER_ROLES[folder] != item.role:
                self.add("shape", item.path, 0, f"a file in {folder}/ has the role {FOLDER_ROLES[folder]}, "
                                                f"not {item.role}.")
            elif not pattern.fullmatch(item.path):
                self.add("shape", item.path, 0, f"the path of a {item.role} file is {rule}, the name in lower-case "
                                                f"letters, digits and underscores (got {shown(item.path)}).")

    def check_comments(self, item: CodeFile) -> None:
        try:
            for token in tokenize.generate_tokens(io.StringIO(item.text).readline):
                if token.type == tokenize.COMMENT:
                    kind = secret_kind(token.string)
                    if kind:
                        self.add("secret", item.path, token.start[0],
                                 f"{place(item.path, token.start[0])}: a comment holds what looks like {kind}; keys "
                                 f"never belong in test code. If it repeats a value from the plan {PLAN_ENTRY}")
        except (tokenize.TokenError, SyntaxError):
            # The file parsed, so every other rule still runs on it; but a key in a comment the tokenizer could
            # not reach would go unseen, so the file fails closed.
            self.add("secret", item.path, 0,
                     f"the comments of {place(item.path)} could not be read, so they could not be checked for keys; "
                     "the file is refused until they can be.")

    # ---------------------------------------------------------------- imports

    def check_imports(self, item: CodeFile, tree: ast.Module) -> None:
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.add("forbidden_import", item.path, node.lineno,
                             f"`import {alias.name}` is refused: code imports only names from "
                             f"{', '.join(sorted(ALLOWED_IMPORTS))} with `from ... import ...`.")
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    self.add("forbidden_import", item.path, node.lineno, "relative imports are refused.")
                    continue
                for alias in node.names:
                    problem = self.import_problem(item.role, node.module or "", alias)
                    if problem:
                        self.add("forbidden_import", item.path, node.lineno, problem)

    def import_problem(self, role: str, module: str, alias: ast.alias) -> Optional[str]:
        if alias.name == "*":
            return f"`from {module} import *` is refused: each name is imported by name."
        if alias.asname:
            return f"`{alias.name} as {alias.asname}` is refused: imports keep their names."
        allowed = ALLOWED_IMPORTS.get(module)
        if isinstance(allowed, (set, frozenset)):
            if alias.name in allowed:
                return None
            return f"`{alias.name}` is not on the allow-list for {module} ({', '.join(sorted(allowed))})."
        if module.startswith("pages."):
            if role != "spec":
                return "only specs import from pages.*; a page module imports only Page and BasePage."
            if module in self.unreadable_modules:
                return None  # the page module's syntax issue says what is wrong
            if module not in self.page_modules:
                return f"{module} is not a page module of this bundle."
            if alias.name not in self.page_modules[module]:
                return f"{module} has no class {alias.name}."
            return None
        return f"`{module}` is not an allowed import (allowed: {', '.join(sorted(ALLOWED_IMPORTS))})."

    def check_imported_names(self, item: CodeFile, tree: ast.Module, names: tuple[str, ...]) -> None:
        imported = {alias.asname or alias.name for statement in tree.body if isinstance(statement, ast.ImportFrom)
                    for alias in statement.names}
        first_use: dict[str, int] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id in names and node.id not in imported:
                first_use[node.id] = min(first_use.get(node.id, node.lineno), node.lineno)
        for name, line in sorted(first_use.items()):
            self.add("shape", item.path, line, f"`{name}` is used without being imported.")

    # ---------------------------------------------------------------- page modules

    def check_page_module(self, item: CodeFile, tree: ast.Module) -> tuple[dict[str, str], set[int]]:
        """Check a page module's layout and locators; return its ELEMENTS and the observed locator
        expressions the call check skips."""
        self.check_imported_names(item, tree, PAGE_IMPORTED_NAMES)
        classes = [statement for statement in tree.body if isinstance(statement, ast.ClassDef)]
        for statement in without_docstring(tree.body):
            if isinstance(statement, (ast.Import, ast.ImportFrom)) or (classes and statement is classes[0]):
                continue
            self.add("shape", item.path, statement.lineno, "a page module holds only its imports and one "
                                                           "page-object class.")
        if not classes:
            self.add("shape", item.path, 1, "the page module has no page-object class.")
            return {}, set()
        return self.check_page_class(item, classes[0])

    def check_page_class(self, item: CodeFile, node: ast.ClassDef) -> tuple[dict[str, str], set[int]]:
        path = item.path
        if not CLASS_NAME.fullmatch(node.name):
            self.add("shape", path, node.lineno, f"the class name {node.name} is not CamelCase.")
        if len(node.bases) != 1 or not is_name(node.bases[0], "BasePage") or node.keywords:
            self.add("shape", path, node.lineno, f"{node.name} inherits only from BasePage.")
        for decorator in node.decorator_list:
            self.add("shape", path, decorator.lineno, "a page-object class has no decorators.")
        elements = elements_of(node)
        facts = PageFacts(owner=(module_name(path), node.name), path=path)
        seen: dict[str, int] = {}
        methods: dict[str, ast.FunctionDef] = {}
        for statement in without_docstring(node.body):
            if assigns_name(statement, "path") or assigns_name(statement, "ELEMENTS"):
                target = statement.targets[0].id  # type: ignore[attr-defined]
                if target in seen:
                    self.add("shape", path, statement.lineno, f"{node.name} sets {target} twice.")
                seen[target] = statement.lineno
                if target == "path":
                    self.check_site_path(path, statement)  # type: ignore[arg-type]
                else:
                    self.check_elements(path, statement, facts)  # type: ignore[arg-type]
            elif isinstance(statement, ast.FunctionDef):
                if statement.name in methods:
                    self.add("shape", path, statement.lineno, f"{node.name} defines {statement.name} twice.")
                methods[statement.name] = statement
            else:
                self.add("shape", path, statement.lineno, f"{node.name} holds only path, ELEMENTS, __init__ and "
                                                          "one action method per action.")
        for name in ("path", "ELEMENTS"):
            if name not in seen:
                self.add("shape", path, node.lineno, f"{node.name} has no {name}.")
        exempt: set[int] = set()
        if "__init__" not in methods:
            self.add("shape", path, node.lineno, f"{node.name} has no __init__.")
        for name, method in methods.items():
            if name == "__init__":
                exempt = self.check_init(path, method, elements, facts)
            else:
                self.check_action_method(path, method, elements)
        self.facts.append(facts)
        return elements, exempt

    def check_site_path(self, path: str, statement: ast.Assign) -> None:
        value = literal_str(statement.value)
        if value is None or not SITE_PATH.fullmatch(value):
            self.add("shape", path, statement.lineno, "path is a string literal site path that starts with one "
                                                      "\"/\", such as \"/login.html\".")

    def check_elements(self, path: str, statement: ast.Assign, facts: PageFacts) -> None:
        if not isinstance(statement.value, ast.Dict):
            self.add("shape", path, statement.lineno, "ELEMENTS is a literal dict of member name to element id.")
            return
        lines: dict[str, int] = {}
        for key, value in zip(statement.value.keys, statement.value.values):
            line = (key or value).lineno
            member, element_id = literal_str(key), literal_str(value)
            if key is None:
                self.add("shape", path, line, "ELEMENTS may not unpack another dict with **.")
            elif member is None or element_id is None:
                self.add("shape", path, line, "each ELEMENTS entry is a string member name and a string element id.")
            elif member in lines:
                self.add("shape", path, line, f"ELEMENTS names {shown(member)} twice.")
            else:
                lines[member] = line
                problem = member_name_problem(member)
                if problem:
                    self.add("shape", path, line, f"the member name {shown(member)} {problem}.")
        for member, line in lines.items():
            for action in STEP_ACTIONS:
                other = member.removeprefix(action + "_")
                if other != member and other in lines:
                    self.add("shape", path, line, f"the member name {member} is the {action} method name of the "
                                                  f"member {other}, so the member would hide that method.")
        facts.element_lines = lines

    def check_init(self, path: str, method: ast.FunctionDef, elements: dict[str, str], facts: PageFacts) -> set[int]:
        """Check __init__ and each member's locator; return the observed expressions."""
        if not has_parameters(method, ["self", "page"], {"page": "Page"}) or not returns_none(method):
            self.add("shape", path, method.lineno, "__init__ takes (self, page: Page) and returns None.")
        for decorator in method.decorator_list:
            self.add("shape", path, decorator.lineno, "__init__ has no decorators.")
        body = without_docstring(method.body)
        if not body or not is_super_init(body[0]):
            line = body[0].lineno if body else method.lineno
            self.add("shape", path, line, "__init__ starts with super().__init__(page).")
        exempt: set[int] = set()
        for statement in body[1:] if body and is_super_init(body[0]) else body:
            member = self_member(statement.targets[0]) if isinstance(statement, ast.Assign) \
                and len(statement.targets) == 1 else None
            if member is None:  # a second super().__init__(page) included
                self.add("shape", path, statement.lineno, "after super().__init__(page), __init__ only assigns "
                                                          "self.<member> = <observed locator> for each member in "
                                                          "ELEMENTS.")
                continue
            if member not in elements:
                self.add("shape", path, statement.lineno, f"__init__ assigns self.{member}, which is not in ELEMENTS.")
            elif member in facts.member_lines:
                self.add("shape", path, statement.lineno, f"__init__ assigns self.{member} twice.")
            else:
                facts.member_lines[member] = statement.lineno
                if self.check_locator(path, statement, member, elements[member], facts):
                    exempt.add(id(statement.value))  # type: ignore[union-attr]
        for member, line in facts.element_lines.items():
            if member not in facts.member_lines:
                self.add("shape", path, line, f"__init__ never assigns the member {member}.")
        return exempt

    def check_locator(self, path: str, statement: ast.Assign, member: str, element_id: str, facts: PageFacts) -> bool:
        """True when the member's expression is one the inspector observed for its element."""
        text = normalised(statement.value)
        if element_id not in self.observed:
            self.add("unobserved_locator", path, statement.lineno,
                     f"the member {member} names the element {shown(element_id)}, which inspection "
                     f"{self.inspection.inspection_id} does not have.")
            return False
        matches = [locator for expression, locator in self.observed[element_id] if expression == text]
        if matches and not is_locator_chain(statement.value):
            self.add("shape", path, statement.lineno,
                     f"the locator of the member {member} is one the inspection lists for {element_id}, but it is not "
                     "a chain of locator constructors and filter calls on page with only string, number or boolean "
                     "arguments, so it is not trusted as observed and is checked as ordinary code.")
            return False
        if matches:
            group = self.count_groups.get(element_id)
            if group and not any(loc.expression == group.expression for loc in matches):
                self.add("unobserved_locator", path, statement.lineno,
                         f"The count member {member} must use the reviewed group of {group.initial} matches.")
            facts.member_locators[member] = matches
            return True
        options = "; ".join(shown(locator.expression) for _, locator in self.observed[element_id]) or "none"
        message = (f"the locator of the member {member} is not one the inspector observed for {element_id} "
                   f"(observed: {options}).")
        others = sorted(other for other, pairs in self.observed.items()
                        if other != element_id and any(expression == text for expression, _ in pairs))
        if others:
            message += f" It is the observed locator of {', '.join(others)}, not of {element_id}."
        self.add("unobserved_locator", path, statement.lineno, message)
        return False

    def check_action_method(self, path: str, method: ast.FunctionDef, elements: dict[str, str]) -> None:
        split = split_action_name(method.name, elements)
        if split is None:
            self.add("shape", path, method.lineno, f"{method.name} is not __init__ or an action method named "
                                                   "<action>_<member> for a member in ELEMENTS.")
            return
        action, member = split
        takes_value = action in VALUE_ACTIONS
        names = ["self", "value"] if takes_value else ["self"]
        if not has_parameters(method, names, {"value": "str"}) or not returns_none(method):
            signature = "(self, value: str)" if takes_value else "(self) with no value"
            self.add("shape", path, method.lineno, f"{method.name} takes {signature} and returns None.")
        for decorator in method.decorator_list:
            self.add("shape", path, decorator.lineno, f"{method.name} has no decorators.")
        body = without_docstring(method.body)
        expected = f"self.{member}.{ACTION_TO_METHOD[action]}({'value' if takes_value else ''})"
        if len(body) != 1 or not is_action_body(body[0], member, ACTION_TO_METHOD[action], takes_value):
            line = body[0].lineno if body else method.lineno
            self.add("shape", path, line, f"the body of {method.name} is the one line {expected}.")

    # ---------------------------------------------------------------- specs

    def check_spec_module(self, item: CodeFile, tree: ast.Module, imported: dict[str, PageClass]) -> None:
        self.check_imported_names(item, tree, SPEC_IMPORTED_NAMES)
        names: set[str] = set()
        for statement in without_docstring(tree.body):
            if isinstance(statement, (ast.Import, ast.ImportFrom)):
                continue
            if isinstance(statement, ast.FunctionDef):
                if statement.name in names:
                    self.add("shape", item.path, statement.lineno, f"the spec defines {statement.name} twice.")
                names.add(statement.name)
                if statement.name.startswith("test_"):
                    self.check_test(item.path, statement, imported)
                else:
                    self.add("shape", item.path, statement.lineno, f"{statement.name} is not a test: a spec holds "
                                                                   "only its imports and functions named "
                                                                   "test_<case_id>_<slug>.")
            elif isinstance(statement, ast.AsyncFunctionDef):
                self.add("shape", item.path, statement.lineno, "tests are plain functions, not async ones.")
            else:
                self.add("shape", item.path, statement.lineno, "a spec holds only its imports and test functions.")

    def check_test(self, path: str, function: ast.FunctionDef, imported: dict[str, PageClass]) -> None:
        matched = SPEC_TEST_NAME.fullmatch(function.name)
        if matched is None:
            self.add("shape", path, function.lineno, f"{function.name} is not named test_<case_id>_<slug>, with "
                                                     "the slug in lower-case letters, digits and underscores.")
        else:
            case_id = matched.group(1)
            status = self.case_status.get(case_id)
            if status is None:
                self.add("shape", path, function.lineno, f"{case_id} is not a case of plan {self.plan.plan_id}.")
            elif status != "active":
                self.add("shape", path, function.lineno, f"{case_id} was struck from the plan, so it has no test.")
            elif case_id in self.tested_cases:
                first_path, first_line = self.tested_cases[case_id]
                self.add("shape", path, function.lineno, f"{case_id} already has a test ({first_path} line "
                                                         f"{first_line}); each case has one.")
            else:
                self.tested_cases[case_id] = (path, function.lineno)
        for decorator in function.decorator_list:
            self.add("shape", path, decorator.lineno, "a test has no decorators.")
        if not has_parameters(function, [PAGE_PARAMETER, BASE_URL_PARAMETER], {PAGE_PARAMETER: "Page",
                                                                              BASE_URL_PARAMETER: "str"}) \
                or not returns_none(function):
            self.add("shape", path, function.lineno, "a test takes (page: Page, base_url: str) and returns None.")
        self.check_test_body(path, function, imported)

    def check_test_body(self, path: str, function: ast.FunctionDef, imported: dict[str, PageClass]) -> None:
        objects: dict[str, PageClass] = {}
        for statement in without_docstring(function.body):
            created = page_object_assignment(statement, imported)
            if created is not None:
                variable, page_class = created
                if variable in (PAGE_PARAMETER, BASE_URL_PARAMETER, "expect") or variable in imported:
                    self.add("shape", path, statement.lineno, f"the page object may not be named {variable}.")
                else:
                    objects[variable] = page_class
                continue
            if isinstance(statement, ast.Return):
                self.add("weakened", path, statement.lineno, "return can end a test before its assertions run.")
                continue
            if isinstance(statement, ast.Expr) and self.check_expression(path, statement.value, objects):
                continue
            self.add("shape", path, statement.lineno, "a test holds only page-object creation, open(), action-method "
                                                      "calls and expect(...) assertions.")

    def check_expression(self, path: str, value: ast.expr, objects: dict[str, PageClass]) -> bool:
        """Check a step or assertion statement; False when it is neither."""
        if isinstance(value, ast.Attribute) and is_expect_call(value.value):
            self.add("weakened", path, value.lineno, f"expect(...).{value.attr} is not called, so it checks "
                                                     "nothing.")
            return True
        if not isinstance(value, ast.Call):
            return False
        if self.check_step(path, value, objects) or self.check_assertion(path, value, objects):
            return True
        if is_expect_call(value):
            self.add("weakened", path, value.lineno, "expect(...) without a matcher checks nothing.")
            return True
        return False

    def check_step(self, path: str, call: ast.Call, objects: dict[str, PageClass]) -> bool:
        func = call.func
        if not (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id in objects):
            return False
        page_class = objects[func.value.id]
        if func.attr == "verify_blocked_submit":
            if rejection_members(call, page_class) is None:
                self.add("shape", path, call.lineno, "Use this page object's button and field and the exact sample.")
            return True
        if func.attr == OPEN_METHOD:
            if call.args:
                self.add("shape", path, call.lineno, "open() takes no arguments.")
            return True
        if func.attr not in page_class.actions:
            return False
        action, _ = page_class.actions[func.attr]
        if action in VALUE_ACTIONS:
            if len(call.args) != 1 or literal_str(call.args[0]) is None:
                self.add("shape", path, call.lineno, f"{func.attr}() takes one string literal.")
        elif call.args:
            self.add("shape", path, call.lineno, f"{func.attr}() takes no value: a {action} step has none.")
        return True

    def check_assertion(self, path: str, call: ast.Call, objects: dict[str, PageClass]) -> bool:
        record = read_assertion(call, objects, None, path, 0)
        if record is None:
            return False
        line = call.lineno
        matcher = record.matcher
        target, name, page_class = expect_target(call.func.value, objects)  # type: ignore[attr-defined]
        if target == "other":
            self.add("shape", path, line, "expect(...) checks one page-object member, the page or "
                                          "text_on_page(\"<text>\").")
            return True
        if matcher not in ALLOWED_MATCHERS:
            return True  # an inverted or unknown matcher: the call check reports it
        if record.kind is None:
            if target == "page":
                self.add("shape", path, line, "expect(page) requires to_have_url or to_have_title.")
            elif target in {"text", "exact_text"}:
                self.add("shape", path, line, "text_on_page(...) is used only with to_be_visible.")
            else:
                self.add("shape", path, line, f"{matcher} is used only with expect(page).")
            return True
        if target == "member" and name not in page_class.elements:  # type: ignore[union-attr]
            self.add("shape", path, line, f"{name} is not a member in the ELEMENTS of "
                                          f"{page_class.name}.")  # type: ignore[union-attr]
        if target in {"text", "exact_text"} and name is None:
            self.add("shape", path, line, "text_on_page takes one string literal.")
        self.check_matcher_arguments(path, call, record.kind, matcher)
        return True

    def check_matcher_arguments(self, path: str, call: ast.Call, kind: str, matcher: str) -> None:
        args = call.args
        line = call.lineno
        if kind == "url":
            target = url_path(args[0]) if len(args) == 1 else None
            if target is None or not SITE_PATH.fullmatch(target):
                self.add("shape", path, line, "to_have_url takes base_url + a string literal that starts with one "
                                              "\"/\".")
        elif kind == "field_validity":
            if [literal_str(arg) for arg in args] != ["validationMessage", ""]:
                self.add("shape", path, line, f'{matcher} requires exactly "validationMessage", "".')
        elif kind in TEXT_KINDS or kind == "title":
            if len(args) != 1 or literal_str(args[0]) is None:
                self.add("shape", path, line, f"{matcher} takes one string literal.")
        elif kind == "count":
            count = literal_int(args[0]) if len(args) == 1 else None
            if count is None or count < 0:
                self.add("shape", path, line, "to_have_count takes one whole number literal of 0 or more.")
        elif args:
            self.add("shape", path, line, f"{matcher} takes no positional argument.")

    # ---------------------------------------------------------------- how the specs use the members

    def check_usage(self, tests: list) -> None:
        active = {case_id for case_id, status in self.case_status.items() if status == "active"}
        used_by_active: set[tuple[tuple[str, str], str]] = set()
        needs_unique: dict[tuple[tuple[str, str], str], str] = {}
        for test in tests:
            uses = [(record.owner, record.step.member, f"the {record.step.action} step at line {record.step.line}")
                    for record in test.steps]
            uses += [(record.owner, record.member, f"the {record.matcher} assertion at line {record.line}")
                     for record in test.assertions if record.kind != "count"]
            uses_any = [(record.owner, record.member) for record in test.assertions]
            for owner, member, use in uses:
                if owner is not None and member is not None:
                    needs_unique.setdefault(((owner.module, owner.name), member), f"{use} of {test.path}")
            if test.case_id in active:
                for owner, member, _ in uses:
                    if owner is not None and member is not None:
                        used_by_active.add(((owner.module, owner.name), member))
                for owner, member in uses_any:
                    if owner is not None and member is not None:
                        used_by_active.add(((owner.module, owner.name), member))
        for facts in self.facts:
            for member, locators in facts.member_locators.items():
                use = needs_unique.get((facts.owner, member))
                if use is not None and not any(locator.unique for locator in locators):
                    count = max(locator.match_count for locator in locators)
                    self.add("not_unique", facts.path, facts.member_lines[member],
                             f"the member {member} is used by {use}, but its locator matched {count} elements "
                             "when the page was inspected; an action or assertion needs a unique locator.")
            for member, line in facts.element_lines.items():
                if (facts.owner, member) not in used_by_active:
                    self.add("unused_member", facts.path, line, f"no test of an active case uses the member {member}.",
                             severity="warning")


def member_name_problem(member: str) -> Optional[str]:
    """Why `member` cannot name a page-object member, or None."""
    if member.startswith("_"):
        return "starts with an underscore"
    if not MEMBER_NAME.fullmatch(member) or keyword.iskeyword(member):
        return "is not a lower-case Python name"
    if member in BASE_PAGE_NAMES:
        return "is a name BasePage or the page object already uses"
    return None


def is_super_init(statement: ast.stmt) -> bool:
    """True for the statement `super().__init__(page)`."""
    if not (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call)):
        return False
    call = statement.value
    return isinstance(call.func, ast.Attribute) and call.func.attr == "__init__" and is_super_call(call.func.value) \
        and len(call.args) == 1 and is_name(call.args[0], PAGE_PARAMETER) and not call.keywords


def is_action_body(statement: ast.stmt, member: str, method: str, takes_value: bool) -> bool:
    """True for `self.<member>.<method>(value)` (or `()` when the action takes no value)."""
    if not (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call)):
        return False
    call = statement.value
    if not (isinstance(call.func, ast.Attribute) and call.func.attr == method and self_member(call.func.value) == member):
        return False
    if call.keywords:
        return False
    if takes_value:
        return len(call.args) == 1 and is_name(call.args[0], "value")
    return not call.args


# Rules that say more than `shape` or `not_allowed_method` about the same line.
GENERAL_RULES = frozenset({"shape", "not_allowed_method"})


def tidy(issues: list[CheckIssue], bundle: CodeBundle) -> list[CheckIssue]:
    """The issues without repeats, in file and line order. Where a line has a more specific error, the general
    `shape` and `not_allowed_method` issues of that line are left out: the specific one says what to fix.
    A line with only the two general rules keeps both: one says where the statement may not be, the other
    which call is not allowed."""
    errors_on_line: dict[tuple[str, int], set[str]] = defaultdict(set)
    for issue in issues:
        if issue.severity == "error":
            errors_on_line[(issue.path, issue.line)].add(issue.rule)
    kept: list[CheckIssue] = []
    seen: set[tuple[str, str, str, int, str]] = set()
    for issue in issues:
        key = (issue.rule, issue.severity, issue.path, issue.line, issue.message)
        if key in seen:
            continue
        seen.add(key)
        if issue.rule in GENERAL_RULES and errors_on_line[(issue.path, issue.line)] - GENERAL_RULES:
            continue
        kept.append(issue)
    order = {"": -1}
    for index, item in enumerate(bundle.files):
        order.setdefault(item.path, index)
    kept.sort(key=lambda issue: (order.get(issue.path, len(order)), issue.line))
    return kept


def check_bundle(bundle: CodeBundle, inspection: Inspection, plan: CasePlan) -> PreRunReport:
    """Check generated code before it may run, by reading it with `ast` only (it is never imported, compiled
    or run). `ok` is True only when no issue is an error; `content_hash` identifies the exact code checked;
    `case_members` maps each case_id a spec tests to the page-object members its test uses."""
    return BundleCheck(bundle, inspection, plan).run()
