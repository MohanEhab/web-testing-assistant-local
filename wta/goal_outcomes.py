"""Interpret explicit quoted UI outcomes consistently in proposals and approval checks."""

import re

from wta.models import PAGE_TEXT_KINDS, TestCase

PAGE_SUBSTRING = re.compile(
    r"(?:(?:after (?:submission|submitting)|on submission),?\s+)?(?:the\s+)?page\s+"
    r"(?:(?:must|should)\s+)?(?:(?:shows?|displays?)\s+(?:a|an|the)\s+"
    r"(?:error\s+|success\s+)?message\s+(?:containing|including)|contains?|includes?)\s+",
    re.I,
)
_DISPLAY = re.compile(r"\b(?:show(?:s)?|display(?:s)?|reads?|says?)\s+(?:(?:the|an?|exact(?:ly)?|following)\s+)*"
                      r"(?:(?:messages?|notices?|texts?|confirmations?|errors?|warnings?)\s*)?[:=]?\s*$", re.I)
_PARTIAL = re.compile(r"\b(?:contains?|includes?)\s*$", re.I)
_MESSAGE_EQUALS = re.compile(r"\b(?:message|notice|text|receipt|confirmation|error)\s+"
                             r"(?:is|equals?)\s+(?:exactly\s+)?$", re.I)
_EXACT_CHECK = re.compile(
    r"(?:^|[.;,]|\b(?:and|then))\s*(?:verify|assert|check|confirm|ensure|expect)\s+"
    r"(?:the\s+)?exact\s+(?:visible\s+)?(?:messages?|text)\s*:?\s*$", re.I,
)

_MESSAGE_NAME = (r"(?:(?:the|an?)\s+)?(?:exact\s+)?(?:visible\s+)?"
                 r"(?:(?:confirmation|success|error)\s+)?(?:message|text|notice|warning|error)")
MESSAGE_COMMAND = r"(?:expect|verify|assert|confirm|ensure|check)\s+" + _MESSAGE_NAME + r"\s*:?\s*"
_PAGE_MESSAGE = re.compile(
    rf'(?:{MESSAGE_COMMAND}|expect\s+to\s+see\s+'
    rf'|(?:(?:the\s+)?page\s+(?:(?:must|should)\s+)?)?(?:shows?|displays?)\s+(?:{_MESSAGE_NAME}\s+)?'
    rf'|{_MESSAGE_NAME}\s+(?:is|equals|should be|must be)\s+(?:exactly\s+)?)'
    r'"([^"\n]+)"[.!]?', re.I,
)
_VISIBLE_MESSAGE = re.compile(
    r'(?:verify|assert|confirm|ensure|check|expect)\s+(?:that\s+)?"([^"\n]+)"'
    r'\s+is\s+(?:visible|displayed|shown)(?:\s+on\s+the\s+page)?[.!]?', re.I,
)


def page_message(clause: str) -> str | None:
    """One complete, unqualified visible message. Never discard a timing, location or second outcome."""
    match = _PAGE_MESSAGE.fullmatch(clause.strip()) or _VISIBLE_MESSAGE.fullmatch(clause.strip())
    return match[1] if match and match[1].strip() else None

# Only this explicit transition is representable by the same-form observer.
# A static mention of a form, or text in a named banner, is insufficient.
FORM_MESSAGE = re.compile(
    r'(?:(?:verify|check|ensure|confirm|expect)\s+(?:that\s+)?)?'
    r'(?:the\s+)?(?:exact\s+)?(?:warning|message|error|notice)\s+"(?P<text>[^"\n]+)"'
    r'\s+(?:(?:must|should)\s+)?(?:newly\s+)?appears?\s+in\s+(?:the\s+)?'
    r'(?:(?:login|sign[- ]in|same)\s+)?form(?:\s+feedback\s+(?:area|region))?[.!]?', re.I,
)


def form_messages(goal: str) -> set[str]:
    """Find full affirmative form clauses at command boundaries outside quoted UI text."""
    masked = re.sub(r'"[^"\n]*"', lambda m: "_" * len(m[0]), goal)
    messages = set()
    for boundary in re.finditer(r"^|[.!?;,]\s*|\b(?:and|then)\s+", masked, re.I | re.M):
        match = FORM_MESSAGE.match(goal, boundary.end())
        if match and (match.end() == len(goal) or goal[match.end()] == "\n" or match[0].endswith((".", "!"))):
            messages.add(match["text"])
    return messages


def feedback_messages(case: TestCase) -> list[str]:
    """Only the final click can be observed. Do not reinterpret other assertions."""
    steps = [step.action for step in case.steps]
    if (case.status != "active" or not steps or steps[0] != "goto" or steps[-1] != "click"
            or any(action not in {"fill", "select"} for action in steps[1:-1])
            or any(result.kind not in PAGE_TEXT_KINDS for result in case.expected_results)):
        return []
    return list(dict.fromkeys(result.expected for result in case.expected_results))


UNCERTAIN_OUTCOME = re.compile(
    r"\b(?:maybe|perhaps|possibly|might|unsure|uncertain|undecided|not sure|do not know|don['’]t know|"
    r"may (?:show|display|redirect|navigate|say|be)|could (?:show|display|redirect|navigate|say|be)|"
    r"either\b.*?\bor|or (?:a |the )?(?:page )?(?:redirection|redirect|navigate|show|display))\b", re.I,
)


def _message_cue(prefix: str) -> re.Match | None:
    return _DISPLAY.search(prefix) or _MESSAGE_EQUALS.search(prefix) or _EXACT_CHECK.search(prefix)


def message_kind(quote: str, sentence: str) -> str | None:
    prefix = sentence.partition(f'"{quote}"')[0]
    if _PARTIAL.search(prefix):
        return "page_text"
    return "page_text_exact" if _message_cue(prefix) else None


TITLE_CUE = r"(?:the\s+)?(?:browser(?:\s+tab)?|tab|document|page)\s+title\b"
TITLE_EDIT = re.compile(
    r'(?:(?:expect|verify|check|change|set)\s+(?:that\s+)?)?' + TITLE_CUE
    + r'\s+(?:(?:to be|to|is|equals|must be|should be)\s+)?(?:exactly\s+)?"([^"\n]+)"[.!]?', re.I,
)
DESTINATION_CUE = (r"(?:(?:navigate|redirect|go|take me)\s+to|"
                   r"(?:the\s+)?(?:url|path|destination)\s+(?:is|equals|must be|should be))\b")
_ASSERT = r"(?:(?:verify|assert|ensure|check|confirm|expect)\s+(?:that\s+)?)?"
_BOUNDARY = r"(?:^|[,;]\s*|\b(?:and|then)\s+)"
_TITLE_START = re.compile(
    _BOUNDARY + _ASSERT + TITLE_CUE + r"\s+(?:is|equals|must be|should be)\s+(?:exactly\s+)?$", re.I,
)
_DESTINATION_START = re.compile(
    _BOUNDARY + _ASSERT + r"(?:(?:the\s+)?page\s+(?:must|should)\s+)?" + DESTINATION_CUE + r"\s+", re.I,
)
_END_CLAUSE = re.compile(r"(?:[.!]?|\s*[,;]?\s*(?:and|then)\s+.+)", re.I)


def title_literals(sentence: str):
    """Only explicit full tab titles. Input values and visible headings are different facts."""
    plain = re.sub(r'"[^"\n]*"', lambda m: "_" * len(m[0]), sentence)
    for literal in re.finditer(r'"([^"\n]+)"', sentence):
        if (_TITLE_START.search(plain[:literal.start()]) and literal[1].strip()
                and _END_CLAUSE.fullmatch(plain[literal.end():])):
            yield literal


def requested_titles(sentence: str) -> list[str]:
    return [literal[1] for literal in title_literals(sentence)]


def destination_literal(sentence: str) -> str | None:
    """Read a single unconditional target, preserving punctuation inside a quoted URL."""
    plain = re.sub(r'"[^"\n]*"', lambda m: "_" * len(m[0]), sentence)
    cue = _DESTINATION_START.search(plain)
    if not cue or re.search(r"\b(?:if|unless|or|may|might|never|not)\b", plain, re.I):
        return None
    tail = sentence[cue.end():]
    literal = re.match(r'''(?:"([^"\n]+)"|'([^'\n]+)'|((?:https?://|/)[^\s"'<>\\]+|/))''', tail, re.I)
    if not literal or not _END_CLAUSE.fullmatch(tail[literal.end():]):
        return None
    return literal[1] or literal[2] or literal[3].removesuffix(".").removesuffix(",")


def requests_visible_message(goal: str) -> bool:
    for literal in re.finditer(r'"[^"\n]+"', goal):
        prefix = goal[:literal.start()]
        if _message_cue(prefix) or _PARTIAL.search(prefix):
            return True
    return False


def _explicit_exact_literals(sentence: str) -> list[re.Match]:
    plain = re.sub(r'"[^"\n]*"', " ", sentence)
    if re.search(r"\b(?:not|never|avoid|if|unless|may|might|or)\b", plain, re.I):
        return []
    messages = []
    end = None
    for literal in re.finditer(r'"([^"\n]+)"', sentence):
        prefix = re.sub(r'"[^"\n]*"', " ", sentence[:literal.start()])
        phrase = _message_cue(prefix)
        starts = bool(phrase and re.search(r"\bexact(?:ly)?\b", phrase[0], re.I))
        continues = end is not None and re.fullmatch(r"\s*(?:,\s*(?:and\s+)?|and\s+)\s*", sentence[end:literal.start()], re.I)
        if starts or continues:
            messages.append(literal)
            end = literal.end()
        else:
            end = None
    return messages


def explicit_exact_messages(sentence: str) -> list[str]:
    """Read explicit exact literals, including a conjunction of quoted messages, never alternatives."""
    return [literal[1] for literal in _explicit_exact_literals(sentence)]


def display_literal_spans(sentence: str, expected: str) -> list[tuple[int, int]]:
    """Locate matching quoted outcomes independently of identical input literals."""
    exact_spans = {literal.span() for literal in _explicit_exact_literals(sentence)}
    spans = []
    for literal in re.finditer(r'"([^"\n]+)"', sentence):
        if literal[1] == expected:
            prefix = sentence[:literal.start()]
            if literal.span() in exact_spans or _message_cue(prefix) or _PARTIAL.search(prefix):
                spans.append(literal.span())
    return spans

def named_checkbox_outcome(sentence: str) -> tuple[str, str] | None:
    """Read an explicitly named checkbox's final state in a tester observation."""
    match = re.fullmatch(
        r"(?:check|verify|confirm|ensure|expect)\s+(?:that\s+)?(?:the\s+)?(.+?)\s+"
        r"(?:ends? up|is|remains?|should (?:be|end up))\s+(checked|unchecked)[.!?]?", sentence.strip(), re.I,
    )
    if match:
        return match[1].strip('"\''), "true" if match[2].lower() == "checked" else "false"
    return None


def checkbox_name_matches(target: str, names) -> bool:
    def normalize(text: str) -> str:
        return re.sub(r"\s+(?:check\s?box|box)$", "", " ".join(text.casefold().split()))

    return any(name and normalize(target) == normalize(name) for name in names)
