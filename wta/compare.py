"""The rescan preview (extra 6.8): what changed between two inspections of a page.

`compare_inspections(base, other)` is a pure function: it reads two stored inspections and returns an
`InspectionComparison` without touching the browser, the database or the model. Phase 2 builds its
locator repairs on this result.

How elements are matched, in this order (each step only looks at elements not matched yet):
1. the same test id (`data-testid`),
2. the same role and accessible name,
3. the same `id` attribute,
4. the same role, accessible name and nearby text (for a control in a table row, the row's text),
5. the same CSS path,
6. a difflib similarity of name and text above 0.8, best pairs first.
Steps 1 to 5 match only when the key is unique on both sides, so the three "Add to basket" buttons of
the demo site are never paired by their shared name; they fall through to their nearby text or their
CSS paths instead. Step 4 keeps a reordered table's "Reserve" buttons with their own rows.
Elements left over are removed (only in the base) or added (only in the other inspection).

For every matched pair the comparison lists what changed (renamed, re_roled, moved, attributes, state,
locator) in plain sentences, and whether the base's best locator still finds exactly this element.
A CSS path that changed only because elements before it came or went is not reported as a move.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Callable
from typing import Optional

from wta.models import ChangeKind, ElementChange, ElementFinding, ElementRef, Inspection, InspectionComparison, Locator

SIMILARITY_THRESHOLD = 0.8

Pair = tuple[ElementFinding, ElementFinding]


def compare_inspections(base: Inspection, other: Inspection) -> InspectionComparison:
    """Compare the base inspection (usually the earlier one) with another one (usually the rescan)."""
    pairs, removed, added = match_elements(base.elements, other.elements)
    shifted = shifted_pairs(pairs)

    changed: list[ElementChange] = []
    unchanged_count = 0
    for base_element, other_element in sorted(pairs, key=lambda pair: pair[0].index):
        change = describe_change(base_element, other_element, other,
                                 only_shifted=base_element.element_id in shifted)
        if change.kinds:
            changed.append(change)
        else:
            unchanged_count += 1

    return InspectionComparison(
        base_inspection_id=base.inspection_id,
        other_inspection_id=other.inspection_id,
        base_url=base.url,
        other_url=other.url,
        base_site_version=base.site_version,
        other_site_version=other.site_version,
        added=[element_ref(e) for e in sorted(added, key=lambda e: e.index)],
        removed=[element_ref(e) for e in sorted(removed, key=lambda e: e.index)],
        changed=changed,
        unchanged_count=unchanged_count,
        element_pairs={base_element.element_id: other_element.element_id
                       for base_element, other_element in sorted(pairs, key=lambda pair: pair[0].index)},
    )


def element_ref(element: ElementFinding) -> ElementRef:
    """The short reference to an element that the comparison lists show."""
    return ElementRef(
        element_id=element.element_id,
        tag=element.tag,
        role=element.role,
        accessible_name=element.accessible_name,
        best_locator=element.best_locator.expression if element.best_locator else None,
    )


# ------------------------------------------------------------------------------------ matching


def _normal(text: Optional[str]) -> str:
    """Text with runs of spaces collapsed, for comparing names and labels."""
    return " ".join((text or "").split())


def _test_id_key(element: ElementFinding) -> Optional[str]:
    return element.attributes.get("data-testid") or None


def _role_and_name_key(element: ElementFinding) -> Optional[str]:
    name = _normal(element.accessible_name).casefold()
    if not element.role or not name:
        return None
    return f"{element.role}|{name}"


def _id_key(element: ElementFinding) -> Optional[str]:
    return element.attributes.get("id") or None


def _role_name_and_nearby_key(element: ElementFinding) -> Optional[str]:
    """Role, name and nearby text: tells apart controls that share a name, such as the same button in
    every table row, by the text around them rather than by their position."""
    role_and_name = _role_and_name_key(element)
    nearby = _normal(element.nearby_text).casefold()
    if role_and_name is None or not nearby:
        return None
    return f"{role_and_name}|{nearby}"


def _css_path_key(element: ElementFinding) -> Optional[str]:
    return element.css_path or None


MATCH_KEYS: list[Callable[[ElementFinding], Optional[str]]] = [
    _test_id_key,
    _role_and_name_key,
    _id_key,
    _role_name_and_nearby_key,
    _css_path_key,
]


def match_elements(
    base_elements: list[ElementFinding], other_elements: list[ElementFinding]
) -> tuple[list[Pair], list[ElementFinding], list[ElementFinding]]:
    """Pair the elements of two inspections. Returns (pairs, removed, added)."""
    base_left = list(base_elements)
    other_left = list(other_elements)
    pairs: list[Pair] = []

    for key in MATCH_KEYS:
        new_pairs = _pairs_with_unique_key(base_left, other_left, key)
        pairs.extend(new_pairs)
        base_left = [e for e in base_left if all(e is not b for b, _ in new_pairs)]
        other_left = [e for e in other_left if all(e is not o for _, o in new_pairs)]

    new_pairs = _pairs_by_similarity(base_left, other_left)
    pairs.extend(new_pairs)
    base_left = [e for e in base_left if all(e is not b for b, _ in new_pairs)]
    other_left = [e for e in other_left if all(e is not o for _, o in new_pairs)]

    return pairs, base_left, other_left


def _group_by(elements: list[ElementFinding], key: Callable[[ElementFinding], Optional[str]]) -> dict[str, list[ElementFinding]]:
    groups: dict[str, list[ElementFinding]] = {}
    for element in elements:
        value = key(element)
        if value is not None:
            groups.setdefault(value, []).append(element)
    return groups


def _pairs_with_unique_key(
    base_elements: list[ElementFinding],
    other_elements: list[ElementFinding],
    key: Callable[[ElementFinding], Optional[str]],
) -> list[Pair]:
    """Pair elements whose key value appears exactly once on each side."""
    base_groups = _group_by(base_elements, key)
    other_groups = _group_by(other_elements, key)
    pairs = []
    for value, base_group in base_groups.items():
        other_group = other_groups.get(value, [])
        if len(base_group) == 1 and len(other_group) == 1:
            pairs.append((base_group[0], other_group[0]))
    return pairs


def _similarity_text(element: ElementFinding) -> str:
    return f"{_normal(element.accessible_name)} {_normal(element.text)}".strip().casefold()


def _pairs_by_similarity(base_elements: list[ElementFinding], other_elements: list[ElementFinding]) -> list[Pair]:
    """Pair the remaining elements whose name and text are more than 80 percent alike, best first.

    Ties go to the pair with the same role, then to the pair closest in page order.
    """
    candidates = []
    for base_element in base_elements:
        base_text = _similarity_text(base_element)
        if not base_text:
            continue
        for other_element in other_elements:
            other_text = _similarity_text(other_element)
            if not other_text:
                continue
            ratio = difflib.SequenceMatcher(None, base_text, other_text).ratio()
            if ratio > SIMILARITY_THRESHOLD:
                different_role = base_element.role != other_element.role
                distance = abs(base_element.index - other_element.index)
                candidates.append((-ratio, different_role, distance, base_element.index, other_element.index,
                                   base_element, other_element))

    candidates.sort(key=lambda c: c[:5])
    pairs: list[Pair] = []
    used_base: set[str] = set()
    used_other: set[str] = set()
    for *_, base_element, other_element in candidates:
        if base_element.element_id in used_base or other_element.element_id in used_other:
            continue
        pairs.append((base_element, other_element))
        used_base.add(base_element.element_id)
        used_other.add(other_element.element_id)
    return pairs


# ------------------------------------------------------------------------------- shifted elements

_POSITION = re.compile(r":nth-(?:of-type|child)\(\d+\)")


def _path_pattern(css_path: str) -> str:
    """A CSS path without its position numbers (`:nth-of-type(n)` and `:nth-child(n)`)."""
    return _POSITION.sub("", css_path)


def shifted_pairs(pairs: list[Pair]) -> set[str]:
    """The base element ids of pairs whose CSS path changed only because elements before them came or went.

    Such a path differs only in its position numbers, and the element keeps its place in order among
    the matched elements that share its path pattern on both sides. A field after a new field, or a
    nav link after a removed one, is shifted. A table row that was reordered changes its place among
    the other rows, so it is not shifted and is still reported as moved.
    """
    groups: dict[str, list[Pair]] = {}
    for base_element, other_element in pairs:
        pattern = _path_pattern(base_element.css_path)
        if pattern and pattern == _path_pattern(other_element.css_path):
            groups.setdefault(pattern, []).append((base_element, other_element))

    shifted: set[str] = set()
    for group in groups.values():
        base_order = sorted(group, key=lambda pair: pair[0].index)
        other_order = sorted(group, key=lambda pair: pair[1].index)
        for place, (base_element, other_element) in enumerate(base_order):
            if base_element.css_path != other_element.css_path and other_order[place][0] is base_element:
                shifted.add(base_element.element_id)
    return shifted


# ---------------------------------------------------------------------------- describing a change


def describe_change(
    base_element: ElementFinding, other_element: ElementFinding, other: Inspection, *, only_shifted: bool = False
) -> ElementChange:
    """What changed between two matched elements, as change kinds plus plain sentences.

    `only_shifted` says the CSS path changed only because elements before this one came or went (see
    `shifted_pairs`); that path change is then not reported as a move.
    """
    kinds: list[ChangeKind] = []
    details: list[str] = []

    checks: list[tuple[ChangeKind, list[str]]] = [
        ("renamed", _name_changes(base_element, other_element)),
        ("re_roled", _role_changes(base_element, other_element)),
        ("moved", _place_changes(base_element, other_element, only_shifted)),
        ("attributes", _attribute_changes(base_element, other_element)),
        ("state", _state_changes(base_element, other_element)),
    ]
    still_unique, match_count, locator_details = _locator_changes(base_element, other_element, other)
    checks.append(("locator", locator_details))

    for kind, sentences in checks:
        if sentences:
            kinds.append(kind)
            details.extend(sentences)

    return ElementChange(
        base=element_ref(base_element),
        other=element_ref(other_element),
        kinds=kinds,
        details=details,
        best_locator_still_unique=still_unique,
        best_locator_match_count=match_count,
    )


def _name_changes(base: ElementFinding, other: ElementFinding) -> list[str]:
    old_name, new_name = _normal(base.accessible_name), _normal(other.accessible_name)
    sentences = []
    if old_name != new_name:
        sentences.append(f"name '{old_name}' became '{new_name}'")
    # The label and the visible text are reported only when they changed differently from the name.
    for field in ("label_text", "text"):
        old, new = _normal(getattr(base, field)), _normal(getattr(other, field))
        if old != new and (old, new) != (old_name, new_name):
            label = "label" if field == "label_text" else "text"
            sentences.append(f"{label} '{old}' became '{new}'")
    return sentences


def _role_changes(base: ElementFinding, other: ElementFinding) -> list[str]:
    sentences = []
    if base.role != other.role:
        sentences.append(f"role '{base.role}' became '{other.role}'")
    if base.tag != other.tag:
        sentences.append(f"tag <{base.tag}> became <{other.tag}>")
    return sentences


def _place_changes(base: ElementFinding, other: ElementFinding, only_shifted: bool = False) -> list[str]:
    sentences = []
    if base.css_path != other.css_path and not only_shifted and not _path_changed_only_by_id(base, other):
        sentences.append(f"CSS path '{base.css_path}' became '{other.css_path}'")
    if base.region != other.region:
        sentences.append(f"region '{base.region}' became '{other.region}'")
    return sentences


def _path_changed_only_by_id(base: ElementFinding, other: ElementFinding) -> bool:
    """True when the CSS path differs only because the element's own id was renamed.

    A renamed id is already reported as an attribute change; it does not mean the element moved.
    """
    old_id, new_id = base.attributes.get("id"), other.attributes.get("id")
    if not old_id or not new_id or old_id == new_id:
        return False
    return base.css_path.replace(f"#{old_id}", f"#{new_id}") == other.css_path


def _attribute_changes(base: ElementFinding, other: ElementFinding) -> list[str]:
    sentences = []
    for name in sorted(set(base.attributes) | set(other.attributes)):
        old, new = base.attributes.get(name), other.attributes.get(name)
        if old == new:
            continue
        if new is None:
            sentences.append(f"attribute {name} '{old}' was removed")
        elif old is None:
            sentences.append(f"attribute {name} '{new}' was added")
        else:
            sentences.append(f"attribute {name} '{old}' became '{new}'")
    return sentences


def _state_changes(base: ElementFinding, other: ElementFinding) -> list[str]:
    sentences = []
    if base.visible != other.visible:
        sentences.append("now visible" if other.visible else f"now hidden ({other.hidden_reason or 'reason not recorded'})")
    if base.enabled != other.enabled:
        sentences.append("now enabled" if other.enabled else "now disabled")
    if base.editable != other.editable:
        sentences.append("now editable" if other.editable else "now read-only")
    if base.checked is not None and other.checked is not None and base.checked != other.checked:
        sentences.append("now checked" if other.checked else "now not checked")
    if base.required != other.required:
        sentences.append("now required" if other.required else "no longer required")
    return sentences


# The inspector records some locators only when they find the element alone (see `locate` in
# wta/inspector/worker.py): role locators scoped to a table row, a named container or a repeated card,
# and selectors on a data-* attribute that is page data. When one of these is missing from the other
# inspection, it may match several elements rather than none.
_DATA_ATTRIBUTE_LOCATOR = re.compile(r'^page\.locator\("[a-z][a-z0-9-]*\[data-')


def _is_scoped_role(locator: Locator) -> bool:
    expression = locator.expression
    return locator.strategy == "role" and (expression.count("get_by_role(") > 1 or ".filter(has_text=" in expression)


def _recorded_only_when_unique(locator: Locator) -> bool:
    if _is_scoped_role(locator):
        return True
    return locator.strategy == "css_attr" and bool(_DATA_ATTRIBUTE_LOCATOR.match(locator.expression.strip()))


def _count_sentence(expression: str, match_count: int, element_id: Optional[str] = None) -> str:
    """What a locator that no longer finds this element alone does now, by its match count."""
    if match_count == 0:
        return (f"the base's best locator {expression} matches none of the elements in the other inspection, "
                "so a test using it will now fail")
    if match_count == 1:
        where = f" ({element_id})" if element_id else ""
        return f"the base's best locator {expression} now finds a different element{where}"
    return f"the base's best locator {expression} now matches {match_count} elements"


def _locator_changes(
    base: ElementFinding, other_element: ElementFinding, other: Inspection
) -> tuple[Optional[bool], Optional[int], list[str]]:
    """Whether the base's best locator still finds exactly this element, how many elements of the other
    inspection it matches, and sentences explaining it.

    The answer comes from the locators the inspector observed on the live page: the other inspection
    recorded each locator's match count at rescan time. A best locator recorded on no element of the
    other inspection matches none of them, so a test using it will now fail; the kinds recorded only
    when unique are the exception, and their count is left unknown.
    """
    best = base.best_locator
    if best is None:
        return None, None, []

    expression = best.expression.strip()
    sentences = []
    new_best = other_element.best_locator
    if new_best is None:
        sentences.append(f"best locator {expression} has no replacement in the other inspection")
    elif new_best.expression.strip() != expression:
        sentences.append(f"best locator {expression} became {new_best.expression.strip()}")

    same_element = [loc for loc in other_element.locators if loc.expression.strip() == expression]
    if same_element:
        observed = same_element[0]
        if observed.unique:
            return True, 1, sentences
        # A locator that already matched several elements in the base has not changed.
        if best.unique or observed.match_count < 2:
            sentences.append(_count_sentence(expression, observed.match_count))
        return False, observed.match_count, sentences

    for element in other.elements:
        if element is other_element:
            continue
        found = next((loc for loc in element.locators if loc.expression.strip() == expression), None)
        if found is not None:
            sentences.append(_count_sentence(expression, found.match_count, element.element_id))
            return False, found.match_count, sentences

    if _is_scoped_role(best):
        plain = next((loc for loc in other_element.locators if loc.unique and loc.strategy == "role"
                      and not _is_scoped_role(loc)), None)
        if plain is not None:
            sentences.append(f"the base's best locator {expression} was not counted in the other inspection, "
                             f"because the name is now unique on the page and {plain.expression.strip()} "
                             "finds this element alone")
            return None, None, sentences
    if _recorded_only_when_unique(best):
        sentences.append(f"the base's best locator {expression} no longer finds this element alone "
                         "(the inspector records this kind of locator only when it does)")
        return False, None, sentences

    sentences.append(_count_sentence(expression, 0))
    return False, 0, sentences
