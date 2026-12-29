"""The privacy filter: what of an element may leave this machine.

Only the selected elements' observed data, the page URL and title, and the tester's goal are sent.
Never an input's value, nothing from a password field, and no attribute whose name contains token,
csrf, nonce, session or key. Pages from origins outside `send_pages_from` are not sent at all
(by default only pages served on this machine, http://127.0.0.1 or http://localhost on any port).
"""

from __future__ import annotations

import os
import re
import unicodedata
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from wta.llm.settings import CONFIG_ENV
from wta.models import ElementFinding, Inspection, Locator

# An attribute (or URL query parameter) whose name contains one of these is never sent.
SENSITIVE_NAME_PARTS = ("token", "csrf", "nonce", "session", "key")

# Inputs of these types are buttons: their value is the caption the user sees, not typed data.
BUTTON_INPUT_TYPES = frozenset({"submit", "button", "reset", "image"})

# Attributes that hold a URL; their query string is filtered like the page URL.
URL_ATTRIBUTES = frozenset({"href", "src", "action", "formaction"})

DEFAULT_PORTS = {"http": 80, "https": 443}

# The attribute names inside a CSS or XPath selector, for example [data-session-id='x'] or [@name='q'].
_SELECTOR_ATTRIBUTE = re.compile(r"\[\s*@?([A-Za-z_:][-A-Za-z0-9_:.]*)")


def is_sensitive_name(name: str) -> bool:
    """True for names such as csrf_token, data-session-id or api_key."""
    lowered = name.lower()
    return any(part in lowered for part in SENSITIVE_NAME_PARTS)


def input_type(element: ElementFinding) -> str:
    return element.attributes.get("type", "").strip().lower()


def is_password_field(element: ElementFinding) -> bool:
    return element.tag.lower() == "input" and input_type(element) == "password"


def holds_typed_value(element: ElementFinding) -> bool:
    """True for a field a user types into: a textarea, or an input that is not a button."""
    tag = element.tag.lower()
    if tag == "textarea":
        return True
    return tag == "input" and input_type(element) not in BUTTON_INPUT_TYPES


def safe_text(element: ElementFinding) -> Optional[str]:
    """The element's visible text, except for a typed field, where the text is its value."""
    return None if holds_typed_value(element) else element.text


def private_text_key(value: str) -> str:
    """Canonical text comparison for a private value repeated in another observation."""
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def captured_private_values(inspection: Inspection) -> frozenset[str]:
    """Private values can be copied into public labels, including on unselected controls."""
    values = set()
    urls = [inspection.url, inspection.final_url]
    for element in inspection.elements:
        if holds_typed_value(element):
            values.update((element.text, element.attributes.get("value")))
            if element.name_source == "value":
                values.add(element.accessible_name)
        urls.append(element.frame_url)
        for name, value in element.attributes.items():
            if is_sensitive_name(name):
                values.add(value)
            elif name.lower() in URL_ATTRIBUTES:
                urls.append(value)
    for url in urls:
        if url:
            query = url.partition("?")[2].partition("#")[0]
            values.update(value for name, value in parse_qsl(query) if is_sensitive_name(name))
            if "@" in url:
                try:
                    parts = urlsplit(url)
                except ValueError:
                    continue
                values.update((parts.username, parts.password))
    return frozenset(private_text_key(value) for value in values if value and value.strip())


def safe_accessible_name(element: ElementFinding) -> Optional[str]:
    """The accessible name, unless it was taken from a value the user typed."""
    if element.name_source == "value" and holds_typed_value(element):
        return None
    return element.accessible_name


def safe_url(url: str) -> str:
    """The URL without a password, a fragment or any query parameter with a sensitive name."""
    if not url:
        return url
    parts = urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port else host
    query = urlencode(
        [(name, value) for name, value in parse_qsl(parts.query, keep_blank_values=True) if not is_sensitive_name(name)]
    )
    return urlunsplit((parts.scheme, netloc, parts.path, query, ""))


def safe_attributes(element: ElementFinding) -> dict[str, str]:
    """Every attribute except `value` and those with a sensitive name; URL attributes filtered."""
    kept: dict[str, str] = {}
    for name, value in element.attributes.items():
        if name.lower() == "value" or is_sensitive_name(name):
            continue
        if name.lower() in URL_ATTRIBUTES and "?" in value:
            value = safe_url(value)
        kept[name] = value
    return kept


def safe_locators(element: ElementFinding) -> list[Locator]:
    """The element's locators, minus any that would carry a value or a sensitive attribute.

    A locator such as page.locator("[data-session-id='abc']") would send the attribute the filter
    just removed, and one that contains the field's value would send the value.
    """
    secrets = [element.attributes.get("value", "")]
    if holds_typed_value(element):
        secrets.append(element.text or "")
    secrets = [secret for secret in secrets if secret.strip()]

    kept: list[Locator] = []
    for locator in element.locators:
        names = _SELECTOR_ATTRIBUTE.findall(locator.expression)
        if any(name.lower() == "value" or is_sensitive_name(name) for name in names):
            continue
        if any(secret in locator.expression for secret in secrets):
            continue
        kept.append(locator)
    return kept


def _scheme_host_port(url: str) -> tuple[str, str, Optional[int]]:
    """The scheme and host in lower case, and the port (the scheme's default port when none is written)."""
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if ":" in host:  # an IPv6 address needs its brackets back
        host = f"[{host}]"
    return scheme, host, parts.port or DEFAULT_PORTS.get(scheme)


def page_origin(url: str) -> str:
    """The origin of a URL as "scheme://host:port"; a default port (80, 443) is left out."""
    scheme, host, port = _scheme_host_port(url)
    if port is None or port == DEFAULT_PORTS.get(scheme):
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def origin_matches(url: str, allowed: str) -> bool:
    """True when the URL's origin matches one `send_pages_from` entry.

    An entry ending in ":*" (for example "http://127.0.0.1:*") matches that scheme and host on any
    port; this is how the graders' own site, served locally on a port nobody knows yet, is allowed.
    Any other entry must match exactly (scheme, host and port).
    """
    scheme, host, port = _scheme_host_port(url)
    entry = allowed.strip()
    if entry.endswith(":*"):
        allowed_scheme, allowed_host, _ = _scheme_host_port(entry[:-2])
        return (scheme, host) == (allowed_scheme, allowed_host)
    return (scheme, host, port) == _scheme_host_port(entry)


def origin_allowed(url: str, allowed_origins: list[str]) -> bool:
    """True when the page's origin matches one of the entries allowed to be sent."""
    return any(origin_matches(url, entry) for entry in allowed_origins)


def display_origins(allowed_origins: list[str]) -> list[str]:
    """Describe the same whole origins as origin_matches, without displaying raw configuration."""
    origins = []
    for value in allowed_origins:
        entry = value.strip()
        wildcard = entry.endswith(":*")
        try:
            scheme, host, port = _scheme_host_port(entry[:-2] if wildcard else entry)
        except ValueError:
            continue
        if scheme not in DEFAULT_PORTS or not re.fullmatch(r"[a-z0-9._-]+|\[[0-9a-f:.]+\]", host):
            continue
        suffix = ":*" if wildcard else "" if port == DEFAULT_PORTS[scheme] else f":{port}"
        origin = f"{scheme}://{host}{suffix}"
        if origin not in origins:
            origins.append(origin)
    return origins


def blocked_origin_message(url: str, *, then: str = "ask the model again") -> str:
    """Explain how to update the active configuration without displaying private filesystem paths.

    `then` is what the tester does after saving the file. The settings are read again at every model
    call, so the message says no restart is needed.
    """
    origin = page_origin(url)
    config = (f"the file selected by {CONFIG_ENV}"
              if os.environ.get(CONFIG_ENV, "").strip() else "config/model-client.json")
    return (
        f"Pages from {origin} are not sent to the model. Only if you have permission to share this page, "
        f'open {config} and add the line "{origin}" to the "send_pages_from" list as its last entry. '
        f"Use a comma after the previous entry if there is one. Save the file and {then}. "
        "The app reads the file at every model call and needs no restart."
    )
