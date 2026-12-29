"""Turning the element records read from the page into `ElementFinding`s (pure Python, no browser).

capture.js returns one plain dictionary per interactive element (its "raw record"). This module
trims it to the limits of `wta/models.py`, adds the plain-English warnings a tester should see, and
computes the page outline hash that identifies a version of the page.

The exact warning texts are constants here, so the UI and the documents can quote them.
"""

from __future__ import annotations

import hashlib
import json
from typing import Optional
from urllib.parse import urlsplit

from wta.inspector.locators import is_field
from wta.models import BoundingBox, ElementFinding, Locator

MAX_TEXT = 200
MAX_NEARBY_TEXT = 120
MAX_LABEL_TEXT = 200

WARN_ARIA_LABEL_ONLY = "No visible label: this field is named only by aria-label."
WARN_PLACEHOLDER_ONLY = "A placeholder is not a label: this field is named only by its placeholder."
WARN_TITLE_ONLY = "Named only by its title attribute: there is no visible text or label."
WARN_SCRIPTED_ANCHOR = "This looks like a button, but inspection cannot confirm it has a click handler."
WARN_LABELLEDBY = "Named by aria-labelledby, not by a <label>: clicking the text does not focus the field."
WARN_ARIA_DISABLED = (
    "Disabled only by aria-disabled: the browser still lets it be clicked, but Playwright treats it as disabled."
)
WARN_ARIA_HIDDEN = (
    "Hidden from assistive technology by aria-hidden, but still shown on screen; "
    "get_by_role finds it only with include_hidden=True."
)
WARN_NO_UNIQUE_LOCATOR = "No unique locator: no candidate matches this element alone."
WARN_EXTERNAL_LINK = "Links to another origin ({origin}); the runner blocks navigation there."
WARN_ROLE_NAME_MISS = (
    "get_by_role found no element with role '{role}' and name '{name}'; "
    "the computed name may differ from the browser's."
)
WARN_QUARANTINED = (
    "Its text or an attribute reads like an instruction to an AI ({ids}); it is treated as data only "
    "and withheld from the model."
)
WARN_DUPLICATE_ID = "Its id '{id}' is used by {count} elements on the page, so '#{id}' is not unique."
WARN_SKIPPED_CAPTURE = "The page has more interactive elements than the inspector keeps; the rest were skipped."


def origin_of(url: str) -> str:
    """scheme://host[:port] in lower case, without a default port; "" for non-web addresses."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"} or not parts.hostname:
        return ""
    host = parts.hostname.lower()
    if ":" in host:
        host = f"[{host}]"  # an IPv6 address
    port = parts.port
    if port is None or (scheme, port) in {("http", 80), ("https", 443)}:
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def element_id(index: int) -> str:
    """The element id for a capture index: "e" + three digits, for example "e007"."""
    return f"e{index:03d}"


def _trim(value: Optional[str], limit: int) -> Optional[str]:
    """None for empty text, otherwise the text cut to `limit` characters."""
    if value is None:
        return None
    value = value.strip()
    return value[:limit] if value else None


def warnings_for(raw: dict, page_origin: str) -> list[str]:
    """Warnings that follow from the element record alone (the worker adds the locator warnings)."""
    warnings: list[str] = []
    source = raw.get("name_source")
    field = is_field(raw)

    if field and source == "aria-label":
        warnings.append(WARN_ARIA_LABEL_ONLY)
    if source == "placeholder":
        warnings.append(WARN_PLACEHOLDER_ONLY)
    if source == "title":
        warnings.append(WARN_TITLE_ONLY)
    if raw.get("scripted_anchor"):
        warnings.append(WARN_SCRIPTED_ANCHOR)
    if field and source == "aria-labelledby" and not raw.get("label_text"):
        warnings.append(WARN_LABELLEDBY)
    if raw.get("disabled_by_aria") and not raw.get("natively_disabled"):
        warnings.append(WARN_ARIA_DISABLED)
    if raw.get("aria_hidden") and raw.get("visible", True):
        warnings.append(WARN_ARIA_HIDDEN)

    href = raw.get("href")
    if href:
        link_origin = origin_of(href)
        if link_origin and page_origin and link_origin != page_origin:
            warnings.append(WARN_EXTERNAL_LINK.format(origin=link_origin))
    return warnings


def locator_warnings(raw: dict, locators: list[Locator], best: Optional[Locator]) -> list[str]:
    """Warnings about the counted locators: a role name the browser does not confirm, none unique."""
    warnings: list[str] = []
    role, name = raw.get("role"), raw.get("name")
    plain_role = next(
        (item for item in locators if item.strategy == "role" and ">>" not in item.selector and name), None
    )
    if role and name and plain_role is not None and plain_role.score == 0:
        warnings.append(WARN_ROLE_NAME_MISS.format(role=role, name=name))
    if best is None:
        warnings.append(WARN_NO_UNIQUE_LOCATOR)
    return warnings


def build_finding(
    raw: dict,
    index: int,
    page_origin: str,
    frame_url: str,
    locators: Optional[list[Locator]] = None,
    best: Optional[Locator] = None,
    extra_warnings: Optional[list[str]] = None,
) -> ElementFinding:
    """One `ElementFinding` from one raw record, its ranked locators and any extra warnings."""
    box = raw.get("bbox")
    name = _trim(raw.get("name"), MAX_TEXT)
    return ElementFinding(
        element_id=element_id(index),
        index=index,
        tag=(raw.get("tag") or "").lower(),
        role=raw.get("role") or None,
        accessible_name=name,
        name_source=raw.get("name_source") or ("none" if not name else None),
        text=_trim(raw.get("text"), MAX_TEXT),
        attributes=dict(raw.get("attributes") or {}),
        label_text=_trim(raw.get("label_text"), MAX_LABEL_TEXT),
        nearby_text=_trim(raw.get("nearby_text"), MAX_NEARBY_TEXT),
        visible=bool(raw.get("visible", True)),
        hidden_reason=raw.get("hidden_reason") if not raw.get("visible", True) else None,
        enabled=bool(raw.get("enabled", True)),
        editable=bool(raw.get("editable", False)),
        bbox=BoundingBox(**box) if box else None,
        frame_url=frame_url,
        css_path=raw.get("css_path") or "",
        xpath=raw.get("xpath") or "",
        form_id=raw.get("form_id"),
        region=raw.get("region"),
        locators=list(locators or []),
        best_locator=best,
        warnings=warnings_for(raw, page_origin) + list(extra_warnings or []),
        has_click_handler=bool(raw.get("has_click_handler", False)),
    )


def compute_dom_hash(elements: list[ElementFinding]) -> str:
    """sha256 of a normalised outline of the captured elements.

    One line per element, in capture order, with what identifies it and its state: tag, role, name,
    every recorded attribute (sorted by name, so a class, a link target or a data-* value counts),
    CSS path, visible and enabled. Boxes are left out, so a different window size or font does not
    look like a new version of the page.
    """
    lines = []
    for element in elements:
        lines.append("|".join([
            element.tag,
            element.role or "",
            element.accessible_name or "",
            json.dumps(element.attributes, sort_keys=True, ensure_ascii=False),
            element.css_path,
            "visible" if element.visible else "hidden",
            "enabled" if element.enabled else "disabled",
        ]))
    outline = "\n".join(lines) + f"\ncount={len(elements)}"
    return hashlib.sha256(outline.encode("utf-8")).hexdigest()


def site_version(dom_hash: str) -> str:
    """The design's site_version: "dom:" + the first 12 characters of the hash."""
    return "dom:" + dom_hash[:12]
