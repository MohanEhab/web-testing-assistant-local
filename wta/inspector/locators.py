"""Candidate locators for one element, their health score and their ranking.

The worker builds the candidates with `build_candidates`, counts how many elements each one matches on
the live page, turns each into a `Locator` with `make_locator`, and sorts them with `rank_locators`.

Every candidate carries two forms of the same locator:

- `expression`: the Playwright for Python code a generated test would use, for example
  `page.get_by_role("button", name="Sign in", exact=True)`;
- `selector`: the selector string `page.locator()` accepts for exactly the same element. For the
  get_by_* methods these are Playwright's own internal selectors (for example
  `internal:role=button[name="Sign in"s]`), built the same way Playwright builds them, so the match
  count of the selector is the match count of the expression.

All name and text locators use `exact=True`: a test should fail when a name changes, not quietly match
a longer one.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Optional

from wta.models import Locator, LocatorStrategy

# Ranking order when two locators have the same score, best first.
STRATEGY_ORDER: list[str] = [
    "test_id",
    "role",
    "label",
    "placeholder",
    "alt",
    "title",
    "text",
    "css_id",
    "css_attr",
    "css_path",
    "xpath",
]

STABILITY_SCORE = {"high": 100, "medium": 70, "low": 40}
NOT_UNIQUE_CAP = 20

# Tags and roles of form fields: a label, a placeholder or a name attribute makes sense for these.
FIELD_TAGS = {"input", "select", "textarea"}
FIELD_ROLES = {
    "textbox",
    "searchbox",
    "combobox",
    "listbox",
    "spinbutton",
    "slider",
    "checkbox",
    "radio",
    "switch",
}
# Input types that behave as buttons, not as fields.
BUTTON_INPUT_TYPES = {"button", "submit", "reset", "image"}
# Attributes that teams add on purpose for tests. They are as stable as a test id.
TEST_ATTRIBUTES = ["data-test", "data-qa", "data-cy", "data-test-id"]
# Longest visible text that is still offered as a text locator.
MAX_TEXT_LOCATOR = 100
# A text locator needs at least one letter or digit. Text made only of symbols ("?", "+", "...") is often
# drawn by an icon, so get_by_text finds the icon (an SVG text element) rather than the control.
MEANINGFUL_TEXT = re.compile(r"[^\W_]")

# Other data-* attributes (a product code, an order number) are page data rather than test hooks, so
# they are offered with medium stability, at most three per element and only when they are unique.
MAX_DATA_ATTRIBUTES = 3
MAX_DATA_VALUE = 80
DATA_ATTRIBUTE_NAME = re.compile(r"data-[a-z0-9_-]+")
# Data attributes that follow the state or the position of the element, or that a framework writes.
STATE_DATA_ATTRIBUTES = {
    "data-state", "data-active", "data-selected", "data-checked", "data-disabled", "data-expanded",
    "data-open", "data-focus", "data-focused", "data-focus-visible", "data-hover", "data-hovered",
    "data-highlighted", "data-pressed", "data-loading", "data-index", "data-position",
    "data-reactid", "data-reactroot",
}
STATE_DATA_SUFFIXES = ("-state", "-index")
# A value that looks generated: a colon (React's useId) or a run of eight or more hexadecimal
# characters that mixes digits and letters (a hash). Long plain numbers are kept: they are often
# product or order numbers.
GENERATED_DATA_VALUE = re.compile(r":|(?=[0-9a-f]*[0-9])(?=[0-9a-f]*[a-f])[0-9a-f]{8,}", re.IGNORECASE)


@dataclass(frozen=True)
class Candidate:
    """A locator before it has been counted on the page."""

    strategy: LocatorStrategy
    expression: str
    selector: str
    stability: str  # high, medium or low
    reason: str
    would_break_if: str
    # True for a candidate the worker keeps only when it matches this element alone.
    only_if_unique: bool = False


# ---------------------------------------------------------------------------------------------
# Quoting helpers
# ---------------------------------------------------------------------------------------------


def python_string(value: str) -> str:
    """A Python string literal for the value, in double quotes (a JSON string is a valid one)."""
    return json.dumps(value, ensure_ascii=False)


def attribute_value(value: str, exact: bool = True) -> str:
    """A value inside Playwright's internal selectors, escaped exactly as Playwright escapes it."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return '"' + escaped + '"' + ("s" if exact else "i")


def text_value(value: str, exact: bool = True) -> str:
    """A text value for internal:text and internal:label, as Playwright writes it (a JSON string)."""
    return json.dumps(value, ensure_ascii=False) + ("s" if exact else "i")


def css_string(value: str) -> str:
    """A CSS string: single quotes when the value has none, otherwise escaped double quotes."""
    if "'" not in value and "\\" not in value:
        return "'" + value + "'"
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def quote_for_sentence(value: str) -> str:
    """A short value in single quotes for a would_break_if sentence, shortened when very long."""
    if len(value) > 60:
        value = value[:57] + "..."
    return "'" + value + "'"


# ---------------------------------------------------------------------------------------------
# One builder per strategy
# ---------------------------------------------------------------------------------------------


def _role_parts(role: str, name: str, include_hidden: bool) -> tuple[str, str]:
    """The expression arguments and the selector of one get_by_role call."""
    arguments = python_string(role)
    selector = "internal:role=" + role
    if include_hidden:
        selector += "[include-hidden=true]"
    if name:
        arguments += ", name=" + python_string(name) + ", exact=True"
        selector += "[name=" + attribute_value(name) + "]"
    if include_hidden:
        arguments += ", include_hidden=True"
    return arguments, selector


def role_candidate(role: str, name: str, include_hidden: bool = False) -> Candidate:
    """get_by_role with the accessible name: the way a user (or a screen reader) finds the element."""
    arguments, selector = _role_parts(role, name, include_hidden)
    if re.fullmatch(r"[\ue000-\uf8ff]+", name):
        stability = "low"
        reason = "role named only by an icon font glyph"
        breaks = "would break if the icon font or the control's glyph changes"
    elif name:
        stability = "high"
        reason = "role and accessible name, the way a user finds it"
        breaks = (
            f"would break if the {role}'s accessible name {quote_for_sentence(name)} changes, "
            f"or it stops being a {role}"
        )
    else:
        stability = "low"
        reason = "role only; the element has no accessible name"
        breaks = f"would break if another {role} is added before it or it stops being a {role}"
    if include_hidden:
        reason += " (include_hidden=True, because the element is hidden at inspection time)"
    return Candidate("role", f"page.get_by_role({arguments})", selector, stability, reason, breaks)


def scoped_role_candidate(scope_role: str, scope_name: str, role: str, name: str) -> Candidate:
    """get_by_role inside a named landmark or container, for a name that repeats on the page."""
    scope_arguments, scope_selector = _role_parts(scope_role, scope_name, False)
    arguments, selector = _role_parts(role, name, False)
    scope_words = f"the {scope_role} {quote_for_sentence(scope_name)}" if scope_name else f"the {scope_role}"
    return Candidate(
        "role",
        f"page.get_by_role({scope_arguments}).get_by_role({arguments})",
        f"{scope_selector} >> {selector}",
        "medium",
        f"role and accessible name inside {scope_words}",
        (
            f"would break if the {role}'s accessible name {quote_for_sentence(name)} changes, "
            f"or {scope_words} around it is renamed or removed"
        ),
    )


def row_scoped_role_candidate(row_text: str, role: str, name: str) -> Candidate:
    """get_by_role inside the table row that contains `row_text`, for a name that repeats in every row."""
    arguments, selector = _role_parts(role, name, False)
    row = quote_for_sentence(row_text)
    return Candidate(
        "role",
        f'page.get_by_role("row").filter(has_text={python_string(row_text)}).get_by_role({arguments})',
        "internal:role=row >> internal:has-text=" + text_value(row_text, exact=False) + " >> " + selector,
        "medium",
        f"role and accessible name inside the table row that contains {row}",
        (
            f"would break if the {role}'s accessible name {quote_for_sentence(name)} changes, "
            f"or the row's text {row} changes or appears in another row"
        ),
    )


# How a would_break_if sentence names each kind of repeated card the worker looks for.
CARD_WORDS = {"article": "article", "li": "list item"}


def card_scoped_role_candidate(card_tag: str, card_text: str, role: str, name: str) -> Candidate:
    """get_by_role inside the repeated card (an article or a list item) that contains `card_text`, for a
    name that repeats in every card, such as the "Add to basket" button of each product in a grid."""
    arguments, selector = _role_parts(role, name, False)
    card = quote_for_sentence(card_text)
    word = CARD_WORDS.get(card_tag, card_tag)
    return Candidate(
        "role",
        f"page.locator({python_string(card_tag)}).filter(has_text={python_string(card_text)}).get_by_role({arguments})",
        card_tag + " >> internal:has-text=" + text_value(card_text, exact=False) + " >> " + selector,
        "medium",
        f"role and accessible name inside the {word} that contains {card}",
        (
            f"would break if the {role}'s accessible name {quote_for_sentence(name)} changes, "
            f"or the {word}'s text {card} changes or appears in another {word}"
        ),
    )


def test_id_candidate(test_id: str) -> Candidate:
    """get_by_test_id: an attribute added to the page only for tests."""
    return Candidate(
        "test_id",
        f"page.get_by_test_id({python_string(test_id)})",
        "internal:testid=[data-testid=" + attribute_value(test_id) + "]",
        "high",
        "data-testid, an attribute kept only for tests",
        f"would break if the data-testid {quote_for_sentence(test_id)} is removed or renamed",
    )


def label_candidate(label: str) -> Candidate:
    """get_by_label: the field's label (a <label>, aria-labelledby text or aria-label)."""
    return Candidate(
        "label",
        f"page.get_by_label({python_string(label)}, exact=True)",
        "internal:label=" + text_value(label),
        "high",
        "the field's label",
        f"would break if the label {quote_for_sentence(label)} is reworded or no longer tied to the field",
    )


def _attribute_getter(strategy: LocatorStrategy, method: str, attribute: str, value: str) -> Candidate:
    """get_by_placeholder, get_by_alt_text and get_by_title all match one attribute's text."""
    return Candidate(
        strategy,
        f"page.{method}({python_string(value)}, exact=True)",
        f"internal:attr=[{attribute}=" + attribute_value(value) + "]",
        "medium",
        f"the {attribute} text",
        f"would break if the {attribute} text {quote_for_sentence(value)} changes",
    )


def placeholder_candidate(placeholder: str) -> Candidate:
    return _attribute_getter("placeholder", "get_by_placeholder", "placeholder", placeholder)


def alt_candidate(alt: str) -> Candidate:
    return _attribute_getter("alt", "get_by_alt_text", "alt", alt)


def title_candidate(title: str) -> Candidate:
    return _attribute_getter("title", "get_by_title", "title", title)


def text_candidate(text: str) -> Candidate:
    """get_by_text: the visible text alone, which often repeats on a page."""
    return Candidate(
        "text",
        f"page.get_by_text({python_string(text)}, exact=True)",
        "internal:text=" + text_value(text),
        "medium",
        "the visible text",
        f"would break if the visible text {quote_for_sentence(text)} changes",
    )


def css_id_candidate(selector: str, id_value: str, generated: bool = False) -> Candidate:
    """The element's id attribute as a CSS selector."""
    if generated:
        stability, reason = "low", "the id attribute, which looks generated and may change on every build"
    else:
        stability, reason = "medium", "the id attribute"
    return Candidate(
        "css_id",
        f"page.locator({python_string(selector)})",
        selector,
        stability,
        reason,
        f"would break if the id {quote_for_sentence(id_value)} is renamed",
    )


def css_attr_candidate(selector: str, stability: str, reason: str, breaks: str) -> Candidate:
    """A CSS selector built from attributes such as name, type or a test attribute."""
    return Candidate("css_attr", f"page.locator({python_string(selector)})", selector, stability, reason, breaks)


def data_attribute_candidate(tag: str, attribute: str, value: str) -> Candidate:
    """A data-* attribute that is not a test attribute, with the tag in front (the same attribute
    often sits on the table row or card around the control as well)."""
    return Candidate(
        "css_attr",
        f"page.locator({python_string(f'{tag}[{attribute}={css_string(value)}]')})",
        f"{tag}[{attribute}={css_string(value)}]",
        "medium",
        f"the {attribute} attribute, page data the site's own code uses, not one kept for tests",
        f"would break if the {attribute} {quote_for_sentence(value)} is changed or removed, "
        f"or the element stops being a {tag or 'element of this kind'}",
        only_if_unique=True,
    )


def css_path_candidate(css_path: str) -> Candidate:
    """The element's position in the page structure, as a CSS path."""
    return Candidate(
        "css_path",
        f"page.locator({python_string(css_path)})",
        css_path,
        "low",
        "the position in the page structure",
        f"would break if the page structure along {quote_for_sentence(css_path)} changes, "
        "for example an element is added, removed or moved before it",
    )


def xpath_candidate(xpath: str) -> Candidate:
    """The element's absolute XPath: the most fragile locator, kept as a last resort."""
    selector = "xpath=" + xpath
    return Candidate(
        "xpath",
        f"page.locator({python_string(selector)})",
        selector,
        "low",
        "the absolute position in the document",
        "would break if any element is added, removed or moved on the path from the top of the page",
    )


# ---------------------------------------------------------------------------------------------
# All candidates for one captured element
# ---------------------------------------------------------------------------------------------


def is_field(raw: dict) -> bool:
    """True for a form field (something that takes a value), not a button or a link."""
    tag = (raw.get("tag") or "").lower()
    if tag == "input":
        return (raw.get("attributes") or {}).get("type", "text").lower() not in BUTTON_INPUT_TYPES
    return tag in FIELD_TAGS or raw.get("role") in FIELD_ROLES


def _is_identifier_data(attribute: str, value: str) -> bool:
    """True for a data-* attribute that may identify the element: not a test attribute, not one that
    follows state, position or the framework, and with a short value that does not look generated."""
    if attribute == "data-testid" or attribute in TEST_ATTRIBUTES or not DATA_ATTRIBUTE_NAME.fullmatch(attribute):
        return False
    if attribute in STATE_DATA_ATTRIBUTES or attribute.startswith("data-v-") or attribute.endswith(STATE_DATA_SUFFIXES):
        return False
    value = value.strip()
    return bool(value) and len(value) <= MAX_DATA_VALUE and not GENERATED_DATA_VALUE.search(value)


def _css_attr_candidates(raw: dict) -> list[Candidate]:
    """CSS selectors from attributes: a test attribute, another data-* attribute, the name attribute,
    or a form's submit button."""
    tag = (raw.get("tag") or "").lower()
    attributes = raw.get("attributes") or {}
    candidates: list[Candidate] = []

    for attribute in TEST_ATTRIBUTES:
        value = attributes.get(attribute)
        if value:
            candidates.append(css_attr_candidate(
                f"[{attribute}={css_string(value)}]",
                "high",
                f"the {attribute} attribute, kept only for tests",
                f"would break if the {attribute} {quote_for_sentence(value)} is removed or renamed",
            ))

    data = [(attribute, value) for attribute, value in attributes.items() if _is_identifier_data(attribute, value)]
    for attribute, value in data[:MAX_DATA_ATTRIBUTES]:
        candidates.append(data_attribute_candidate(tag, attribute, value))

    name = attributes.get("name")
    input_type = attributes.get("type", "").lower()
    if name and tag in {"input", "select", "textarea", "button"}:
        selector = f"{tag}[name={css_string(name)}]"
        breaks = f"would break if the name attribute {quote_for_sentence(name)} changes"
        if tag == "input" and input_type in {"radio", "checkbox"} and attributes.get("value"):
            selector += f"[value={css_string(attributes['value'])}]"
            breaks = (
                f"would break if the name {quote_for_sentence(name)} or the value "
                f"{quote_for_sentence(attributes['value'])} changes"
            )
        candidates.append(css_attr_candidate(selector, "medium", "the name attribute the form sends", breaks))

    # A test hook may be absent or redacted. Distinguish an email field next
    # to a name field from an identically labelled one on another form without
    # consulting private form values or guessing the withheld attribute.
    if (tag == "input" and input_type == "email" and raw.get("region") == "form"
            and not raw.get("test_id") and not any(attributes.get(key) for key in TEST_ATTRIBUTES)):
        selector = "form:has(input[type='text'], input:not([type])) input[type='email']"
        candidates.append(Candidate(
            "css_attr", f"page.locator({python_string(selector)})", selector, "medium",
            "the email field of a form that also has a plain text input",
            "would break if the form loses its text field or another form gains the same controls",
            only_if_unique=True,
        ))

    form_selector = raw.get("form_selector")
    if form_selector and input_type == "submit" and tag in {"button", "input"}:
        candidates.append(css_attr_candidate(
            f"{form_selector} {tag}[type='submit']",
            "medium",
            "the submit button of a form with an id",
            f"would break if the form's id {quote_for_sentence(form_selector.lstrip('#'))} is renamed "
            "or the form gets a second submit button",
        ))
    return candidates


def build_candidates(raw: dict) -> list[Candidate]:
    """Every candidate locator for one captured element, in strategy order, before counting.

    `raw` is one element record from capture.js. Locators scoped by a container (a table row, a
    landmark or a card) are added later by the worker, only when the plain role locator turns out not
    to be unique.
    """
    attributes = raw.get("attributes") or {}
    role = raw.get("role")
    name = raw.get("name") or ""
    name_source = raw.get("name_source")
    text = (raw.get("text") or "").strip()
    field = is_field(raw)
    candidates: list[Candidate] = []

    if raw.get("test_id"):
        candidates.append(test_id_candidate(raw["test_id"]))
    if role:
        candidates.append(role_candidate(role, name, include_hidden=bool(raw.get("a11y_hidden"))))
    if field and name and name_source in {"label", "aria-labelledby", "aria-label"}:
        candidates.append(label_candidate(name))
    if field and attributes.get("placeholder"):
        candidates.append(placeholder_candidate(attributes["placeholder"]))
    if attributes.get("alt"):
        candidates.append(alt_candidate(attributes["alt"]))
    if attributes.get("title"):
        candidates.append(title_candidate(attributes["title"]))
    if text and not field and len(text) <= MAX_TEXT_LOCATOR and MEANINGFUL_TEXT.search(text):
        candidates.append(text_candidate(text))
    if raw.get("id_selector"):
        candidates.append(css_id_candidate(raw["id_selector"], attributes.get("id", ""), bool(raw.get("id_generated"))))
    candidates.extend(_css_attr_candidates(raw))
    if raw.get("css_path"):
        candidates.append(css_path_candidate(raw["css_path"]))
    if raw.get("xpath"):
        candidates.append(xpath_candidate(raw["xpath"]))
    return candidates


def scoped_role_candidates(raw: dict) -> list[Candidate]:
    """Role locators chained inside the element's table row (found by the row's text), then inside
    each named container around it, then inside each repeated card around it (found by the card's
    text), nearest first."""
    role = raw.get("role")
    name = raw.get("name") or ""
    if not role or not name:
        return []
    candidates = [row_scoped_role_candidate(raw["row_text"], role, name)] if raw.get("row_text") else []
    candidates.extend(
        scoped_role_candidate(scope["role"], scope.get("name") or "", role, name)
        for scope in raw.get("scopes") or []
    )
    candidates.extend(
        card_scoped_role_candidate(card["tag"], card["text"], role, name) for card in raw.get("cards") or []
    )
    return candidates


# ---------------------------------------------------------------------------------------------
# Score, ranking and the best locator
# ---------------------------------------------------------------------------------------------


def score_locator(stability: str, match_count: int, hits_target: bool = True) -> int:
    """The health score: 100, 70 or 40 by stability; at most 20 when not unique; 0 when it misses."""
    if match_count == 0 or not hits_target:
        return 0
    score = STABILITY_SCORE[stability]
    if match_count > 1:
        score = min(score, NOT_UNIQUE_CAP)
    return score


def make_locator(candidate: Candidate, match_count: int, hits_target: bool) -> Locator:
    """A counted candidate as the shared `Locator` shape.

    `hits_target` says whether the element being inspected is among the matches: a locator that
    matches exactly one element, but a different one, is not unique for this element.
    """
    if match_count == 0:
        found = "matches no element on the page"
    elif not hits_target:
        found = f"matches {match_count} element{'s' if match_count != 1 else ''}, but not this one"
    elif match_count == 1:
        found = "matches only this element"
    else:
        found = f"matches {match_count} elements, so it is not unique"
    return Locator(
        strategy=candidate.strategy,
        expression=candidate.expression,
        selector=candidate.selector,
        match_count=match_count,
        unique=match_count == 1 and hits_target,
        stability=candidate.stability,
        reason=f"{candidate.reason}; {found}",
        score=score_locator(candidate.stability, match_count, hits_target),
        would_break_if=candidate.would_break_if,
    )


def rank_locators(locators: list[Locator]) -> list[Locator]:
    """Best first: the highest score, then the contract's strategy order (a stable sort keeps ties)."""
    return sorted(locators, key=lambda item: (-item.score, STRATEGY_ORDER.index(item.strategy)))


def pick_best(ranked: list[Locator]) -> Optional[Locator]:
    """The highest-ranked unique locator, or None when no locator matches this element alone."""
    for locator in ranked:
        if locator.unique:
            return locator
    return None
