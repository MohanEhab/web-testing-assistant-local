"""The grounding checker.

Every answer is checked against what the inspection really observed before the tester sees it:

- every element id the answer names (in a field or written in its text) must be one the inspection
  observed; otherwise the id goes in `unknown_ids` and that part of the answer is blocked;
- an observed but unselected id warns for context and blocks actions targeting it;
- a proposed locator must equal, after trimming spaces, one of the observed locators of an element
  named in the same action; otherwise it goes in `unknown_locators` and the action is blocked;
- an action that targets one element must use a locator that matched exactly one element when the
  page was inspected (the brief: "validate locators, including uniqueness").

`locator_match_counts` has one entry per next action: how many elements its locator matched when the
page was inspected, or None when no locator was checked. Read the count there, not from the notes;
the notes are wording for people and may change.

`valid` is True only when nothing is blocked. Parts are named like "observations[1]".
"""

from __future__ import annotations

import re
from typing import Optional

from wta.models import ElementFinding, GroundingCheck, Inspection, Locator, ModelSuggestion, NextAction

# An element id written inside free text, for example "press e042". Ids look like "e007".
ELEMENT_ID_IN_TEXT = re.compile(r"\be\d{3,}\b")

_ROLE = r"(?:button|link|control|element|field|input|checkbox|radio|menu|selector)s?"
_TARGET_QUESTION = re.compile(
    rf"\b(?:where\s+(?:is|are|can|could|should|do)\b[^?]*\b{_ROLE}\b|"
    rf"(?:which|what)\s+(?:(?:specific|named|visible)\s+)?{_ROLE}\b|"
    rf"(?:^(?:please\s+)?|(?:can|could|would)\s+you\s+(?:please\s+)?)"
    rf"(?:select|identify|locate|choose|show|provide|specify|find|point\s+to)\b[^?]*\b{_ROLE}\b)", re.I,
)


def _explicit_target(goal: str, element: ElementFinding) -> bool:
    """Require an identified target when the answer itself says a control is unresolved."""
    normalized = " ".join(goal.casefold().split())
    for name in (element.element_id, element.accessible_name, element.label_text):
        label = " ".join((name or "").casefold().split())
        if label and re.search(r"(?<!\w)" + re.escape(label) + r"(?!\w)", normalized):
            return True
    return False


def ids_in_text(*texts: Optional[str]) -> list[str]:
    found: list[str] = []
    for text in texts:
        found.extend(ELEMENT_ID_IN_TEXT.findall(text or ""))
    return found


def _add_once(items: list[str], value: str) -> None:
    if value not in items:
        items.append(value)


def observed_locators(element: ElementFinding) -> list[Locator]:
    locators = list(element.locators)
    if element.best_locator is not None:
        locators.append(element.best_locator)
    return locators


class _Checker:
    """Collects the findings for one answer."""

    def __init__(self, inspection: Inspection, selected_ids: list[str]) -> None:
        self.elements = {element.element_id: element for element in inspection.elements}
        self.selected = set(selected_ids)
        self.check = GroundingCheck(valid=True)

    def block(self, part: str, note: str) -> None:
        _add_once(self.check.blocked, part)
        self.check.notes.append(note)

    def check_ids(self, part: str, element_ids: list[str]) -> None:
        unknown: list[str] = []
        for element_id in element_ids:
            if element_id not in self.elements:
                _add_once(unknown, element_id)
                _add_once(self.check.unknown_ids, element_id)
            elif element_id not in self.selected and element_id not in self.check.unselected_ids:
                self.check.unselected_ids.append(element_id)
                self.check.notes.append(
                    f"{part} mentions {element_id}, which was observed but not selected by the tester."
                )
        if unknown:
            self.block(part, f"{part} names {', '.join(unknown)}, which the inspection never observed.")

    def check_locator(self, part: str, action: NextAction) -> Optional[int]:
        """Check the action's locator; return how many elements it matched on the page, or None.

        None means no locator was checked: the action has none, names no observed element, or
        proposes a locator the inspection never recorded.
        """
        if action.locator is None or not action.locator.strip():
            return None
        proposed = action.locator.strip()
        named = [self.elements[i] for i in action.element_ids if i in self.elements]
        if not named:
            _add_once(self.check.unknown_locators, proposed)
            self.block(part, f"{part} proposes the locator {proposed} but names no observed element to check it against.")
            return None

        matches = [
            locator
            for element in named
            for locator in observed_locators(element)
            if locator.expression.strip() == proposed
        ]
        names = ", ".join(element.element_id for element in named)
        if not matches:
            _add_once(self.check.unknown_locators, proposed)
            self.block(part, f"{part}: the locator {proposed} is not one of the observed locators of {names}.")
            return None
        # A unique match wins: the same expression recorded on several named elements counts once.
        checked = next((locator for locator in matches if locator.unique), matches[0])
        if len(action.element_ids) == 1 and not checked.unique:
            self.block(
                part,
                f"{part}: the locator {proposed} matched {checked.match_count} elements when the page was "
                "inspected, so it cannot target exactly one element.",
            )
        return checked.match_count


def check_grounding(suggestion: ModelSuggestion, inspection: Inspection, selected_ids: list[str],
                    *, goal: str = "") -> GroundingCheck:
    """Check one answer against the inspection and the tester's selection."""
    checker = _Checker(inspection, selected_ids)

    checker.check_ids("summary", ids_in_text(suggestion.summary))
    for index, observation in enumerate(suggestion.observations):
        checker.check_ids(f"observations[{index}]", [observation.element_id, *ids_in_text(observation.text)])
    for index, assumption in enumerate(suggestion.assumptions):
        ids = [*assumption.element_ids, *ids_in_text(assumption.text, assumption.question)]
        checker.check_ids(f"assumptions[{index}]", ids)
    unresolved_target = bool(goal and any(_TARGET_QUESTION.search(q) for q in suggestion.clarifying_questions))
    for index, action in enumerate(suggestion.next_actions):
        part = f"next_actions[{index}]"
        checker.check_ids(part, [*action.element_ids, *ids_in_text(action.action, action.rationale)])
        checker.check.locator_match_counts.append(checker.check_locator(part, action))
        outside = [eid for eid in action.element_ids if eid in checker.elements and eid not in checker.selected]
        if outside and part not in checker.check.blocked:
            checker.block(part, f"{part}: select {', '.join(outside)} before acting on it.")
        if unresolved_target and (
            not action.element_ids or any(eid not in checker.elements or eid not in checker.selected
                                          or not _explicit_target(goal, checker.elements[eid])
                                          for eid in action.element_ids)
        ):
            checker.block(part, f"{part}: the answer asks for an unresolved control, but this action is not "
                                "on a control explicitly identified in the goal. Resolve the control first.")
    for index, question in enumerate(suggestion.clarifying_questions):
        checker.check_ids(f"clarifying_questions[{index}]", ids_in_text(question))

    checker.check.valid = not checker.check.blocked
    return checker.check
