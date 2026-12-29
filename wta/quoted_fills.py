"""Check literal inputs explicitly required by the tester without adding steps to their plan."""
import re

from wta.models import Inspection, TestCase

_LITERAL = re.compile(r"""(?<!\w)(?:"[^"\n]*"|'[^'\n]*'(?!\w)|“[^”\n]*”|‘[^’\n]*’)""")
_QUALIFIED = re.compile(
    r"\b(?:never|not|unless|if|when|or|may|might|can|could|would|optional(?:ly)?|instead|for example)\b|n['’]t\b|\?",
    re.I,
)
_START = re.compile(r"^(?:on (?:[\w-]+ ){0,5}[\w-]+,? )?(?:then )?(?:please )?(?=enter |type |fill )", re.I)
_ENTRY = re.compile(r"(?:(?:enter|type) )?\0 (?:as|into|in) (?:the )?([\w-]+(?: [\w-]+){0,5})", re.I)
_FILL = re.compile(r"fill (?:the )?([\w-]+(?: [\w-]+){0,5}) with \0", re.I)


def _requests(sentence: str):
    # Parse commands only outside quotes. Preserve the exact input, including
    # whitespace, punctuation, conjunctions and conditional words inside it.
    values = [match[0][1:-1] for match in _LITERAL.finditer(sentence)]
    if not values or "\0" in sentence:
        return
    plain = " ".join(_LITERAL.sub("\0", sentence).split()).rstrip(".!")
    start = _START.match(plain)
    if not start or _QUALIFIED.search(plain):
        return
    parts = re.split(r",? (?:and then |and |then )|, ", plain[start.end():], flags=re.I)
    for part, value in zip(parts, values):
        match = _ENTRY.fullmatch(part) or _FILL.fullmatch(part)
        if not match:
            break
        yield match[1], value


def _words(label: str) -> str:
    return " ".join(re.findall(r"\w+", label.casefold().replace("_", " ")))


def _targets(inspection: Inspection, field: str) -> set[str]:
    """Use observed names to distinguish a copy in the wrong input; never choose a control."""
    name = _words(field).removesuffix(" field")
    exact, related = set(), set()
    for element in inspection.elements:
        if element.tag not in {"input", "textarea"} and not element.editable:
            continue
        labels = (element.element_id, element.accessible_name, element.label_text,
                  element.attributes.get("placeholder"), element.attributes.get("name"))
        for label in filter(None, labels):
            observed = _words(label)
            if name == observed:
                exact.add(element.element_id)
            elif f" {name} " in f" {observed} ":
                related.add(element.element_id)
    return exact or related


def missing_fill_notes(sentences: list[str], cases: list[TestCase], inspection: Inspection) -> list[str]:
    """An expected value or a struck case cannot satisfy a requested input action."""
    fills = [(step.element_id, step.value) for case in cases for step in case.steps if step.action == "fill"]
    notes = []
    for sentence in sentences:
        for field, value in _requests(sentence):
            targets = _targets(inspection, field)
            if not any(actual == value and (not targets or eid in targets) for eid, actual in fills):
                notes.append(f'The plan is missing the requested fill for "{field}". Select the field in the '
                             'inspection and propose again, or edit an active case to fill it with the exact '
                             'quoted value from the goal.')
    return notes
