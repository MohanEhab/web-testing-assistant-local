"""Recognize an explicit total requested for a test plan, independently of the workflow."""

from __future__ import annotations

import re

from wta.models import CasePlan

_WORDS = {word: n for n, word in enumerate(
    ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"), 1)}
_QUOTED = re.compile(r"""(?<!\w)(?:"[^"]*"|'[^']*'(?!\w)|“[^”]*”|‘[^’]*’|«[^»]*»|\x60[^\x60]*\x60)""")
_SIZE = re.compile(
    r"\b([1-9][0-9]{0,2}|" + "|".join(_WORDS) + r")\s+"
    r"(?:different\s+|distinct\s+)?(?:e-?mail\s+formats?\s+)?(?:test[ -]cases?|cases?|tests?)\b")
# Match an affirmative instruction, not a number mentioned in a label, range or prohibition.
_REQUEST = re.compile(
    r"(?:^\s*|[.!;,:]\s+|\n[ \t]*|\b(?:and|then)\s+)"
    r"(?:(?:can|could|would)\s+you\s+)?(?:please\s+)?"
    r"(?:do|list|test|make(?:\s+it)?|generate|create|write|provide|give(?:\s+me)?|suggest|design|"
    r"propose|prepare|use|keep|include|i\s+(?:want|need)|(?:change|reduce|increase)(?:\s+it|\s+the plan)?\s+to)"
    r"\s+(?:exactly\s+|only\s+)?$")
_BARE = re.compile(r"\s*(?:exactly\s+|only\s+)?")
_NOT_TOTAL = re.compile(r"\s+(?:per|for\s+(?:each|every)|each\s+(?:for|on)|or|at\s+(?:least|most))\b")


def _explicit_total(instruction: str) -> int | None:
    text = _QUOTED.sub(" ", instruction).casefold()
    sizes = list(_SIZE.finditer(text))
    if len(sizes) != 1:
        return None
    size = sizes[0]
    prefix = text[:size.start()]
    if not (_BARE.fullmatch(prefix) or _REQUEST.search(prefix)):
        return None
    if re.search(r"\bfor\s+(?:each|every)\b[^.!;\n]*$", prefix) or _NOT_TOTAL.match(text, size.end()):
        return None
    return int(_WORDS.get(size[1], size[1]))


def requested_case_count(goal: str) -> int | None:
    """Only the original request and explicit whole-plan edits can set the suite size."""
    original, *history = goal.split("\n\n")
    requested = _explicit_total(original)
    for entry in history:
        if entry.startswith("Change request (all)\n"):
            requested = _explicit_total(entry.partition("\n")[2]) or requested
    return requested


def case_count_note(plan: CasePlan) -> str:
    """Recompute from this version, so struck cases cannot satisfy the request."""
    requested = requested_case_count(plan.goal)
    actual = sum(case.status == "active" for case in plan.cases)
    if requested is not None and requested != actual:
        noun = "case" if requested == 1 else "cases"
        active = "case" if actual == 1 else "cases"
        return f"You requested {requested} {noun}. This plan has {actual} active {active}."
    return ""
