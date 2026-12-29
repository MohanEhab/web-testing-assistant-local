"""A quick accessibility check over the captured elements.

It is not a full audit. It flags six things that also make tests fragile or pages hard to use:

- a control (button, link, ...) with no accessible name, or one named only by its title attribute
  (a tooltip that touch screens never show and many screen readers skip);
- a form field with no label (no name at all, or a name that is not shown on screen: aria-label or
  title only);
- a field labelled only by its placeholder, which disappears as soon as the user types;
- an element with an inline click handler that the keyboard cannot reach: it is not a native control
  (button, link with an address, field, summary, editable area) and has no tabindex of 0 or more, so
  a keyboard user cannot get to it, and with no role a screen reader does not announce it as a control
  either;
- an `id` value used by more than one element;
- a click target smaller than 24 by 24 CSS pixels (WCAG 2.2, success criterion 2.5.8), unless one of
  the criterion's exceptions applies: the target is a link inside a sentence, it has enough space
  around it (a 24 pixel circle on its centre touches no other target), or it is a checkbox or radio
  button whose <label> can be clicked as well.

It is a pure function over the findings, so it can be tested without a browser.
"""

from __future__ import annotations

import math
import re
from typing import Optional

from wta.inspector.locators import is_field
from wta.models import A11yIssue, BoundingBox, ElementFinding

MIN_TARGET = 24  # CSS pixels
# Boxes are measured to a tenth of a pixel, so an overlap smaller than this is rounding, not crowding:
# circles that only meet pass, as in WCAG's own example of 20 by 20 targets with 4 pixel gaps.
SPACING_TOLERANCE = 0.05  # CSS pixels

# Tags the browser puts in the keyboard order by themselves (a and area only with an href).
FOCUSABLE_TAGS = {"button", "input", "select", "textarea", "summary"}
# The start of a tabindex value as the browser reads it: spaces, an optional sign, then digits.
TABINDEX_NUMBER = re.compile(r"\s*([+-]?\d+)")


def _as_raw(element: ElementFinding) -> dict:
    """The few fields `is_field` reads, taken from a finding."""
    return {"tag": element.tag, "role": element.role, "attributes": element.attributes}


def _what(element: ElementFinding) -> str:
    """A short name for the kind of control, for messages: its role, or its tag."""
    return element.role or element.tag


def _name_issues(element: ElementFinding) -> list[A11yIssue]:
    """Missing names and weak labels for one element."""
    source = element.name_source or "none"
    has_name = bool(element.accessible_name)
    if is_field(_as_raw(element)):
        if not has_name:
            return [A11yIssue(
                kind="unlabelled_field",
                element_id=element.element_id,
                message=f"This {_what(element)} has no label and no accessible name.",
                detail={"name_source": source},
            )]
        if source in {"aria-label", "title"}:
            return [A11yIssue(
                kind="unlabelled_field",
                element_id=element.element_id,
                message=f"This {_what(element)} has no visible label; it is named only by its {source} attribute.",
                detail={"name_source": source},
            )]
        if source == "placeholder":
            return [A11yIssue(
                kind="placeholder_only_label",
                element_id=element.element_id,
                message=(
                    f"This {_what(element)} is labelled only by its placeholder, which disappears as soon as "
                    "the user types."
                ),
                detail={"placeholder": element.accessible_name or ""},
            )]
        return []
    if not has_name:
        return [A11yIssue(
            kind="no_accessible_name",
            element_id=element.element_id,
            message=f"This {_what(element)} has no accessible name, so a screen reader announces it without one.",
            detail={"tag": element.tag},
        )]
    if source == "title":
        # The title attribute is the last name the accessible-name rules fall back to. It shows only as
        # a mouse tooltip, never on a touch screen, and many screen readers do not announce it, so the
        # control has no name that every user can rely on. The contract's kinds have no separate one for
        # a weak name, so it is reported as no_accessible_name and the message says why.
        return [A11yIssue(
            kind="no_accessible_name",
            element_id=element.element_id,
            message=(
                f"This {_what(element)} has no reliable accessible name: it is named only by its title "
                "attribute, which touch screens never show and many screen readers do not announce. "
                "Give it visible text or an aria-label."
            ),
            detail={"name_source": source, "name": element.accessible_name or ""},
        )]
    return []


def _in_keyboard_order(element: ElementFinding) -> bool:
    """True when a keyboard user can tab to the element: a native control, an editable area, or a
    tabindex of 0 or more (read like the browser does, so " 1" and "0.5" count and "-1" does not)."""
    attributes = element.attributes
    if element.tag in FOCUSABLE_TAGS:
        return True
    if element.tag in {"a", "area"} and "href" in attributes:
        return True
    if "contenteditable" in attributes and attributes["contenteditable"].strip().lower() != "false":
        return True
    number = TABINDEX_NUMBER.match(attributes.get("tabindex", ""))
    return number is not None and int(number.group(1)) >= 0


def _keyboard_issues(element: ElementFinding) -> list[A11yIssue]:
    """An element with an inline click handler that the keyboard cannot reach.

    Only an inline handler (an onclick attribute) shows in the markup that the element is meant to be
    clicked; a handler added from a script cannot be seen, so such elements are not checked.
    """
    if not element.has_click_handler or _in_keyboard_order(element):
        return []
    tabindex = element.attributes.get("tabindex")
    why = "it has no tabindex" if tabindex is None else f'its tabindex="{tabindex}" keeps it out of the keyboard order'
    if element.role is None:
        message = (
            f"This {element.tag} can be clicked (it has an inline click handler), but it has no role and "
            f"cannot be reached with the keyboard ({why}), so keyboard and screen-reader users cannot use it. "
            'Use a <button>, or give it a role, tabindex="0" and a key handler.'
        )
    else:
        message = (
            f"This {element.role} can be clicked (it has an inline click handler), but it cannot be reached "
            f"with the keyboard ({why}), so keyboard users cannot use it. "
            'Use a native control, or add tabindex="0" and a key handler.'
        )
    return [A11yIssue(
        kind="no_keyboard_access",
        element_id=element.element_id,
        message=message,
        detail={
            "tag": element.tag,
            "role": element.role or "none",
            "tabindex": "none" if tabindex is None else tabindex,
        },
    )]


def _duplicate_id_issues(elements: list[ElementFinding], duplicate_ids: dict[str, int]) -> list[A11yIssue]:
    """One issue per repeated id, linked to the first captured element that carries it."""
    issues = []
    for id_value, count in sorted(duplicate_ids.items()):
        owner: Optional[str] = next(
            (element.element_id for element in elements if element.attributes.get("id") == id_value), None
        )
        issues.append(A11yIssue(
            kind="duplicate_id",
            element_id=owner,
            message=f"The id '{id_value}' is used by {count} elements; an id must be unique on the page.",
            detail={"id": id_value, "count": str(count)},
        ))
    return issues


def _centre(box: BoundingBox) -> tuple[float, float]:
    return box.x + box.width / 2, box.y + box.height / 2


def _circle_touches_box(centre: tuple[float, float], radius: float, box: BoundingBox) -> bool:
    """True when a circle and a rectangle overlap (the nearest point of the box is inside the circle by
    more than the rounding tolerance)."""
    nearest_x = min(max(centre[0], box.x), box.x + box.width)
    nearest_y = min(max(centre[1], box.y), box.y + box.height)
    return math.hypot(centre[0] - nearest_x, centre[1] - nearest_y) < radius - SPACING_TOLERANCE


def _is_small(element: ElementFinding) -> bool:
    box = element.bbox
    return box is not None and (box.width < MIN_TARGET or box.height < MIN_TARGET)


def _small_target_issues(elements: list[ElementFinding], inline_ids: set[str]) -> list[A11yIssue]:
    """Targets under 24 by 24 pixels that no exception of WCAG 2.5.8 covers."""
    targets = [element for element in elements if element.visible and element.bbox is not None]
    small = [element for element in targets if _is_small(element)]
    radius = MIN_TARGET / 2
    issues = []
    for element in small:
        if element.element_id in inline_ids:
            continue  # a link inside a sentence: the "inline" exception
        if element.role in {"checkbox", "radio"} and element.name_source == "label":
            continue  # the <label> is part of the click target
        centre = _centre(element.bbox)
        crowded = any(
            other is not element and _circle_touches_box(centre, radius, other.bbox) for other in targets
        ) or any(
            other is not element and math.dist(centre, _centre(other.bbox)) < MIN_TARGET - SPACING_TOLERANCE
            for other in small
        )
        if not crowded:
            continue  # the "spacing" exception: enough room around it
        width, height = round(element.bbox.width), round(element.bbox.height)
        issues.append(A11yIssue(
            kind="small_target",
            element_id=element.element_id,
            message=(
                f"This {_what(element)} is {width} by {height} CSS pixels, smaller than the 24 by 24 minimum "
                "(WCAG 2.2, 2.5.8), and other targets are close to it."
            ),
            detail={"width": str(width), "height": str(height)},
        ))
    return issues


def check_accessibility(
    elements: list[ElementFinding],
    duplicate_ids: Optional[dict[str, int]] = None,
    inline_ids: Optional[set[str]] = None,
) -> list[A11yIssue]:
    """All issues for one inspection: names, labels and keyboard access first (in element order), then
    ids, then sizes.

    `duplicate_ids` maps each id used more than once on the page to its count; `inline_ids` holds the
    element ids of links that sit inside a line of text.
    """
    issues: list[A11yIssue] = []
    for element in elements:
        issues.extend(_name_issues(element))
        issues.extend(_keyboard_issues(element))
    issues.extend(_duplicate_id_issues(elements, duplicate_ids or {}))
    issues.extend(_small_target_issues(elements, inline_ids or set()))
    return issues
