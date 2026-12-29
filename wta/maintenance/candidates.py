"""Repair candidates: which elements of a new inspection could be the element a broken locator used to find.

`score_candidate(old, new)` compares an element of the old inspection with one of the new inspection on
seven fields, each with a fixed weight (`WEIGHTS`, adding up to 1):

- tag (.15), role (.2), the `type` attribute (.1), the containing form (`form_id`, .15) and the landmark
  region (.1) count fully when they are equal, and not at all otherwise. A value missing on both sides
  is equal;
- the accessible name (.15) and the label, or the nearby text when there is no label (.15), count by how
  alike they are: difflib's ratio on the text with runs of spaces collapsed and case ignored.

Scoring never reads anything that only says which element it is or where it sits: the element id, the
capture index, the id attribute, the CSS path, the XPath, the bounding box or the locators (which are
built from them). Demo v3 shows why: its "Continue" button for accounts sits exactly where v2's single
"Log in" button sat, so any position signal would quietly pick it, and the tester would never be asked
to choose between it and the identical guest button.

`candidates_for(old, new_inspection)` lists the elements of the new inspection that a test could use
(at least one observed locator found them alone) and that score at least `CANDIDATE_MIN_SCORE`, best
first. Ties are listed in page order for display only: whether a choice is clear is decided by
`AMBIGUITY_MARGIN` in drift.py, never by that order.
"""

from __future__ import annotations

import difflib
from typing import Optional

from wta.models import ElementFinding, Inspection, Locator, RepairCandidate

CANDIDATE_MIN_SCORE = 0.5
AMBIGUITY_MARGIN = 0.05

WEIGHTS: dict[str, float] = {
    "tag": 0.15,
    "role": 0.2,
    "type": 0.1,
    "form_id": 0.15,
    "region": 0.1,
    "accessible_name": 0.15,
    "label_or_nearby_text": 0.15,
}

# Suppress floating-point addition noise without rounding to a display precision at decision boundaries.
SCORE_DIGITS = 14


def normal_text(text: Optional[str]) -> str:
    """Text with runs of spaces collapsed and the ends trimmed ("" for None)."""
    return " ".join((text or "").split())


def shown(text: Optional[str]) -> str:
    """A value as the evidence shows it: in single quotes, or `none` when it is missing or empty."""
    value = normal_text(text)
    return f"'{value}'" if value else "none"


def similarity(old: Optional[str], new: Optional[str]) -> float:
    """How alike two texts are, from 0 to 1, ignoring case and runs of spaces. Two missing texts are alike."""
    return difflib.SequenceMatcher(None, normal_text(old).casefold(), normal_text(new).casefold()).ratio()


def _type(element: ElementFinding) -> Optional[str]:
    value = element.attributes.get("type")
    return value.strip().lower() if value is not None else None


def _label_or_nearby(element: ElementFinding) -> Optional[str]:
    return element.label_text if normal_text(element.label_text) else element.nearby_text


def _exact_fields(element: ElementFinding) -> dict[str, Optional[str]]:
    return {
        "tag": element.tag.lower(),
        "role": element.role,
        "type": _type(element),
        "form_id": element.form_id,
        "region": element.region,
    }


def _similar_fields(element: ElementFinding) -> dict[str, Optional[str]]:
    return {"accessible_name": element.accessible_name, "label_or_nearby_text": _label_or_nearby(element)}


def first_unique_locator(element: ElementFinding) -> Optional[Locator]:
    """The first observed locator that found this element alone, or None."""
    return next((item for item in element.locators if item.unique), None)


def score_candidate(old: ElementFinding, new: ElementFinding) -> RepairCandidate:
    """How likely `new` (in the new inspection) is the element `old` (in the old inspection), with the
    evidence: `matched` names each field that agrees, `changed` each field that differs and how.

    The candidate's locator is the new element's first unique observed locator; when it has none, its
    first observed locator with that locator's count (and `unique` false), or "" when it has no locator.
    """
    score = 0.0
    matched: list[str] = []
    changed: list[str] = []

    old_exact, new_exact = _exact_fields(old), _exact_fields(new)
    for field, old_value in old_exact.items():
        new_value = new_exact[field]
        if old_value == new_value:
            score += WEIGHTS[field]
            matched.append(f"{field}: {shown(new_value)}")
        else:
            changed.append(f"{field}: {shown(old_value)} -> {shown(new_value)}")

    old_similar, new_similar = _similar_fields(old), _similar_fields(new)
    for field, old_value in old_similar.items():
        new_value = new_similar[field]
        alike = similarity(old_value, new_value)
        score += WEIGHTS[field] * alike
        if alike == 1.0:
            matched.append(f"{field}: {shown(new_value)}")
        else:
            changed.append(f"{field}: {shown(old_value)} -> {shown(new_value)}")

    chosen = first_unique_locator(new) or (new.locators[0] if new.locators else None)
    return RepairCandidate(
        element_id=new.element_id,
        locator=chosen.expression.strip() if chosen else "",
        match_count=chosen.match_count if chosen else 0,
        unique=chosen.unique if chosen else False,
        score=round(score, SCORE_DIGITS),
        matched=matched,
        changed=changed,
    )


def candidates_for(old: ElementFinding, new_inspection: Inspection) -> list[RepairCandidate]:
    """The elements of the new inspection that could replace `old`: each has a unique observed locator and
    scores at least CANDIDATE_MIN_SCORE. Sorted by score, best first, then by capture index."""
    found: list[tuple[float, int, RepairCandidate]] = []
    for element in new_inspection.elements:
        if first_unique_locator(element) is None:
            continue
        candidate = score_candidate(old, element)
        if candidate.score >= CANDIDATE_MIN_SCORE:
            found.append((-candidate.score, element.index, candidate))
    found.sort(key=lambda item: item[:2])
    return [candidate for *_, candidate in found]
