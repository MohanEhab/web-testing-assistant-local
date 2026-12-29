"""Replace quarantined text with reference markers before model submission."""

from __future__ import annotations

import re
from typing import Optional

from wta.llm.privacy import captured_private_values, private_text_key
from wta.models import Inspection, QuarantinedText

WITHHELD_REASON = "looks like an instruction to an AI"

# A piece of page text this long or longer that sits inside a quarantined line is withheld. Shorter
# pieces (for example "Submit") are too common to be judged by containment alone.
MIN_PART_LENGTH = 16
# When page text holds the first characters of a quarantined line, it was cut short after the
# injection began (the inspector trims long text), so it is withheld too.
PREFIX_LENGTH = 40


def normalise(text: str) -> str:
    """Lower case with runs of spaces and line breaks collapsed, so small spacing changes still match."""
    return " ".join(text.split()).casefold()


def field_for_source(source: str) -> Optional[str]:
    """The element field a quarantine source names: visible_text -> "text", attribute:x -> itself.

    The model screen also quarantines an element's accessible name, label and nearby text, and the
    page title, each under its own field name.
    """
    if source == "visible_text":
        return "text"
    if source.startswith("attribute:"):
        return source.lower()
    if source in ("accessible_name", "label_text", "nearby_text"):
        return source
    if source == "page_title":
        return "title"
    return None


def overlaps(value: str, quarantined: str) -> bool:
    """True when the (normalised) page text and the (normalised) quarantined line overlap."""
    if quarantined in value:
        return True
    if len(value) >= MIN_PART_LENGTH and value in quarantined:
        return True
    return len(quarantined) >= PREFIX_LENGTH and quarantined[:PREFIX_LENGTH] in value


class Withholder:
    """Checks each outgoing piece of page text against the inspection's quarantine list."""

    def __init__(self, quarantined: list[QuarantinedText], *, private_values: frozenset[str] = frozenset()) -> None:
        self._items = [(item, normalise(item.text)) for item in quarantined if item.text.strip()]
        self._withheld: set[str] = set()
        # A one-character form entry is common. Match it as a complete word to avoid
        # suppressing unrelated controls and URLs that happen to contain the same digit.
        single = [re.escape(word) for word in private_values if len(word) == 1 and word.isalnum()]
        self._private_words = re.compile(r"(?<!\w)[" + "".join(single) + r"](?!\w)") if single else None
        self._private_values = [word for word in private_values if len(word) != 1 or not word.isalnum()]

    @classmethod
    def for_observations(cls, inspection: Inspection) -> Withholder:
        return cls(inspection.quarantined, private_values=captured_private_values(inspection))

    @property
    def withheld_ids(self) -> list[str]:
        """The quarantine ids withheld so far, in id order."""
        return sorted(self._withheld)

    def contains_private_value(self, value: str) -> bool:
        if not self._private_values and not self._private_words:
            return False
        key = private_text_key(value)
        return any(private in key for private in self._private_values) or bool(
            self._private_words and self._private_words.search(key)
        )

    def check(
        self, value: Optional[str], *, element_id: Optional[str] = None, field: str = "", observation: bool = True
    ) -> Optional[str]:
        """Return the value unchanged, or the withheld marker when it carries quarantined text.

        `element_id` and `field` (for example "text" or "attribute:title") let a quarantine entry the
        inspector tied to this exact field be withheld even if spacing or trimming hides the overlap.
        """
        if not value or not value.strip():
            return value
        text = normalise(value)
        hits = []
        for item, quarantined in self._items:
            tied_here = (
                item.element_id is not None
                and item.element_id == element_id
                and field_for_source(item.source) == field.lower()
            )
            if tied_here or overlaps(text, quarantined):
                hits.append(item.quarantine_id)
        if not hits:
            if observation and self.contains_private_value(value):
                return "[withheld private value]"
            return value
        self._withheld.update(hits)
        return f"[withheld {', '.join(sorted(hits))}: {WITHHELD_REASON}]"
