"""Package a reviewed run for pytest. The export never starts a browser or includes raw run artifacts."""
from __future__ import annotations

import ast
import hashlib
import io
import json
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from wta import services
from wta.checks.extract import elements_of, self_member, spec_tests
from wta.codeshape import BASE_PAGE_SOURCE
from wta.llm.privacy import holds_typed_value, is_password_field, is_sensitive_name, page_origin, safe_locators
from wta.llm.withholding import Withholder, normalise
from wta.models import CasePlan, CodeBundle, Inspection, RunApproval
from wta.protocols import InvalidInput

_ASSETS = Path(__file__).with_name("portable_assets")
_PRIVATE = (
    "This selection contains private or quarantined material. The export was not created. "
    "Return to the run, open its code review, and use neutral test names without typed sample values. "
    "Remove any embedded private data or use a separate synthetic-data plan; review and rerun before exporting. "
    "Tests using password controls must stay in the local workspace."
)
_PINNED = "playwright==1.65.0\npytest==9.2.0\npytest-playwright==0.10.0\n"


@dataclass
class PortableSuite:
    sources: dict[str, str]
    manifest: dict
    origin: str

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.archive()).hexdigest()

    def archive(self) -> bytes:
        ci_inputs = "".join("          " + name + ": ${{ secrets." + name + " }}\n" for name in self.manifest["data_slots"])
        step_env = "        env:\n" + ci_inputs if ci_inputs else ""
        workflow = _asset("approved-suite.yml").replace("        # SYNTHETIC_INPUTS\n", step_env)
        files = {
            "README.md": _asset("README.md"), "requirements.txt": _PINNED,
            "conftest.py": _asset("conftest.py"), "wta_base.py": BASE_PAGE_SOURCE,
            ".github/workflows/approved-suite.yml": workflow,
            "suite.json": json.dumps(self.manifest, indent=2) + "\n",
            "pytest.ini": "[pytest]\ntestpaths = specs\npythonpath = .\n",
            "pages/__init__.py": "", **self.sources,
        }
        if self.manifest["data_slots"]:
            files["suite_data.py"] = _asset("suite_data.py")
        stream = io.BytesIO()
        with ZipFile(stream, "w") as archive:
            for path, content in sorted(files.items()):
                archive.writestr(ZipInfo(path), content.encode(), compress_type=ZIP_DEFLATED)
        return stream.getvalue()


def _asset(name: str) -> str:
    return (_ASSETS / (name + ".txt")).read_text(encoding="utf-8")


def _clean_module(tree: ast.Module) -> None:
    """Omit comments and docstrings from generated files before sharing."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.ClassDef)) and ast.get_docstring(node) is not None:
            node.body.pop(0)


def _selected_page(text: str, classes: set[str], members: dict, actions: dict, path: str) -> str:
    """Keep only page classes, locators and actions used by selected test cases."""
    tree = ast.parse(text)
    _clean_module(tree)
    tree.body = [node for node in tree.body if not isinstance(node, ast.ClassDef) or node.name in classes]
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        key = (path, node.name)
        for item in list(node.body):
            if isinstance(item, ast.Assign) and isinstance(item.targets[0], ast.Name) and item.targets[0].id == "ELEMENTS":
                selected = [(name, element) for name, element in elements_of(node).items() if name in members[key]]
                item.value = ast.Dict(keys=[ast.Constant(name) for name, _ in selected],
                                      values=[ast.Constant(element) for _, element in selected])
            if isinstance(item, ast.FunctionDef):
                if item.name == "__init__":
                    item.body = [op for op in item.body if not isinstance(op, ast.Assign)
                                 or self_member(op.targets[0]) in members[key]]
                elif item.name not in actions[key]:
                    node.body.remove(item)
    return ast.unparse(tree) + "\n"


def _selected_sources(bundle: CodeBundle, approval: RunApproval, slots: dict[str, str]) -> tuple[dict, list]:
    tests = [test for test in spec_tests(bundle)
             if test.path in approval.spec_paths and test.case_id in approval.case_ids]
    if not tests or {test.case_id for test in tests} != set(approval.case_ids):
        raise InvalidInput("Every approved case must have a selected spec.")
    selected = {}
    for test in tests:
        selected.setdefault(test.path, set()).add(test.name)
    members = defaultdict(set)
    actions = defaultdict(set)
    for test in tests:
        for step in test.steps:
            if step.step.member:
                key = (step.owner.path, step.owner.name)
                members[key].add(step.step.member)
                actions[key].add(f"{step.step.action}_{step.step.member}")
        for assertion in test.assertions:
            if assertion.owner and assertion.member:
                members[assertion.owner.path, assertion.owner.name].add(assertion.member)
    modules = defaultdict(set)
    sources = {}
    for file in bundle.files:
        if file.path not in selected:
            continue
        tree = ast.parse(file.text)
        tree.body = [node for node in tree.body
                     if not isinstance(node, ast.FunctionDef) or node.name in selected[file.path]]
        _clean_module(tree)
        # Remove page imports that were only used by tests outside the selection.
        used = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
        for node in list(tree.body):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("pages."):
                node.names = [item for item in node.names if (item.asname or item.name) in used]
                if node.names:
                    modules[node.module.replace(".", "/") + ".py"].update(item.name for item in node.names)
                else:
                    tree.body.remove(node)
        # Input data is supplied locally. Replace identical literals in assertions as well.
        needed = False
        for node in list(ast.walk(tree)):
            if isinstance(node, ast.Call):
                for i, arg in enumerate(node.args):
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value in slots:
                        method = node.func.attr if isinstance(node.func, ast.Attribute) else ""
                        rejection_sample = method == "verify_blocked_submit" and i == 2 and len(node.args) == 3
                        input_value = i == 0 and (method.startswith("fill_") or method in {
                            "fill", "text_on_page", "exact_text_on_page", "to_have_text", "to_contain_text", "to_have_value",
                        })
                        if not (input_value or rejection_sample):
                            raise InvalidInput("A typed sample also appears as a fixed action or assertion argument. "
                                               "Use a distinct synthetic input and approve its run before exporting.")
                        node.args[i] = ast.Call(func=ast.Name(id="suite_value", ctx=ast.Load()),
                                                args=[ast.Constant(value=slots[arg.value])], keywords=[])
                        needed = True
        text = ast.unparse(tree) + "\n"
        sources[file.path] = ("from suite_data import suite_value\n" if needed else "") + text
    for file in bundle.files:
        if file.path in modules:
            sources[file.path] = _selected_page(file.text, modules[file.path], members, actions, file.path)
    return sources, [f"{test.path}::{test.name}" for test in tests]


def _private_url(value: str) -> bool:
    """Check a generated URL assertion or page path even if it differs from the inspected URL."""
    if not value.startswith(("/", "https://", "http://")):
        return False
    try:
        address = urlsplit(value)
    except ValueError:
        return True
    fragment = address.fragment.split("?", 1)[-1]
    fields = parse_qsl(address.query, keep_blank_values=True) + parse_qsl(fragment, keep_blank_values=True)
    return (address.username is not None or any(
        is_sensitive_name(key) or key.casefold() in {"code", "signature", "auth", "password", "secret"}
        for key, _ in fields))


def _ensure_shareable(sources: dict[str, str], inspection: Inspection, plan: CasePlan, origin: str) -> None:
    """Block known private observations, password locators, typed data and quarantined text."""
    private = {origin}
    for value in (inspection.url, inspection.final_url):
        parts = urlsplit(value or "")
        private.update([parts.username, parts.password])
        private.update(v for k, v in parse_qsl(parts.query) if is_sensitive_name(k))
    passwords = {e.element_id for e in inspection.elements if is_password_field(e)}
    withheld_elements = passwords | {entry.element_id for entry in inspection.quarantined if entry.element_id}
    for element in inspection.elements:
        if holds_typed_value(element):
            private.update([element.attributes.get("value"), element.text])
            if element.name_source == "value":
                private.add(element.accessible_name)
        private.update(v for k, v in element.attributes.items() if is_sensitive_name(k))
        available = safe_locators(element)
        for loc in element.locators:
            if loc not in available:
                try:
                    private.add(ast.unparse(ast.parse(loc.expression, mode="eval")))
                except SyntaxError:
                    private.add(loc.expression)
    inputs = {normalise(step.value) for case in plan.cases for step in case.steps if step.action == "fill" and step.value}
    for case in plan.cases:
        private.update(result.expected for result in case.expected_results if result.element_id in passwords)
    private = {normalise(item) for item in private if item and item.strip()}
    # Generated identifiers can turn "Sample Person" into sample_person or SamplePerson.
    for value in private.copy() | inputs:
        ascii_value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
        slug = re.sub(r"[^a-z0-9]+", "_", ascii_value).strip("_")
        private.update(form for form in (slug, slug.replace("_", "")) if form != value and len(form) >= 4)
    guard = Withholder(inspection.quarantined)
    for path, text in sources.items():
        tree = ast.parse(text)
        if any(withheld_elements.intersection(elements_of(node).values()) for node in ast.walk(tree)
               if isinstance(node, ast.ClassDef)):
            raise InvalidInput(_PRIVATE)
        literals = [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)]
        if any(_private_url(value) for value in literals):
            raise InvalidInput(_PRIVATE)
        named = [Path(path).stem.removeprefix("test_")]
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                named.append(re.sub(r"^test_c\d+_", "", node.name))
            elif isinstance(node, ast.Attribute):
                named.append(node.attr)
            elif isinstance(node, ast.Name):
                named.append(node.id)
        if any(fixture == normalise(value) or (len(fixture) >= 4 and fixture in normalise(value))
               for fixture in inputs for value in literals + named):
            raise InvalidInput(_PRIVATE)
        for value in [path, text, *literals]:
            folded = normalise(value)
            if (guard.check(value) != value or any(secret == folded or (len(secret) >= 4 and secret in folded)
                                                   for secret in private)):
                raise InvalidInput(_PRIVATE)


def prepare_suite(run_id: str) -> PortableSuite:
    """Recheck the approved version and return only the runnable files the user is reviewing."""
    run = services.get_run(run_id)
    approval = services.get_run_approval(run.approval_id)
    if run.status != "done" or approval.decision != "approved":
        raise InvalidInput("Complete an approved run before exporting it.")
    if approval.feedback_case_ids:
        raise InvalidInput("Portable suites cannot include the approved form feedback check. Run it in this app.")
    if (approval.code_id, approval.code_version, approval.target_origin, approval.case_ids) != (
            run.code_id, run.code_version, run.target_origin, run.case_ids):
        raise InvalidInput("The run no longer matches its approval.")
    if services.get_version(run.code_id).version != run.code_version:
        raise InvalidInput("Run the latest reviewed code before exporting its tests.")
    bundle = services.get_code(run.code_id, run.code_version)
    plan_approval = services.plan_approval(run.plan_id)
    if (not plan_approval or plan_approval.version != run.plan_version
            or (bundle.plan_id, bundle.plan_version, bundle.inspection_id) !=
            (run.plan_id, run.plan_version, run.inspection_id)):
        raise InvalidInput("Review and run the current approved plan before exporting.")
    inspection = services.get_inspection(run.inspection_id)
    check = services.check_code(run.code_id, run.code_version)
    if not check.ok or check.content_hash != approval.content_hash or page_origin(inspection.url) != run.target_origin:
        raise InvalidInput("The code, checks or target no longer match this approval.")
    plan = services.get_plan(run.plan_id, run.plan_version)
    slots = {}
    for case in plan.cases:
        if case.case_id in approval.case_ids:
            for step in case.steps:
                if step.action == "fill" and step.value and step.value not in slots:
                    slots[step.value] = f"WTA_INPUT_{len(slots) + 1}"
    sources, tests = _selected_sources(bundle, approval, slots)
    _ensure_shareable(sources, inspection, plan, run.target_origin)
    manifest = {"schema_version": 1, "plan_version": run.plan_version, "code_version": run.code_version,
                "approved_code_sha256": approval.content_hash, "tests": tests, "data_slots": list(slots.values()),
                "origin_sha256": hashlib.sha256(run.target_origin.encode()).hexdigest()}
    return PortableSuite(sources, manifest, run.target_origin)
