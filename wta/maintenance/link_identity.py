"""Independent name and href evidence for an otherwise ambiguous native-link proposal."""
from __future__ import annotations

import re
from decimal import Decimal
from urllib.parse import urljoin, urlsplit

from wta.maintenance.candidates import AMBIGUITY_MARGIN
from wta.models import ElementFinding, Inspection, RepairCandidate


_NAVIGATION_FIELDS = {"category", "filter", "lang", "limit", "locale", "mode", "offset", "order",
                      "page", "page_size", "scope", "section", "sort", "status", "tab", "type", "view"}


def _navigation_query(query: str) -> bool:
    """Only use simple view selectors as identity evidence. Unknown and repeated keys need review."""
    seen = set()
    for pair in query.split("&"):
        key, _, value = pair.partition("=")
        if key not in _NAVIGATION_FIELDS or key in seen or not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", value):
            return False
        seen.add(key)
    return True


def native_link(link: ElementFinding) -> bool:
    return link.tag.lower() == "a" and link.role in ("link", None)


def _name(link: ElementFinding) -> str:
    return " ".join((link.accessible_name or "").split()).casefold()


def _destination(inspection: Inspection, link: ElementFinding) -> str | None:
    """Only corroborate simple, observed same-origin routes. Keep path case and trailing slash."""
    href = link.attributes.get("href", "")
    if not re.fullmatch(r"[A-Za-z0-9._~:/?&=#-]+", href) or href.startswith("//"):
        return None
    try:
        raw = urlsplit(href)
        if raw.scheme and not raw.hostname:
            return None
        if "?" in href.partition("#")[0] and not _navigation_query(raw.query):
            return None
        if "#" in href and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", raw.fragment):
            return None
        top = urlsplit(inspection.final_url or inspection.url)
        document = urlsplit(link.frame_url) if link.frame_url else top
        target = urlsplit(urljoin(document.geturl(), href))
        if (document.scheme not in ("http", "https") or not document.hostname
                or document.username is not None or target.username is not None
                or (target.scheme, target.hostname, target.port) != (document.scheme, document.hostname, document.port)
                or (target.scheme, target.hostname, target.port) != (top.scheme, top.hostname, top.port)
                or not raw.path or "//" in raw.path or any(part in (".", "..") for part in raw.path.split("/"))):
            return None
    except ValueError:
        return None
    return target.geturl()


def _standard_click(link: ElementFinding) -> bool:
    return (native_link(link) and link.visible and link.enabled and not link.has_click_handler
            and "download" not in link.attributes and link.attributes.get("target", "").lower() in ("", "_self"))


def _unique(inspection: Inspection, chosen: ElementFinding, destination: str, durable_id: str) -> bool:
    for other in inspection.elements:
        if other.element_id == chosen.element_id:
            continue
        if durable_id and other.attributes.get("data-testid") == durable_id:
            return False
        if native_link(other):
            other_destination = _destination(inspection, other)
            if other_destination == destination:
                return False
            if _name(other) == _name(chosen) and not (durable_id and other_destination):
                return False
    return True


def corroborated_link(old: ElementFinding, base: Inspection, new: Inspection, ranked: list[RepairCandidate]) -> bool:
    """Corroborate only a single or strictly leading eligible link.

    The caller supplies the existing score order. No new candidate can overtake another, and
    neither a tied score nor a matching href alone settles a choice.
    """
    if not ranked or not _standard_click(old) or not _name(old) or (len(ranked) > 1 and ranked[0].score <= ranked[1].score):
        return False
    elements = {item.element_id: item for item in new.elements}
    leader = elements[ranked[0].element_id]
    if not _standard_click(leader) or _name(leader) != _name(old):
        return False
    destination = _destination(base, old)
    if not destination or _destination(new, leader) != destination:
        return False
    old_id, new_id = old.attributes.get("data-testid", ""), leader.attributes.get("data-testid", "")
    if old_id and new_id and old_id != new_id:
        return False
    # A stable test ID and matching surrounding text distinguish repeated labels only when
    # the destinations differ and the ID itself is unique in each complete inspection.
    nearby = " ".join((old.nearby_text or "").split()).casefold()
    same_context = (old.region and old.region == leader.region and nearby
                    and nearby == " ".join((leader.nearby_text or "").split()).casefold())
    durable_id = old_id if old_id == new_id and same_context else ""
    if not _unique(base, old, destination, durable_id) or not _unique(new, leader, destination, durable_id):
        return False
    # Each close rival must itself be distinguishable by known link semantics. Other controls
    # and incomplete observations leave the original clarification in place.
    for candidate in ranked[1:]:
        if Decimal(str(ranked[0].score)) - Decimal(str(candidate.score)) >= Decimal(str(AMBIGUITY_MARGIN)):
            break
        rival = elements[candidate.element_id]
        if not _standard_click(rival) or not _name(rival) or _destination(new, rival) is None:
            return False
    return True
