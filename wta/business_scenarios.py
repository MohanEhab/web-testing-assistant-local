"""Resolve the supported English feature steps into the same plan reviewed by the tester."""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from urllib.parse import urlsplit

from wta.llm.privacy import captured_private_values, private_text_key, safe_accessible_name, safe_locators, safe_text
from wta.llm.withholding import Withholder
from wta.models import CasePlan, CaseStep, ElementFinding, ExpectedResult, Inspection, TestCase
from wta.plan_grounding import approval_blockers
from wta.protocols import InvalidInput

_QUOTED = r'("(?:[^"\\]|\\.)*")'
_ACTION = re.compile(rf'I (click|check|uncheck) {_QUOTED}')
_FILL = re.compile(rf'I enter {_QUOTED} in {_QUOTED}')
_MESSAGE = re.compile(rf'I see {_QUOTED}')
_STATE = re.compile(rf'{_QUOTED} is (visible|hidden|enabled|disabled)')
_GIVEN = "I am on the inspected page"
_OPPOSITE = {"visible": "hidden", "hidden": "visible", "enabled": "disabled", "disabled": "enabled"}


@dataclass(frozen=True)
class Control:
    label: str
    element_id: str
    actions: tuple[str, ...]


@dataclass(frozen=True)
class FeatureDraft:
    title: str
    plan: CasePlan


def _actions(e: ElementFinding) -> tuple[str, ...]:
    if not e.visible or not e.enabled:
        return ()
    field_type = e.attributes.get("type", "text").lower()
    if e.tag == "input" and field_type == "checkbox":
        return ("check", "uncheck")
    if e.tag in {"a", "button"} or e.role in {"button", "link"}:
        return ("click",)
    if e.editable and (e.tag == "textarea" or e.tag == "input" and field_type in {
        "text", "email", "password", "search", "tel", "url", "number",
    }):
        return ("fill",)
    return ()


class FeaturePrivacy:
    """Compare an authored or observed string with private values anywhere in the original inspection."""

    def __init__(self, inspection: Inspection):
        self.values = captured_private_values(inspection)
        self.guard = Withholder([entry.model_copy(update={"text": private_text_key(entry.text)})
                                 for entry in inspection.quarantined])

    def restricted(self, value: str) -> bool:
        folded = private_text_key(value)
        return self.guard.check(folded) != folded or any(secret in folded for secret in self.values)

    def restricts_source(self, source: str) -> bool:
        # A stored feature can use JSON escapes inside its literal values. Check what those mean
        # as well as the original bytes, including titles and comments left out of the compiled plan.
        if self.restricted(source):
            return True
        for match in re.finditer(_QUOTED, source):
            try:
                literal = json.loads(match[0])
            except ValueError:
                continue  # arbitrary prose in comments is permitted
            if self.restricted(literal):
                return True
        return False


def controls(inspection: Inspection) -> dict[str, Control]:
    """Resolve duplicate names using the captured ID and omit controls without a unique locator."""
    found = []
    privacy = FeaturePrivacy(inspection)
    withheld = {entry.element_id for entry in inspection.quarantined}
    for e in inspection.elements:
        if e.element_id in withheld or not any(loc.unique for loc in safe_locators(e)):
            continue
        name = " ".join((safe_accessible_name(e) or e.label_text or safe_text(e) or "Unnamed").split())
        label = f"{name} ({e.role or e.tag})"
        if not privacy.restricted(name) and not privacy.restricted(label):
            found.append((label, e))
    counts = Counter(label for label, _ in found)
    result = {}
    for label, e in found:
        if counts[label] > 1:
            label = f"{label} [{e.element_id} in {inspection.inspection_id}]"
        result[label] = Control(label, e.element_id, _actions(e))
    return result


def _value(literal: str) -> str:
    value = json.loads(literal)
    if not value.isprintable() and value != "":
        raise ValueError("Use a single line of printable text inside quotes.")
    return value


def _target(options: dict[str, Control], label: str, action: str | None = None) -> str:
    reference = _value(label)
    control = options.get(reference)
    if control is None and re.search(r" \[e\d+(?: in [^\]]+)?\]$", reference):
        raise ValueError("This duplicate control reference belongs to another or unknown inspection; choose it again in the step builder.")
    if control is None:
        raise ValueError("Choose a control from this inspection's step builder.")
    if action and action not in control.actions:
        raise ValueError(f"The step builder does not offer {action} for {label}.")
    return control.element_id


def _action(text: str, options: dict[str, Control]) -> CaseStep:
    if matched := _ACTION.fullmatch(text):
        action, label = matched.groups()
        return CaseStep(action=action, element_id=_target(options, label, action))
    if matched := _FILL.fullmatch(text):
        value, label = matched.groups()
        return CaseStep(action="fill", value=_value(value), element_id=_target(options, label, "fill"))
    raise ValueError("Choose a supported When action from the step builder.")


def _expectation(text: str, options: dict[str, Control]) -> ExpectedResult:
    if matched := _MESSAGE.fullmatch(text):
        kind, value, target = "page_text_exact", _value(matched[1]), None
        if not value.strip():
            raise ValueError("Enter the message you expect to see.")
        # Keep a multi-sentence UI message inside one of the plan reader's recognized quote pairs.
        pairs = (('"', '"'), ("“", "”"), ("«", "»"), ("‘", "’"), ("'", "'"))
        left, right = next((pair for pair in pairs if pair[1] not in value), pairs[0])
        evidence = f"The page should show {left}{value}{right}."
    elif matched := _STATE.fullmatch(text):
        kind, value, target = matched[2], "", _target(options, matched[1])
        evidence = f"The control {matched[1]} should be {kind}."
    else:
        raise ValueError("Choose a message or control state from the step builder.")
    return ExpectedResult(kind=kind, element_id=target, expected=value, evidence=evidence,
                          source="requirement", basis="observed")


def _case(number: int, heading: int, name: str, lines: list[tuple[int, str]], path: str,
          options: dict[str, Control]) -> TestCase:
    steps, outcomes = [], []
    states = {}
    phase = ""
    for lineno, line in lines:
        keyword, _, body = line.partition(" ")
        if keyword == "And":
            keyword = phase
        try:
            if keyword == "Given" and not phase and body == _GIVEN:
                steps.append(CaseStep(action="goto", value=path))
            elif keyword == "When" and phase in {"Given", "When"}:
                steps.append(_action(body, options))
            elif keyword == "Then" and phase in {"When", "Then"}:
                result = _expectation(body, options)
                if result.kind in _OPPOSITE:
                    opposite = _OPPOSITE[result.kind]
                    conflict = states.get((result.element_id, opposite))
                    if conflict:
                        raise ValueError(f"The same control cannot be both {opposite} (line {conflict}) and "
                                         f"{result.kind}. Use separate scenarios for different outcomes.")
                    states[result.element_id, result.kind] = lineno
                outcomes.append(result)
            else:
                raise ValueError("Start with 'Given I am on the inspected page', add When actions, then Then checks.")
        except ValueError as exc:
            raise InvalidInput(f"Line {lineno}: {exc}") from exc
        phase = keyword
    if not outcomes:
        raise InvalidInput(f"Line {heading}: complete this scenario with a Given, a When and a Then.")
    return TestCase(case_id=f"c{number:02d}", name=name, intent=name, steps=steps, expected_results=outcomes)


def compile_feature(source: str, inspection: Inspection) -> FeatureDraft:
    """Preview a closed step vocabulary. Every executable step must have an explicit source line."""
    if inspection.status != "done":
        raise InvalidInput("Finish the inspection before writing scenarios.")
    if len(source) > 64000:
        raise InvalidInput("Use at most 64,000 characters in one feature.")
    lines = [(n, line.strip()) for n, line in enumerate(source.splitlines(), 1)
             if line.strip() and not line.lstrip().startswith("#")]
    if not lines or not lines[0][1].startswith("Feature:") or not (title := lines[0][1][8:].strip()):
        raise InvalidInput(f"Line {lines[0][0] if lines else 1}: start with Feature: and a short name.")
    groups: list[tuple[int, str, list[tuple[int, str]]]] = []
    for n, line in lines[1:]:
        if line.startswith("Scenario:"):
            name = line[9:].strip()
            if not name or len(groups) >= 99:
                raise InvalidInput(f"Line {n}: give each scenario a name and use at most 99 scenarios.")
            groups.append((n, name, []))
        elif not groups:
            raise InvalidInput(f"Line {n}: add Scenario: and a name below the feature. Outlines are unsupported.")
        else:
            groups[-1][2].append((n, line))
    if not groups:
        raise InvalidInput(f"Line {lines[0][0]}: add a named Scenario below the feature.")
    location = urlsplit(inspection.final_url or inspection.url)
    if location.query or location.fragment:
        raise InvalidInput("The runner opens a page path. Inspect the intended page without a query or fragment.")
    path = location.path or "/"
    options = controls(inspection)
    cases = [_case(i, *group, path, options) for i, group in enumerate(groups, 1)]
    requirements = [r.evidence for case in cases for r in case.expected_results]
    for case in cases:
        for result in case.expected_results:
            if result.kind == "page_text_exact":
                # A citation is drawn from one sentence; the goal and executable check retain the entire message.
                result.evidence = re.split(r"(?<=[.!?])\s+", result.evidence, maxsplit=1)[0]
    plan = CasePlan(plan_id="", inspection_id=inspection.inspection_id,
                    goal="\n\n".join(dict.fromkeys([title, *requirements])), cases=cases)
    blockers = approval_blockers(plan, inspection)
    if blockers:
        headings = {case.case_id: group[0] for case, group in zip(cases, groups, strict=True)}
        # Plan-wide requirements belong to the feature header and have no case ID.
        raise InvalidInput(" ".join(
            f"Line {headings.get(note.partition(':')[0], lines[0][0])}: {note}" for note in blockers
        ))
    return FeatureDraft(title, plan)
