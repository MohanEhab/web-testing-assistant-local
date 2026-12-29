"""The grounding check for test-case plans.

A case plan is grounded when every active case refers only to what the inspection really observed and only to
what the tester really asked for. Struck cases are never checked. The rules:

1. Every element id in a step or an expected result is one the inspection observed (`unknown_ids`).
2. A plan from the model may use only the tester's selected ids (`unselected_ids`); a tester edit may use any
   observed id.
3. A step that acts on one element (every action except goto) needs an element with at least one observed
   locator that matched exactly one element (`not_unique`, as "c01.steps[2]", counted from zero). So does
   every element expected result except a count, whatever its basis or source ("c01.expected_results[1]").
4. An observed result from the page cites a property the element really has: its text, its value, visibility,
   enabled state or checked state. A text or contains_text result is compared with what a text check reads:
   the captured element text, or the captured value for a native button, reset or submit input.
   The inspection cannot establish the address after the steps.
   An observed result from the requirement quotes a sentence of the plan's goal, or a contiguous part of one
   at least 3 words long; when it is a text, contains_text or value result, its expected value also appears in
   the goal. A requirement URL must cite the exact path, optionally prefixed by the inspected origin.
   Competing destinations and explicit negative clauses require tester clarification.
5. A requirement-sourced text value appears in the cited requirement sentence. Quoted messages may contain
   sentence breaks of their own. A page_text result can also come from an assumption the tester confirmed: the
   inspector does not observe message regions (H item 1), so the page can never be its source.
6. A case whose expected results only restate its own steps is not meaningful (`not_meaningful`).
7. An assumption carries a yes-or-no question, and an observed result names its source.

Prose comparisons collapse white space and ignore case. URL comparisons keep case, query and fragment. Each problem becomes
one plain-English note that starts with the id of the case it concerns, for example "c01: Step 3 acts on e014, which has no unique
observed locator."; steps and expected results are counted from 1 in notes. The prefix lets a caller give each
case the notes of `ground_plan` that concern it; `reground_case` gives the same notes for one case.

The module is pure: it reads only the objects it is given, changes none of them and calls no model.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
import re
from typing import Optional
from urllib.parse import urlsplit

from wta.case_count import case_count_note
from wta.codeshape import asks_empty_results, blocked_submit_field, result_groups
from wta.quoted_fills import missing_fill_notes
from wta.email_plan_review import _QUOTED_LITERAL, email_coverage_notes, email_format_requirement
from wta.goal_actions import action_elements, bind_proposal, explicitly_ordered_workflow
from wta.goal_outcomes import (
    UNCERTAIN_OUTCOME, checkbox_name_matches, destination_literal, explicit_exact_messages, feedback_messages,
    form_messages, named_checkbox_outcome, page_message, requested_titles, requests_visible_message,
)
from wta.models import (
    PAGE_KINDS,
    PAGE_TEXT_KINDS,
    CasePlan,
    ElementFinding,
    ExpectedResult,
    Inspection,
    Locator,
    PlanGrounding,
    TestCase,
)

# A requirement quote that is only part of a goal sentence must be at least this many words long.
MIN_QUOTE_WORDS = 3

# Punctuation dropped from the start and end of each word when quotes are compared word by word, so a quote
# may leave out the quotation marks and the full stop of the sentence it cites.
_EDGE_PUNCTUATION = "\"'\u201c\u201d\u2018\u2019\xab\xbb\u2026\u2013\u2014.,;:!?()[]{}"
# A single line break can wrap a sentence. A blank line separates paragraphs.
_SENTENCE_BREAK = re.compile(r"""(?<=[.!?])["'\u2019\u201d)\]]*\s+|\r?\n[^\S\r\n]*\r?\n""")


# Closing quotes or brackets a question may end with after its question mark.
_CLOSING = "\"'\u201d\u2019)]"
# The words a yes-or-no question starts with, in English: the auxiliary and modal verbs.
_YES_NO_OPENERS = frozenset(
    "am is are was were be do does did have has had can could shall should will would may might must "
    "isn't aren't wasn't weren't don't doesn't didn't haven't hasn't hadn't can't couldn't shouldn't won't "
    "wouldn't mustn't".split()
)
_STATE_PAIRS = {
    "visible": ("visible", "hidden"),
    "hidden": ("visible", "hidden"),
    "enabled": ("enabled", "disabled"),
    "disabled": ("enabled", "disabled"),
}
# How a note words what a result of each text kind expects ({element} is its element id, {text} its value).
_CLAIMS = {
    "title": 'the exact browser title "{text}"',
    "page_text": 'the page text "{text}"',
    "page_text_exact": 'the exact page message "{text}"',
    "text": '{element} to have the text "{text}"',
    "contains_text": '{element} to contain "{text}"',
    "value": '{element} to have the value "{text}"',
}
# The kinds whose expected value is a text: from the requirement, that text must appear in the goal.
_TEXT_KINDS = frozenset(_CLAIMS)
NOT_MEANINGFUL = (
    "The expected results only restate the steps (such as a filled field holding the typed value, or an element "
    "the steps act on being visible); add a result about another element, the URL, page text or a state the "
    "steps do not set."
)


def _normalise(text: Optional[str]) -> str:
    """`text` with every run of white space made one space, trimmed, and in lower case."""
    return " ".join((text or "").split()).casefold()


def _shown(text: Optional[str]) -> str:
    """`text` as a note quotes it: white space collapsed, case kept."""
    return " ".join((text or "").split())


def _words(text: Optional[str]) -> list[str]:
    """The normalised words of `text`, without the punctuation at their edges."""
    words = (word.strip(_EDGE_PUNCTUATION) for word in _normalise(text).replace("\u2019", "'").split())
    return [word for word in words if word]


_URL_WRAPPERS = {"'": "'", '"': '"', "\u2018": "\u2019", "\u201c": "\u201d",
                 "(": ")", "[": "]", "<": ">", "`": "`"}
# The NUL marks the exact claimed URL. A recipient or other object can span any number of words.
_NEGATION = r"no|not|never|cannot|[a-z]+n['’]t"
_PROHIBITIVE_VERB = r"(?:avoid|forbid|prohibit|disallow|block|ban)"
_PROHIBITED_DIRECTIVE = re.compile(
    r"\b(?:not|never|cannot|[a-z]+n['’]t)\b|"
    rf"(?:^|[:,]|\b(?:must|should|shall|please|and))\s*(?:{_PROHIBITIVE_VERB}|no)\b", re.I,
)
# "Always avoid /archive" directly prohibits the URL wherever the verb appears in its clause.
_PROHIBITED_OBJECT = re.compile(
    rf"\b{_PROHIBITIVE_VERB}s?\s+(?:(?:the\s+)?(?:url|page|path|route|destination)\s+)?\0", re.I,
)
# In "must not then redirect", "then" modifies the prohibited action instead of starting a new one.
_NEGATED_THEN = re.compile(rf"\b({_NEGATION})\s+then\b", re.I)
# "but open" starts another action; "anyone but the team lead" stays in the same recipient phrase.
_ACTION_BREAK = re.compile(
    r";|\b(?:but(?:\s+instead)?|then)\s+(?=(?:open|visit|load|go|navigate|redirect|send|show|display|click)\b)", re.I,
)
_LEADING_CONDITION = re.compile(r"(?:^|,)\s*(?:if|when|unless)\b[^,;\0]*,", re.I)
# A displayed string is UI data. Its instructions do not govern navigation outside that string.
_UI_COPY = re.compile(
    r"""\b(?:message|text|label|notice|banner|click|tap|press|select)\s*:?\s*(?:the\s+)?"""
    r"""(?:"[^"]*"|'[^']*'|“[^”]*”|‘[^’]*’)""", re.I,
)
_PROHIBITED_PREDICATE = re.compile(
    r"\0(?:\s*,[^,;\0]+,\s*|\s+)"
    r"(?:(?:should|must|shall|will|would|can|could|may|might|is|are|was|be|remain|[a-z]+ly)\s+)*"
    rf"(?:{_NEGATION}|avoided|forbidden|prohibited|disallowed|blocked|banned)\b", re.I,
)


def _unwrap(text: str) -> str:
    """Remove one matching pair of quotes or brackets around a literal or a whole quotation."""
    if len(text) > 1 and _URL_WRAPPERS.get(text[0]) == text[-1]:
        return text[1:-1]
    return text


def destination_path(literal: str, site_url: str) -> str | None:
    """Keep the exact path, query and fragment only for a destination on the inspected site."""
    if "\\" in literal or re.search(r"[\x00-\x20\x7f]", literal):
        return None
    if literal.startswith("/"):
        return None if literal.startswith("//") else literal
    if not site_url or not re.match(r"https?://", literal, re.I):
        return None

    def origin(address: str) -> tuple[str, str, int] | None:
        parts = urlsplit(address)
        if (parts.scheme not in {"http", "https"} or not parts.hostname
                or parts.username is not None or parts.netloc.endswith(":")):
            return None
        default = 443 if parts.scheme == "https" else 80
        return parts.scheme, parts.hostname, parts.port if parts.port is not None else default

    try:
        target = origin(literal)
        if target is None or target != origin(site_url):
            return None
    except ValueError:
        return None
    # Slice the original token so even a trailing empty query or fragment stays significant.
    tail = re.sub(r"^https?://[^/?#]+", "", literal, flags=re.I)
    if tail.startswith("//"):
        return None
    return tail if tail.startswith("/") else "/" + tail


def _mark_destination(text: str, url: str, site_url: str) -> str:
    """Replace exact URL tokens before prose case folding, punctuation trimming and sentence splitting."""
    def mark(word: re.Match[str]) -> str:
        raw = word[0]
        # A closing delimiter makes all following prose punctuation unambiguous. For a bare
        # destination retain the existing convention of ignoring one final period or comma.
        wrapped = raw.rstrip(".,;:!?")
        if len(wrapped) > 1 and _URL_WRAPPERS.get(wrapped[0]) == wrapped[-1]:
            literal, suffix = wrapped[1:-1], raw[len(wrapped):]
        else:
            literal = raw[:-1] if raw.endswith((".", ",")) else raw
            suffix = raw[len(literal):]
        if destination_path(literal, site_url) == url:
            return "\0" + suffix
        if literal.startswith("/") or re.match(r"https?://", literal, re.I):
            # Mask the other URL but keep the sentence boundary in prose such as "Open /archive? Then ...".
            # A quoted literal ending in "?" or "!" has a closing delimiter after that character.
            if not suffix and raw.endswith(("?", "!")):
                suffix = raw[-1]
            return "\x01" + suffix
        # A literal NUL in free-form prose cannot impersonate the single generated marker.
        return raw.replace("\0", "\0\0")

    text = text.strip()
    # A quote can enclose the entire sentence. Keep separate quoted literals intact.
    if len(text.split()) > 1 and text[-1] not in text[1:-1]:
        text = _unwrap(text)
    return re.sub(r"\S+", mark, text)


def _contains_run(words: list[str], part: list[str]) -> bool:
    """True when `part` is a non-empty run of consecutive words of `words`."""
    size = len(part)
    return size > 0 and any(words[start : start + size] == part for start in range(len(words) - size + 1))


def _unsupported_destination(sentence: str) -> bool:
    """Look for an explicit prohibition in the instruction governing the claimed URL."""
    instructions = _UI_COPY.sub(" ", sentence)
    if "\x01" in sentence or "\0" not in instructions or _PROHIBITED_PREDICATE.search(instructions):
        return True
    instructions = _NEGATED_THEN.sub(r"\1", _LEADING_CONDITION.sub(",", instructions))
    for clause in _ACTION_BREAK.split(instructions):
        before_url = clause.rpartition("\0")[0]
        if _PROHIBITED_OBJECT.search(clause) or _PROHIBITED_DIRECTIVE.search(before_url):
            return True
    return False


def _quotes_goal(evidence: str, goal: str, *, url: str | None = None, site_url: str = "") -> bool:
    """True when `evidence` is a whole sentence of `goal`, or at least 3 consecutive words of one sentence."""
    if url is not None:
        evidence = _mark_destination(evidence, url, site_url)
        goal = _mark_destination(affirmed_outcome_requirements(goal), url, site_url)
        sentences = _SENTENCE_BREAK.split(goal)
    else:
        # Keep quotation boundaries in the evidence too. A bare copy of successive message
        # sentences does not cite the single requirement that asks the tester to display them.
        if len(requirement_sentences(evidence)) != 1:
            return False
        sentences = requirement_sentences(goal)
    quote = _words(evidence)
    if url is not None and "\0" not in quote:
        return False
    for sentence in sentences:
        if url is not None and _unsupported_destination(sentence):
            continue
        words = _words(sentence)
        if quote == words or (len(quote) >= MIN_QUOTE_WORDS and _contains_run(words, quote)):
            return True
    return False


def supports_destination(url: str, sentence: str, goal: str, *, site_url: str = "") -> bool:
    """Whether this goal cites an unambiguous, affirmative site-relative destination."""
    return _quotes_goal(sentence, goal, url=url, site_url=site_url)


def _required_redirects(goal: str, site_url: str) -> set[str]:
    """Recognize a standalone, unconditional navigation instruction outside quoted UI copy."""
    targets = set()
    for sentence in requirement_sentences(goal):
        plain = re.sub(r'"[^"\n]*"', " ", sentence)
        match = re.search(r"\b(?:navigate|redirect) to ((?:https?://|/)[^\s\"<>]*)", plain, re.I)
        literal = destination_literal(sentence) or (match[1].rstrip(".,") if match else None)
        if not literal or re.search(r"\b(?:or|if|unless|may|might)\b", plain, re.I):
            continue
        path = destination_path(literal, site_url)
        if path and supports_destination(path, sentence, goal, site_url=site_url):
            targets.add(path)
    return targets


def _appears_in(text: str, goal: str) -> bool:
    """True when `text` appears in `goal` as written there, not glued to a longer word."""
    needle = _normalise(text)
    return bool(needle) and re.search(rf"(?<!\w){re.escape(needle)}(?!\w)", _normalise(goal)) is not None


_NEXT_INSTRUCTION = re.compile(r"(?:then\s+)?(?:verify|check|assert|confirm|ensure)\s+", re.I)


def requirement_sentences(goal: str, *, split_after_quoted_text: bool = True) -> list[str]:
    """Separate requirements while keeping a quoted, multi-sentence UI message with its surrounding clause."""
    sentences = []
    for paragraph in re.split(r"\r?\n[^\S\r\n]*\r?\n", goal):
        # Mask only internal punctuation in quoted text. Positions still index the original goal, and
        # the terminal period in e.g. 'Display "Try again." Then open Help.' remains a sentence boundary.
        boundaries = _QUOTED_LITERAL.sub(lambda m: re.sub(r"[.!?](?=\s)", " ", m[0]), paragraph)
        start = 0
        for separator in _SENTENCE_BREAK.finditer(boundaries):
            # Punctuation belonging to quoted UI copy can precede a condition
            # on that same assertion, e.g. 'show "Saved." inside the card.'
            # Start a new instruction after a quoted full stop, but keep a list,
            # alternative or trailing qualification attached to its predicate.
            if (not split_after_quoted_text and separator[0][0] in _CLOSING
                    and not _NEXT_INSTRUCTION.match(boundaries, separator.end())):
                continue
            end = separator.start() + len(separator[0].rstrip())
            sentences.append(paragraph[start:end].strip())
            start = separator.end()
        sentences.append(paragraph[start:].strip())
    return [sentence for sentence in sentences if sentence]


_OUTCOME_BREAK = re.compile(r";\s*|\s+but\s+|,\s*(?=for (?:an? |the )?(?:in)?valid\b)", re.I)


def affirmed_outcome_requirements(goal: str) -> str:
    """Return citable outcome requirements, keeping a saved question distinct from the tester's answer."""
    paragraphs = []
    for index, paragraph in enumerate(re.split(r"\r?\n[^\S\r\n]*\r?\n", goal)):
        sentences = requirement_sentences(paragraph)
        if index and len(sentences) > 1 and sentences[0].endswith("?"):
            # A definite yes can adopt a single proposed outcome. An unknown answer cannot adopt it.
            yes = re.fullmatch(r"(?:yes|confirmed)[.!]?", " ".join(sentences[1:]), re.I)
            alternatives = re.search(r"\bor\b", _QUOTED_LITERAL.sub(" ", sentences[0]), re.I)
            if not yes or alternatives:
                sentences = sentences[1:]
        kept = []
        for sentence in sentences:
            plain = _QUOTED_LITERAL.sub(lambda m: " " * len(m[0]), sentence)
            plain = re.sub(r"(?<!\w)/\S*", lambda m: " " * len(m[0]), plain)
            if re.match(r"^Full\s+message:\s*", sentence, re.I) or not UNCERTAIN_OUTCOME.search(plain):
                kept.append(sentence)
                continue
            start = 0
            for separator in _OUTCOME_BREAK.finditer(plain):
                if not UNCERTAIN_OUTCOME.search(plain[start:separator.start()]):
                    kept.append(sentence[start:separator.start()])
                start = separator.end()
            if not UNCERTAIN_OUTCOME.search(plain[start:]) and not re.match(r"\s*or\b", plain[start:], re.I):
                kept.append(sentence[start:])
        paragraphs.append(" ".join(kept))
    return "\n\n".join(paragraphs)


def text_citation_sources(goal: str, text: str) -> list[str]:
    """Sentences supporting the literal, including explicitly introduced, contiguous full messages."""
    sources = []
    literal = _normalise(text)
    for paragraph in re.split(r"\r?\n[^\S\r\n]*\r?\n", affirmed_outcome_requirements(goal)):
        sentences = requirement_sentences(paragraph)
        for i, sentence in enumerate(sentences):
            if _appears_in(text, sentence):
                sources.append(sentence)
                continue
            label = re.match(r"^Full\s+message:\s*", sentence, re.I)
            if label:
                # Historical goals can introduce an unquoted full message. Accept only a literal
                # starting immediately after its label and spanning complete successive sentences.
                passage = _normalise(sentence[label.end():])
                for continuation in sentences[i + 1:]:
                    if not passage or not literal.startswith(passage + " "):
                        break
                    passage += " " + _normalise(continuation)
                    if passage == literal:
                        sources.append(sentence)
                        break
    return sources


def revision_text_citation(goal: str, expected: str, previous: str) -> str | None:
    """Retain a supported quotation, or choose a quotation from a unique supporting requirement."""
    sources = text_citation_sources(goal, expected)
    if any(_quotes_goal(previous, sentence) for sentence in sources):
        return previous
    if len(sources) == 1:
        # A valid quote is drawn from one sentence, even when the full literal spans several.
        return _SENTENCE_BREAK.split(sources[0], maxsplit=1)[0]
    return None


def _is_yes_no(question: str) -> bool:
    """True for a question the tester can answer with yes or no: it ends with a question mark, and it or one of
    its comma-separated parts starts with an auxiliary or modal verb ("Does ...?", "After these steps, should
    ...?")."""
    text = question.strip().rstrip(_CLOSING)
    firsts = {words[0] for words in map(_words, text.split(",")) if words}
    return text.endswith("?") and not firsts.isdisjoint(_YES_NO_OPENERS)


def _observed_locators(element: ElementFinding) -> list[Locator]:
    locators = list(element.locators)
    if element.best_locator is not None:
        locators.append(element.best_locator)
    return locators


def _has_unique_locator(element: ElementFinding) -> bool:
    """True when at least one observed locator of `element` matched exactly one element."""
    return any(locator.unique for locator in _observed_locators(element))


def _observed_text(element: ElementFinding) -> str:
    """Read the captured property that a Playwright text assertion checks."""
    if element.tag.lower() == "input" and element.attributes.get("type", "").lower() in {"submit", "reset", "button"}:
        return _normalise(element.attributes.get("value"))
    return _normalise(element.text)


def _quotes_native_email_requirement(result: ExpectedResult, element: ElementFinding | None, goal: str) -> bool:
    """Accept a verbatim example-list plus explicit native validity instruction, not arbitrary joined quotes."""
    if (result.kind != "field_validity" or element is None or element.tag != "input"
            or element.attributes.get("type") != "email" or not email_format_requirement(goal)
            or result.evidence not in goal):
        return False
    sentences = requirement_sentences(result.evidence)
    if len(sentences) != 2:
        return False
    examples, assertion = sentences
    return bool(
        re.match(r"(?:include|use|test|try)\s+", examples, re.I)
        and re.search(r"\b(?:valid|well[- ]formed)\s+examples?\b", examples, re.I)
        and re.search(r"\b(?:invalid|malformed)\s+examples?\b", examples, re.I)
        and re.fullmatch(r"(?:assert|check|verify|confirm)\s+(?:that\s+)?(?:the\s+)?"
                         r"(?:email(?: address)?\s+)?field\s+(?:is|should be)\s+"
                         r"(?:valid or invalid|invalid or valid)(?: as appropriate)?"
                         r"(?: for each (?:input|example|address))?"
                         # A distinct prohibition on asserting authentication is compatible
                         # with checking native format; do not discard other trailing clauses.
                         r"(?:;\s*do not assert (?:sign[- ]in|log[- ]?in) success)?[.!]?", assertion, re.I)
    )


_NEGATED_DISPLAY = re.compile(
    rf"\b(?:{_NEGATION}|avoid)\s+(?:(?:show|display|contain)(?:s|ing)?|includes?|says?|reads?|see|have)"
    r"(?:\s+(?:the|an?|exact|error|success|message|notice|text))*\s*:?\s*$", re.I,
)
_NEGATED_MESSAGE = re.compile(
    rf"^\s*(?:(?:should|must|will|shall|is|does)\s+)?(?:{_NEGATION})\s+"
    r"(?:appears?|shows?|display|(?:be\s+)?(?:shown|visible|displayed))\b", re.I,
)


def _disputed_message(result: ExpectedResult, goal: str) -> bool:
    """Do not turn a prohibited message or one side of an explicit choice into a required assertion."""
    # Keep a trailing 'or ...' attached even when the first message ends in punctuation.
    # Check the original instruction, since the cited fragment can omit 'not' or the alternative.
    for sentence in requirement_sentences(goal, split_after_quoted_text=False):
        if not _quotes_goal(result.evidence, sentence):
            continue
        for match in _QUOTED_LITERAL.finditer(sentence):
            if not _appears_in(result.expected, _unwrap(match[0])):
                continue
            before = sentence[:match.start()]
            after = sentence[match.end():]
            if (_NEGATED_DISPLAY.search(before) or _NEGATED_MESSAGE.match(after)
                    or re.search(r"\bor\s+(?:(?:show|display|say)\s+)?$", before, re.I)
                    or re.match(r"\s*,?\s*or\b", after, re.I)):
                return True
    return False


def _cites_quoted_outcome(result: ExpectedResult, goal: str, case: TestCase | None = None) -> bool:
    """Recover a complete outcome when a proposal quotes preceding actions or a list of UI messages."""
    if result.kind not in PAGE_TEXT_KINDS or not result.evidence:
        return False
    # Require whole contiguous sentences in one paragraph. A cropped excerpt could omit
    # a condition or prohibition, or borrow an assertion from another tester answer.
    evidence = requirement_sentences(result.evidence, split_after_quoted_text=False)
    if not evidence or result.evidence not in affirmed_outcome_requirements(goal) or not any(
        result.evidence in paragraph
        and _contains_run(requirement_sentences(paragraph, split_after_quoted_text=False), evidence)
        for paragraph in re.split(r"\r?\n[^\S\r\n]*\r?\n", goal)
    ):
        return False
    *actions, outcome = evidence
    for step in actions:
        plain = _QUOTED_LITERAL.sub(" ", step)
        # A search and its expected result are often quoted together. Only
        # accept the pair when the quoted query belongs to this case.
        search = re.fullmatch(
            r'(?:in (?:the )?(?:first|second|third|fourth|fifth|sixth|seventh|eighth) case,? )?'
            r'search (?:products? )?for "([^"\n]+)"(?: and click [\w -]+)?[.!]?', step, re.I)
        if search and case and not re.search(r"\b(?:if|unless|or|never|not|avoid)\b", plain, re.I):
            fills = [s.value for s in case.steps if s.action == "fill"]
            if fills != [search[1]] or (" and click " in plain.casefold() and case.steps[-1].action != "click"):
                return False
            continue
        if (not re.match(r"(?:enter|fill|click|press|select|choose|type|check|uncheck|open|submit)\b", plain, re.I)
                or re.search(r"\b(?:if|unless|or|never|not|avoid|expect|verify|show|display)\b", plain, re.I)):
            return False
    # A negative word inside the literal is part of the UI copy. Outside the literal,
    # accept only an affirmative display instruction and conjunctions of quoted strings.
    literals = [_unwrap(m[0]) for m in _QUOTED_LITERAL.finditer(outcome)]
    if result.expected not in literals or "\0" in outcome:
        return False
    return _affirmative_display_list(outcome)


def _affirmative_display_list(outcome: str) -> bool:
    """Recognize direct instructions, never alternatives, conditions or prohibitions."""
    if re.fullmatch(
        r"(?:verify|assert|expect|check|ensure|confirm)\s+(?:that\s+)?"
        r"\0(?:\s+(?:is\s+(?:visible|displayed|shown)|appears)(?:\s+on\s+(?:this|the(?:\s+same)?)\s+page)?"
        r"|(?:\s*,\s*\0)*\s*,?\s+and\s+\0(?:\s+are\s+(?:visible|shown|displayed))?)[.!]?",
        _QUOTED_LITERAL.sub(lambda _: "\0", outcome), re.I,
    ):
        return True
    return bool(re.fullmatch(
        r"(?:(?:verify|assert|check|ensure|confirm)\s+(?:that\s+)?)?"
        r"(?:(?:(?:the\s+)?page\s+(?:(?:must|should)\s+)?)?(?:shows?|displays?|contains?|includes?)"
        r"(?:\s+(?:both\s+)?(?:the\s+)?(?:error\s+|success\s+)?(?:messages?|text))?"
        r"|(?:both\s+|the\s+)?(?:error\s+|success\s+)?messages?\s+(?:is|are)\s+(?:visible|shown|displayed)(?:\s+at the end)?)"
        r"\s*:?\s*\0(?:\s*(?:,\s*(?:and\s+)?|and\s+)\0)*[.!]?",
        _QUOTED_LITERAL.sub(lambda _: "\0", outcome), re.I,
    ))


def _requested_messages(goal: str):
    for sentence in requirement_sentences(goal, split_after_quoted_text=False):
        if message := page_message(sentence):
            yield sentence, {message}
            continue
        messages = {_unwrap(m[0]) for m in _QUOTED_LITERAL.finditer(sentence)}
        if not messages or "\0" in sentence or not _affirmative_display_list(sentence):
            continue
        # "Check A" or "Check A and B" may be checkbox instructions.
        plain = _QUOTED_LITERAL.sub(" ", sentence)
        if re.fullmatch(r"check\s+(?:that\s+)?(?:,\s*)*(?:and\s*)?[.!]?", plain, re.I):
            continue
        yield sentence, messages


def _joint_messages(goal: str):
    return ((sentence, messages) for sentence, messages in _requested_messages(goal) if len(messages) > 1)


def _standalone_message_notes(goal: str, cases: list[TestCase]) -> list[str]:
    """Require a single unambiguously scoped literal, honoring explicitly struck cases."""
    messages = {message for _, group in _requested_messages(goal) if len(group) == 1 for message in group}
    if len(messages) != 1:
        # Separate outcomes may belong to independent cases. Without a reliable
        # case binding, leave their coverage to the tester's review.
        return []
    covered = {result.expected for case in cases for result in case.expected_results
               if result.kind in PAGE_TEXT_KINDS or result.kind in ("text", "contains_text")}
    return [f'Add a text assertion for the requested message "{_shown(message)}" before approval.'
            for message in messages - covered]


def _joint_message_notes(goal: str, active: list[TestCase]) -> list[str]:
    """Review coverage in the reverse direction, from one stated outcome to one case."""
    covered = [
        {result.expected for result in case.expected_results
         if result.kind in PAGE_TEXT_KINDS or result.kind in ("text", "contains_text")}
        for case in active
    ]
    notes = []
    for sentence, messages in _joint_messages(goal):
        if not any(messages <= results for results in covered):
            notes.append(f'Check all {len(messages)} requested messages in the same case. '
                         f'Edit the expected results or revise this instruction: {_shown(sentence)}')
    return notes


def _cites_reviewed_email_example(
    result: ExpectedResult, element: ElementFinding | None, case: TestCase, goal: str,
) -> bool:
    """Resolve a sample-only citation against the explicit native-email goal shown to the tester."""
    if (result.kind != "field_validity" or element is None or element.tag != "input"
            or element.attributes.get("type") != "email"
            or {"pattern", "minlength", "maxlength", "multiple"} & element.attributes.keys()):
        return False
    original = goal.split("\n\n", 1)[0]
    heading = f"Check native browser email format validity before submission on {element.element_id}."
    if not original.startswith(heading):
        return False
    fills = [step for step in case.steps if step.action == "fill" and step.element_id == element.element_id]
    if (len(fills) != 1 or not fills[0].value or _unwrap(result.evidence.strip()) != fills[0].value
            or any(step.action != "goto" for step in case.steps[:case.steps.index(fills[0])])
            or case.steps[-1] != fills[0]):
        return False
    declarations = {
        "well-formed": "valid",
        "malformed": "invalid",
    }
    states = set()
    for sentence in requirement_sentences(original):
        match = re.fullmatch(r"Fill and check native validity for each (well-formed|malformed) example: (.+)\.",
                             sentence)
        if match is None:
            continue
        try:
            values = json.loads(f"[{match[2]}]")
        except json.JSONDecodeError:
            return False
        if all(isinstance(value, str) for value in values) and fills[0].value in values:
            states.add(declarations[match[1]])
    return states == {result.expected}


def _claim(result: ExpectedResult) -> str:
    """What a text, contains_text, value or page_text result expects, in the words of a note."""
    return _CLAIMS[result.kind].format(element=result.element_id, text=_shown(result.expected))


def _add_once(items: list[str], value: str) -> None:
    if value not in items:
        items.append(value)


def _elements_by_id(inspection: Inspection) -> dict[str, ElementFinding]:
    """The elements the inspection observed, by their element id."""
    return {element.element_id: element for element in inspection.elements}


def _element_problem(result: ExpectedResult, element: ElementFinding) -> Optional[str]:
    """Why an observed result from the page does not match what the inspection observed of its element, or
    None when it matches."""
    kind, element_id, expected = result.kind, result.element_id, result.expected
    if kind in _STATE_PAIRS:
        shown_state, other_state = _STATE_PAIRS[kind]
        flag = element.visible if shown_state == "visible" else element.enabled
        seen = shown_state if flag else other_state
        if seen == kind:
            return None
        return f"says {element_id} is {kind}, but the inspection observed it {seen}."
    if kind == "checked":
        claimed = "checked" if expected == "true" else "unchecked"
        if element.checked is None:
            return f"says {element_id} is {claimed}, but the inspection observed no checked state on it."
        seen = "checked" if element.checked else "unchecked"
        if seen == claimed:
            return None
        return f"says {element_id} is {claimed}, but the inspection observed it {seen}."
    if kind == "field_validity":
        return "checks browser validity after input, which the initial inspection cannot observe; cite the requirement."
    if kind == "count":
        return (
            f"expects {element_id} to match {expected} elements, but a count is not a property the inspection "
            "observes for one element; quote the requirement or make it an assumption."
        )
    wanted = _normalise(expected)
    if kind == "text":
        if wanted == _observed_text(element):
            return None
        return f"expects {_claim(result)}, which is not its observed text."
    if kind == "contains_text":
        if wanted in _observed_text(element):
            return None
        return f"expects {_claim(result)}, which is not in its observed text."
    # The only element kind left is value.
    if wanted == _normalise(element.attributes.get("value")):
        return None
    return f"expects {_claim(result)}, which is not its observed value."


def _restates(result: ExpectedResult, acted: dict[str, set[str]], typed: dict[str, list[str]]) -> bool:
    """True when `result` only repeats what the case's steps did: an element the steps acted on is visible or
    enabled, a box the steps checked is checked (or unchecked, after uncheck), or a field holds, shows or
    contains what the steps typed into it or chose in it."""
    element_id = result.element_id
    if element_id is None or element_id not in acted:
        return False
    kind = result.kind
    if kind in ("visible", "enabled"):
        return True
    if kind == "checked":
        return ("check" if result.expected == "true" else "uncheck") in acted[element_id]
    wanted = _normalise(result.expected)
    values = typed.get(element_id, [])
    if kind in ("value", "text"):
        return wanted in values
    if kind == "contains_text":
        return any(wanted in value for value in values)
    # hidden, disabled and count are states the steps do not set directly.
    return False


_UNSELECTED = ", which was observed but not selected by the tester."
_SELECTION_NOTE = re.compile(r"c[0-9]+: (?:Step [0-9]+ acts on|Expected result [0-9]+ checks) (.+)" + re.escape(_UNSELECTED))
_OLD_ORDERED_ACTION_NOTE = ("The requested actions are missing or out of order. Review and edit the steps "
                            "to run the named controls in the requested order.")
_ORDERED_ACTION_NOTE = ("The requested actions are missing or out of order, or the draft adds extra actions. "
                        "Keep the full ordered sequence in one active case.")


class _CaseCheck:
    """Collects the findings for one active case."""

    def __init__(self, case: TestCase, elements: dict[str, ElementFinding], selected: Optional[frozenset[str]],
                 goal: str, site_url: str) -> None:
        self.site_url = site_url
        self.case = case
        self.elements = elements
        # None when any observed id may be used (a tester edit).
        self.selected = selected
        self.goal = goal
        self.notes: list[str] = []
        self.resolved_quote_notes: set[str] = set()
        self.unknown_ids: list[str] = []
        self.unselected_ids: list[str] = []
        self.not_unique: list[str] = []
        self.meaningful = True

    def note(self, text: str) -> None:
        self.notes.append(f"{self.case.case_id}: {text}")

    def observed_element(self, part: str, verb: str, element_id: str) -> Optional[ElementFinding]:
        """The observed element `element_id` names (rules 1 and 2), or None when it was never observed."""
        element = self.elements.get(element_id)
        if element is None:
            _add_once(self.unknown_ids, element_id)
            self.note(f"{part} {verb} {element_id}, which the inspection never observed.")
        elif self.selected is not None and element_id not in self.selected:
            _add_once(self.unselected_ids, element_id)
            self.note(f"{part} {verb} {element_id}{_UNSELECTED}")
        return element

    def check_steps(self) -> None:
        for index, step in enumerate(self.case.steps):
            if step.action == "goto" or step.element_id is None:
                continue
            part = f"Step {index + 1}"
            element = self.observed_element(part, "acts on", step.element_id)
            if element is not None and not _has_unique_locator(element):
                self.not_unique.append(f"{self.case.case_id}.steps[{index}]")
                self.note(f"{part} acts on {step.element_id}, which has no unique observed locator.")

    def check_results(self) -> None:
        for index, result in enumerate(self.case.expected_results):
            part = f"Expected result {index + 1}"
            element: Optional[ElementFinding] = None
            if result.element_id is not None:
                element = self.observed_element(part, "checks", result.element_id)
                # Rule 3 for results: a single-element assertion is strict, so every element result but a count
                # needs a unique locator, whatever its basis or source (the pre-run check refuses it otherwise).
                if element is not None and result.kind != "count" and not _has_unique_locator(element):
                    self.not_unique.append(f"{self.case.case_id}.expected_results[{index}]")
                    self.note(f"{part} checks {result.element_id}, which has no unique observed locator.")
                if result.kind == "field_validity" and element is not None:
                    if (element.tag not in {"input", "textarea", "select"} or not element.enabled
                            or element.tag != "select" and not element.editable):
                        self.note(f"{part} needs an enabled, editable form field with native browser constraints.")
                    elif not any(s.element_id == result.element_id and s.action in {"fill", "select"}
                                 for s in self.case.steps):
                        self.note(f"{part} must check the field after entering the test input.")
            if result.basis == "assumption":
                self.check_assumption(part, result)
            elif result.source is None:
                self.note(f'{part} is marked observed but names no source ("page" or "requirement").')
            elif result.source == "requirement":
                self.check_requirement(part, result)
            elif result.kind in PAGE_KINDS:
                self.check_page(part, result)
            elif element is not None:
                # Nothing is compared for an element the inspection never observed: rule 1 has noted it.
                problem = _element_problem(result, element)
                if problem is not None:
                    self.note(f"{part} {problem}")

    def check_assumption(self, part: str, result: ExpectedResult) -> None:
        question = result.question or ""
        if not question.strip():
            self.note(f"{part} is an assumption without a yes-or-no question for the tester.")
        elif not _is_yes_no(question):
            self.note(f'{part} asks "{_shown(question)}", which is not a yes-or-no question.')
        if result.kind in PAGE_TEXT_KINDS:
            if result.answer == "rejected":
                self.note(
                    f"{part} expects {_claim(result)} from an assumption the tester rejected; edit or strike the "
                    "case."
                )
            elif result.answer is None:
                self.note(f"{part} expects {_claim(result)} from an assumption the tester has not confirmed yet.")

    def _navigation_citation(self, result: ExpectedResult) -> bool:
        """Distinguish a clicked label such as Signup / Login from a possible visit to /."""
        evidence, goal = result.evidence, self.goal
        for step in self.case.steps:
            if step.action != "click" or step.element_id not in self.elements:
                continue
            element = self.elements[step.element_id]
            for label in (element.text, element.accessible_name):
                if not label or " / " not in label or len(label) > 120:
                    continue
                # Only protect the separator inside the exact observed name, and
                # only when it is the object of a click. Keep other paths intact.
                action = re.compile(r"\b(?:click|press|tap)\s+(?:the\s+)?" + re.escape(label)
                                    + r"(?=\s|[.,;:]|$)", re.I)
                evidence = action.sub(lambda m: m[0].replace(" / ", " ∕ "), evidence)
                goal = action.sub(lambda m: m[0].replace(" / ", " ∕ "), goal)
        return _quotes_goal(evidence, goal, url=result.expected, site_url=self.site_url)

    def check_requirement(self, part: str, result: ExpectedResult) -> None:
        if result.kind == "url":
            url_note = (
                f'{part} expects the URL "{result.expected}"; quote that exact destination from a goal '
                "sentence that calls for it as the sole destination, "
                "or make it an assumption the tester confirms."
            )
            if self._navigation_citation(result):
                self.resolved_quote_notes.add(f"{self.case.case_id}: {url_note}")
                return
        element = self.elements.get(result.element_id)
        quote_problem = None
        if not _words(result.evidence):
            quote_problem = f"{part} cites the requirement but quotes no sentence of the goal."
        elif ((not _quotes_goal(result.evidence, self.goal)
               and not _quotes_native_email_requirement(result, element, self.goal))
              or (result.kind in PAGE_TEXT_KINDS and _words(result.evidence) == _words(result.expected)
                  and any(_normalise(_unwrap(match[0])) == _normalise(result.expected)
                          for match in _QUOTED_LITERAL.finditer(self.goal)))):
            quote_problem = (
                f'{part} quotes "{_shown(result.evidence)}", which is not a sentence of the goal or a part of one '
                f"at least {MIN_QUOTE_WORDS} words long."
            )
        elif result.kind == "url":
            self.note(url_note)
        elif result.kind == "title":
            if not any(result.expected in requested_titles(sentence)
                       and _quotes_goal(result.evidence, sentence)
                       for sentence in requirement_sentences(affirmed_outcome_requirements(self.goal))):
                self.note(f"{part} must cite the exact browser title in the requirement, including case.")
        elif result.kind in _TEXT_KINDS and _appears_in(result.expected, self.goal):
            if result.kind in PAGE_TEXT_KINDS and _disputed_message(result, self.goal):
                self.note(f"{part} expects {_claim(result)}, but the requirement prohibits it or gives alternatives. "
                          "Clarify the required outcome before approving.")
            elif not any(_quotes_goal(result.evidence, sentence) and (
                    result.kind not in PAGE_TEXT_KINDS or not requested_titles(sentence)
                    or requests_visible_message(sentence))
                    for sentence in text_citation_sources(self.goal, result.expected)):
                self.note(f"{part} expects {_claim(result)}, which is absent from the cited requirement sentence. "
                          "Quote the requirement that specifies this value or ask the tester to confirm it.")
        if quote_problem:
            if (_cites_reviewed_email_example(result, element, self.case, self.goal)
                    or _cites_quoted_outcome(result, self.goal, self.case)
                    or result.evidence == _receipt_and_control(self.case, self.goal, self.elements)):
                self.resolved_quote_notes.add(f"{self.case.case_id}: {quote_problem}")
            else:
                self.note(quote_problem)
        # A text value must come from the requirement itself, not only sit next to a real quote of it.
        if result.kind in _TEXT_KINDS and not _appears_in(result.expected, self.goal):
            self.note(
                f"{part} expects {_claim(result)}, which does not appear in the goal; quote the requirement or make "
                "it an assumption the tester confirms."
            )

    def check_page(self, part: str, result: ExpectedResult) -> None:
        """The starting page cannot establish the result of a later action."""
        if result.kind == "title":
            self.note(f"{part} cites the initial page for the final browser title. Quote the requirement or "
                      "ask the tester to confirm the title.")
        elif result.kind in PAGE_TEXT_KINDS:
            self.note(
                f'{part} cites the page for the text "{_shown(result.expected)}", but the inspector does not '
                "observe message text; quote the requirement or make it an assumption."
            )
        else:
            # The inspection saw the page before any step, so it says nothing about the address the steps lead to.
            self.note(
                f"{part} checks the address after the steps, which the inspection cannot observe; quote the "
                "requirement or make it an assumption for the tester."
            )

    def check_meaning(self) -> None:
        acted: dict[str, set[str]] = {}
        typed: dict[str, list[str]] = {}
        for step in self.case.steps:
            if step.element_id is None:
                continue
            acted.setdefault(step.element_id, set()).add(step.action)
            if step.action in ("fill", "select"):
                typed.setdefault(step.element_id, []).append(_normalise(step.value))
        if all(_restates(result, acted, typed) and not self.requested_checkbox_transition(result)
               for result in self.case.expected_results):
            self.meaningful = False
            self.note(NOT_MEANINGFUL)

    def requested_checkbox_transition(self, result: ExpectedResult) -> bool:
        if result.kind != "checked" or result.source != "requirement" or result.basis != "observed":
            return False
        element = self.elements.get(result.element_id)
        if element is None or not (element.role == "checkbox" or element.attributes.get("type") == "checkbox"):
            return False
        names = (element.accessible_name, element.label_text, element.attributes.get("aria-label"))
        if not _quotes_goal(result.evidence, self.goal):
            return False
        state = named_checkbox_outcome(result.evidence)
        sequence = [s.action for s in self.case.steps if s.element_id == result.element_id]
        required = ["uncheck", "check"] if result.expected == "true" else ["check", "uncheck"]
        if state and state[1] == result.expected and checkbox_name_matches(state[0], names):
            return sequence[-2:] == required
        # Recognize a user-written sequence such as "check Remember me, then verify Remember me is checked".
        # This only accepts the exact named actions and explicit final-state requirement, never a model-invented check.
        clause = re.sub(r"^case [^:]{1,30}:\s*", "", result.evidence, flags=re.I)
        parts = re.split(r",?\s+then\s+", clause, flags=re.I)
        if len(parts) < 2:
            return False
        final_clause = parts[-1]
        before_click = re.fullmatch(r"(.+?)\s+before\s+clicking\s+(.+?)[.!?]?", final_clause.strip(), re.I)
        if before_click:
            # A final assertion can represent a pre-click state only when the case stops at that state.
            # Do not strip the qualifier if a later action (including the deferred click) could change it.
            if any(not (index == 0 and step.action == "goto")
                   and (step.element_id != result.element_id or step.action not in ("check", "uncheck"))
                   for index, step in enumerate(self.case.steps)):
                return False
            final_clause = before_click[1]
        state = named_checkbox_outcome(final_clause)
        if not state or state[1] != result.expected:
            return False
        if state[0].casefold() != "it" and not checkbox_name_matches(state[0], names):
            return False
        actions = []
        for part in parts[:-1]:
            action = re.fullmatch(r"(check|uncheck)\s+(?:the\s+)?(.+)", part.strip(), flags=re.I)
            if not action or not checkbox_name_matches(action[2], names):
                return False
            actions.append(action[1].lower())
        if sequence != actions:
            return False
        # A sole check/uncheck rehearses a transition only if the inspection recorded the opposite state.
        return actions == required or (actions == required[-1:] and element.checked is (result.expected != "true"))
    def run(self) -> _CaseCheck:
        self.check_steps()
        self.check_results()
        self.check_meaning()
        return self


def ground_plan(plan: CasePlan, inspection: Inspection, selected_ids: list[str], *, from_model: bool) -> PlanGrounding:
    """Check every active case of `plan` against `inspection` and the plan's goal.

    With `from_model` true the cases may use only `selected_ids`; a tester's plan may use any observed id.
    `valid` is true only when no active case has a note.
    """
    elements = _elements_by_id(inspection)
    selected = frozenset(selected_ids) if from_model else None
    grounding = PlanGrounding(valid=True)
    for case in plan.cases:
        if case.status != "active":
            continue
        check = _CaseCheck(case, elements, selected, plan.goal, inspection.url).run()
        grounding.notes.extend(check.notes)
        for element_id in check.unknown_ids:
            _add_once(grounding.unknown_ids, element_id)
        for element_id in check.unselected_ids:
            _add_once(grounding.unselected_ids, element_id)
        grounding.not_unique.extend(check.not_unique)
        if not check.meaningful:
            grounding.not_meaningful.append(case.case_id)
    grounding.valid = not grounding.notes
    return grounding


def case_notes(grounding: PlanGrounding, case_id: str) -> list[str]:
    """Return the notes belonging to this case in their original order."""
    prefix = f"{case_id}: "
    return [note for note in grounding.notes if note.startswith(prefix)]


def reground_case(case: TestCase, inspection: Inspection, *, goal: str, previous: TestCase | None = None) -> TestCase:
    """A copy of `case` whose `grounding_notes` are the notes of rules 1 and 3 to 7 for it alone.

    New tester choices may use any observed id. An unselected model reference still in the case keeps
    its warning from the previous saved version. Requirement quotes, URLs and text values are
    checked against the goal. Confirmed assumptions need no goal evidence.
    A struck case gets no notes.
    """
    notes: list[str] = []
    if case.status == "active":
        elements = _elements_by_id(inspection)
        # Only the saved notes record which model choices were outside its selection at proposal time.
        # Later tester selections can change. Locate those same IDs again after fields move or disappear.
        selected = None
        if previous is not None:
            blocked = {match[1] for note in previous.grounding_notes if (match := _SELECTION_NOTE.fullmatch(note))}
            selected = frozenset(elements.keys() - blocked)
        notes = _CaseCheck(case, elements, selected, goal, inspection.url).run().notes
    return case.model_copy(update={"grounding_notes": notes}, deep=True)


def _exact_result_citation(result: ExpectedResult, goal: str) -> str | None:
    """Require the same literal and an affirmative cited requirement, not an inferred outcome."""
    if result.kind not in ("page_text", "page_text_exact") or result.basis != "observed" or result.source != "requirement":
        return None
    candidates = [sentence for sentence in requirement_sentences(affirmed_outcome_requirements(goal))
                  if result.expected in explicit_exact_messages(sentence)]
    if any(_quotes_goal(result.evidence, sentence) for sentence in candidates):
        return result.evidence
    # Models sometimes copy adjacent complete sentences rather than one. Recover only a unique
    # exact requirement actually included in a verbatim contiguous excerpt of the original goal.
    contained = list(dict.fromkeys(sentence for sentence in candidates if sentence in result.evidence))
    if len(contained) == 1 and result.evidence in goal:
        return contained[0]
    return None


def _weak_explicit_message(result: ExpectedResult, goal: str) -> bool:
    return result.kind == "page_text" and _exact_result_citation(result, goal) is not None


def strengthen_explicit_messages(plan: CasePlan) -> int:
    """Normalize unambiguous exact requirements in a model proposal without adding claims."""
    changed = 0
    for case in plan.cases:
        if case.status != "active":
            continue
        for result in case.expected_results:
            citation = _exact_result_citation(result, plan.goal)
            if citation is not None and (result.kind == "page_text" or result.evidence != citation):
                result.kind = "page_text_exact"
                result.evidence = citation
                changed += 1
    return changed

def _menu_label(text: str | None) -> str:
    """A decorative icon font can prepend a private-use glyph to a menu label."""
    return re.sub(r"^[\ue000-\uf8ff]+\s*", "", _normalise(text))


@dataclass(frozen=True)
class _Confirmation:
    """One explicitly requested interaction and its two observable outcomes."""

    steps: tuple[tuple[str, str, str | None], ...]
    message: str
    target: str
    prefix: str
    sentence: str

    def covered_by(self, case: TestCase) -> bool:
        steps = case.steps[1:] if case.steps and case.steps[0].action == "goto" else case.steps
        return (case.status == "active"
                and tuple((s.action, s.element_id, s.value) for s in steps) == self.steps
                and any(r.kind in PAGE_TEXT_KINDS and r.expected == self.message for r in case.expected_results)
                and any(r.kind == "visible" and r.element_id == self.target for r in case.expected_results))


def _confirmation(goal: str, elements: dict[str, ElementFinding]) -> _Confirmation | None:
    """Read requirements independently of the proposed actions, checks and citations."""
    original = goal.partition("\n\nChange request (")[0]
    if "\n" in original or '"' not in original or "visible" not in original.lower():
        return None
    sentences = requirement_sentences(original, split_after_quoted_text=False)
    steps = []
    index = 0

    def unique(label):
        matches = [e for e in elements.values()
                   if _menu_label(e.accessible_name or e.text or e.attributes.get("id")) == _normalise(label)]
        if len(matches) == 1 and _has_unique_locator(matches[0]):
            return matches[0]
        return None

    for clause in sentences:
        fill = re.fullmatch(r'(?:set|fill) (?:the )?([^"]+?) (?:to|with) "([^"]+)"[.!]?', clause, re.I)
        if not fill:
            break
        field = unique(fill[1])
        if not field:
            return None
        steps.append(("fill", field.element_id, fill[2]))
        index += 1
    if len(sentences) < index + 2:
        return None
    instruction, outcome, *tail = sentences[index:]
    click = re.fullmatch(r"click (?:the )?(.+?)(?: once)?[.!]?", instruction, re.I)
    if not click or any(not re.fullmatch(
            r"(?:leave the (?:dialog|modal) open|do not (?:check out|continue|navigate away))[.!]?",
            _normalise(s)) for s in tail):
        return None
    trigger = unique(click[1])
    if not trigger or not trigger.visible or not trigger.enabled:
        return None
    steps.append(("click", trigger.element_id, None))
    match = re.fullmatch(
        r'((?:verify|check|assert|ensure|confirm) (?:that )?"([^"]+)" is visible) and (?:the )?'
        r'([^"]+?) (button|link) (?:becomes|is) visible[.!]?', outcome, re.I,
    )
    if not match:
        return None
    target = unique(match[3])
    if not target or target.visible:
        return None
    role = target.role or ("link" if target.tag == "a" else target.tag)
    if role != match[4].casefold():
        return None
    return _Confirmation(tuple(steps), match[2], target.element_id, match[1], outcome)


def _receipt_and_control(case: TestCase, goal: str, elements: dict[str, ElementFinding]) -> str | None:
    """Correct citations only when both requested checks and the complete actions are present."""
    if len(case.expected_results) != 2 or any(
            r.basis != "observed" or r.answer or r.question for r in case.expected_results):
        return None
    receipt = _confirmation(goal, elements)
    if not receipt or not receipt.covered_by(case):
        return None
    text = next(r for r in case.expected_results if r.kind in PAGE_TEXT_KINDS)
    show = next(r for r in case.expected_results if r.kind == "visible")
    outcome = receipt.sentence
    if text.source != "requirement" or text.evidence not in (receipt.prefix, outcome):
        return None
    change = goal.partition("\n\nChange request (")[2]
    if change:
        scope, _, instructions = change.partition(")\n")
        if (scope not in (case.case_id, "all") or not instructions.endswith(outcome)
                or not re.search(r"(?:^|[.!?]\s+)(?:for both checks )?(?:cite|quote|use|keep) "
                                 r"(?:the )?(?:full |entire )?(?:requirement )?sentence(?: verbatim)?:\s*$",
                                 instructions[:-len(outcome)], re.I)):
            return None
    target = elements[receipt.target]
    if ((show.source == "page" and _menu_label(show.evidence) == _menu_label(target.accessible_name or target.text))
            or (show.source == "requirement" and show.evidence == outcome)):
        return outcome
    return None


def cite_requested_visibility(plan: CasePlan, inspection: Inspection, selected_ids: list[str]) -> int:
    """Correct the source of a model's visible checks only for a complete, explicit reveal request.

    The initial capture proves the identity of the hidden links. Only the tester can
    supply the expectation about their state after a click. Never add actions or checks.
    """
    if plan.clarifying_questions or len(plan.cases) != 1:
        return 0
    case = plan.cases[0]
    selected = {e.element_id: e for e in inspection.elements if e.element_id in selected_ids}
    if receipt := _receipt_and_control(case, plan.goal, selected):
        changed = 0
        for result in case.expected_results:
            if result.source != "requirement" or result.evidence != receipt:
                result.source = "requirement"
                result.evidence = receipt
                changed += 1
        return changed
    sentences = requirement_sentences(plan.goal)
    if len(sentences) not in (2, 3):
        return 0
    action, outcome, *tail = sentences
    requested = re.fullmatch(
        r"(?:verify|check|assert|confirm|ensure) (?:that )?(?:the )?(.+?) (links become|link becomes) visible[.!]?",
        _normalise(outcome),
    )
    if not requested or re.search(r"\b(?:not|never|if|unless|or|either|except|may|might)\b", requested[1]):
        return 0
    names = re.split(r",? and |, ", requested[1])
    case = plan.cases[0]
    results = case.expected_results
    if (len(set(names)) != len(names) or len(names) != len(results)
            or (requested[2] == "link becomes") != (len(names) == 1) or case.status != "active"):
        return 0
    if tail:
        count = len(names)
        number = {2: "two", 3: "three", 4: "four", 5: "five"}.get(count, str(count))
        if not re.fullmatch(rf"do not follow any of (?:the(?: (?:{count}|{number}))?|these) links[.!]?",
                            _normalise(tail[0])):
            return 0
    steps = case.steps
    if steps and steps[0].action == "goto":
        url = urlsplit(inspection.final_url or inspection.url)
        if steps[0].value != url._replace(scheme="", netloc="").geturl():
            return 0
        steps = steps[1:]
    if len(steps) != 1 or steps[0].action != "click":
        return 0
    selection = set(selected_ids)
    selected = {e.element_id: e for e in inspection.elements if e.element_id in selection}
    trigger = selected.get(steps[0].element_id)
    if not trigger or not trigger.visible or not trigger.enabled or not _has_unique_locator(trigger):
        return 0
    label = _menu_label(trigger.accessible_name or trigger.text)
    if (not label or (trigger.text and _menu_label(trigger.text) != label)
            or re.search(r"\b(?:not|never|if|unless|or|and)\b", label)):
        return 0
    escaped = re.escape(label)
    if not re.fullmatch(
        rf"(?:click|expand (?:the )?{escaped} (?:category|section|menu) by clicking) (?:the )?{escaped}[.!]?",
        _normalise(action),
    ):
        return 0
    targets = set()
    for result in results:
        element = selected.get(result.element_id)
        if (result.kind != "visible" or result.basis != "observed" or result.source != "page"
                or result.question or result.answer or not element or element.visible or not _has_unique_locator(element)
                or not (element.role == "link" or (not element.role and element.tag == "a"))):
            return 0
        name = _normalise(element.accessible_name or element.text)
        if not name or name not in names or name in targets or _normalise(result.evidence) != name:
            return 0
        targets.add(name)
    # An observed locator can be unique even when the tester selected two links with the same name.
    for name in targets | {label}:
        if sum(name in (_menu_label(e.accessible_name), _menu_label(e.text)) for e in selected.values()) != 1:
            return 0
    for result in results:
        result.source = "requirement"
        result.evidence = outcome
    return len(results)


def _empty_search_cases(goal: str, cases: list[TestCase]) -> list[tuple[TestCase, str]]:
    """For mixed searches, bind an explicit empty request to its quoted input."""
    if len(cases) == 1:
        return [(cases[0], goal)]
    clauses = re.split(r"(?:[.;!?]\s+|\n+)", goal)
    queries = {q: clause for clause in clauses if asks_empty_results(clause)
               for q in re.findall(r'\b(?:search(?:\s+for)?|enter|type)\s+"([^"\n]+)"', clause, re.I)}
    matches = [(case, s.value) for case in cases for s in case.steps if s.action == "fill" and s.value in queries]
    if queries and set(queries) == {q for _, q in matches}:
        return [(case, queries[q]) for case, q in matches]
    return [(case, goal) for case in cases]


def _ordered_workflow_note(plan: CasePlan, inspection: Inspection) -> str | None:
    """Keep an explicitly ordered workflow and its stated outcomes in one active case."""
    workflow = explicitly_ordered_workflow(plan.goal, inspection.elements, plan._proposal_element_ids)
    if workflow is None:
        return None
    matching = []
    for case in plan.cases:
        if case.status != "active":
            continue
        steps = case.steps[1:] if case.steps and case.steps[0].action == "goto" else case.steps
        if [step.model_dump() for step in steps] == workflow.steps:
            matching.append(case)
    if not matching:
        return _ORDERED_ACTION_NOTE

    outcome = affirmed_outcome_requirements(workflow.outcome_text)
    exact = {message for sentence in requirement_sentences(outcome) for message in explicit_exact_messages(sentence)}
    messages = {message for _, group in _requested_messages(outcome) for message in group} | exact
    for case in matching:
        checked = {r.expected for r in case.expected_results if r.kind in PAGE_TEXT_KINDS or r.kind in {"text", "contains_text"}}
        checked_exactly = {r.expected for r in case.expected_results if r.kind in {"text", "page_text_exact"}}
        if messages <= checked and exact <= checked_exactly:
            return ""
    return "Check each requested message after the complete ordered sequence in the same active case."


def reviewable_proposal(plan: CasePlan, inspection: Inspection, grounding: PlanGrounding) -> bool:
    """A reviewer can supply omitted messages or repair citations, not a missing action or human decision."""
    if (not plan.cases or plan.clarifying_questions or asks_empty_results(plan.goal)
            or grounding.unknown_ids or grounding.unselected_ids or grounding.not_unique
            or _ordered_workflow_note(plan, inspection) == _ORDERED_ACTION_NOTE
            or any(r.basis != "observed" for c in plan.cases for r in c.expected_results)):
        return False
    sentences = requirement_sentences(plan.goal, split_after_quoted_text=False)
    if missing_fill_notes(sentences, plan.cases, inspection):
        return False
    return (not grounding.valid or bool(_joint_message_notes(affirmed_outcome_requirements(plan.goal), plan.cases)))


def preserves_draft(original: CasePlan, reviewed: CasePlan) -> bool:
    """Allow only evidence fixes and the missing members of an explicitly requested group."""
    if original.goal != reviewed.goal or len(original.cases) != len(reviewed.cases):
        return False

    def key(r):
        return r.kind, r.element_id, r.expected, r.basis, r.source

    groups = [group for _, group in _joint_messages(affirmed_outcome_requirements(original.goal))]
    for a, b in zip(original.cases, reviewed.cases):
        if a.case_id != b.case_id or a.status != "active" or b.status != "active" or a.steps != b.steps:
            return False
        retained = [key(r) for r in a.expected_results]
        prior = {r.expected for r in a.expected_results if r.kind in PAGE_TEXT_KINDS}
        missing = {msg for group in groups if prior & group for msg in group - prior}
        for r in b.expected_results:
            if key(r) in retained:
                retained.remove(key(r))
            elif (r.kind in PAGE_TEXT_KINDS and r.source == "requirement"
                  and r.basis == "observed" and r.expected in missing):
                missing.remove(r.expected)
            else:
                return False
        if retained:
            return False
    return True


def _workflows(plan: CasePlan, inspection: Inspection, outcome_goal: str):
    """Attach a separate answer to one unambiguous action sequence, never to an unrelated case."""
    controls = action_elements(inspection.elements, plan._proposal_element_ids)
    groups = []
    for paragraph in outcome_goal.split("\n\n"):
        actions = bind_proposal(paragraph, controls)
        groups.append((paragraph, actions.steps if not actions.questions else []))
    workflows = [steps for _, steps in groups if steps]
    if workflows and all(steps == workflows[0] for steps in workflows):
        return [(outcome_goal, workflows[0])]
    return groups


def _title_workflow_notes(plan: CasePlan, inspection: Inspection, outcome_goal: str, active: list[TestCase]):
    """Bind each explicit destination and tab title to its own action, including on edited drafts."""
    for paragraph, actions in _workflows(plan, inspection, outcome_goal):
        sentences = requirement_sentences(paragraph)
        titles = {title for sentence in sentences for title in requested_titles(sentence)}
        if not titles:
            continue
        targets = _required_redirects(paragraph, inspection.url)
        for case in active:
            steps = case.steps[1:] if case.steps[0].action == "goto" else case.steps
            if not steps or (actions and actions != [step.model_dump() for step in steps]):
                continue
            checked = {r.expected for r in case.expected_results if r.kind == "title"}
            destinations = {r.expected for r in case.expected_results if r.kind == "url"}
            if titles <= checked and targets <= destinations:
                break
        else:
            yield ("Keep the requested actions, destination and exact browser title in the same active case."
                   if targets else "Keep the requested actions and exact browser title in the same active case.")


def _form_transition_notes(plan: CasePlan, inspection: Inspection, outcome_goal: str, active: list[TestCase]):
    """A revised case still needs the submitted inputs, trigger and exact message together."""
    if not form_messages(outcome_goal):
        return
    for paragraph, actions in _workflows(plan, inspection, outcome_goal):
        messages = form_messages(paragraph)
        if not messages:
            continue
        matching = [case for case in active
                    if any(r.kind in PAGE_TEXT_KINDS and r.expected in messages for r in case.expected_results)]
        if not matching or any(
            set(feedback_messages(case)) != messages
            or any(r.kind != "page_text_exact" for r in case.expected_results)
            or (actions and [step.model_dump() for step in case.steps[1:]] != actions)
            for case in matching
        ):
            yield ("Keep the named inputs, one final click and the exact new message together in one case. "
                   "The submitted form needs one stable live feedback area.")


def _stateful_start(case: TestCase) -> bool:
    if not case.steps or case.steps[0].action != "goto":
        return False
    value = case.steps[0].value or ""
    return "?" in value or "#" in value


def mask_struck_starts(plan: CasePlan) -> CasePlan:
    """Struck cases cannot block approval, but their edited starts can still be in a model request."""
    hidden = [i for i, case in enumerate(plan.cases) if case.status == "struck" and _stateful_start(case)]
    if not hidden:
        return plan
    outbound = plan.model_copy(deep=True)
    for i in hidden:
        outbound.cases[i].steps[0].value = "/[withheld starting address]"
    return outbound


def start_state_note(inspection: Inspection, plan: CasePlan | None = None) -> str:
    """Check the path-only start locally, without echoing private URL data or changing outcomes."""
    # A redirect can add state or consume it before the inspector captures the page.
    # Even an empty trailing ? or # is lost when generating the page object's path.
    if any("?" in url or "#" in url for url in (inspection.url, inspection.final_url or "")):
        return ("The inspected address includes a query or fragment. Tests open only the path and could "
                "start on a different screen. Inspect a URL without ? or # and add the steps to reach "
                "this screen. If you cannot repeat those steps, test it manually.")
    if plan:
        for case in plan.cases:
            if case.status == "active" and _stateful_start(case):
                return (f"{case.case_id}: Step 1 adds a query or fragment to the starting address. "
                        "Use the inspected path and add the steps to reach the intended screen.")
    return ""


def approval_blockers(plan: CasePlan, inspection: Inspection) -> list[str]:
    """Revalidate this version without changing its stored content or forgetting model-selection notes."""
    if note := start_state_note(inspection, plan):
        return [note]
    active = [case for case in plan.cases if case.status == "active"]
    if not active:
        return ["The plan needs at least one active case."]
    elements = _elements_by_id(inspection)
    checks = [_CaseCheck(case, elements, None, plan.goal, inspection.url).run() for case in active]
    order_note = _ordered_workflow_note(plan, inspection)
    notes = [note for check in checks for note in check.case.grounding_notes if note not in check.resolved_quote_notes
             and (order_note is None or note != f"{check.case.case_id}: {_OLD_ORDERED_ACTION_NOTE}")]
    notes.extend(note for check in checks for note in check.notes)
    if count_note := case_count_note(plan):
        notes.append(count_note)
    if order_note:
        notes.append(order_note)
    receipt = None
    if plan._proposal_element_ids:
        scope = {key: elements[key] for key in plan._proposal_element_ids if key in elements}
        receipt = _confirmation(plan.goal, scope)
    receipt = receipt or _confirmation(plan.goal, elements)
    if receipt and not any(receipt.covered_by(case) for case in active):
        notes.append("Keep the requested inputs, one click, the confirmation message and the newly visible "
                     "control together in the same case. Review the steps and both expected results.")
    for case in active:
        if field_id := blocked_submit_field(case, plan.goal):
            field = elements.get(field_id)
            button = elements.get(case.steps[-1].element_id)
            if (not field or field.tag != "input" or field.attributes.get("type") != "email"
                    or not button or button.tag not in {"button", "input"}
                    or button.attributes.get("type", "submit" if button.tag == "button" else "") != "submit"):
                notes.append(f"{case.case_id}: select a native email input and its submit button to test "
                             "browser rejection, or specify the application's visible response.")
    if plan.clarifying_questions:
        notes.append("Resolve the plan's clarifying questions: save answers and propose an updated plan, "
                     "or revise the goal to defer unknown requirements before approval.")
    outcome_goal = affirmed_outcome_requirements(plan.goal)
    notes.extend(_form_transition_notes(plan, inspection, outcome_goal, active))
    notes.extend(_joint_message_notes(outcome_goal, active))
    notes.extend(_standalone_message_notes(outcome_goal, plan.cases))
    if asks_empty_results(plan.goal):
        groups = result_groups(plan, inspection)
        # An initially absent locator, an arbitrary card, or just a heading can all
        # pass when another matching result is present. Require the reviewed group.
        for case, requirement in _empty_search_cases(plan.goal, active):
            zero = [r for r in case.expected_results if r.kind == "count" and r.expected == "0"]
            if not zero or not all(r.element_id in groups and r.basis == "assumption"
                       and r.question == groups[r.element_id].question for r in zero):
                notes.append(f"{case.case_id}: Verify the zero result count. Choose a repeated marker "
                             "that appears once per result. A heading alone cannot prove the list is empty."
                             if groups else
                             f"{case.case_id}: No complete repeated text group was observed for the requested "
                             "zero count. Inspect a list with several results and a common label first.")
            for heading in re.findall(r'\b(?:heading|verify|check|expect|assert|ensure)\s+(?:that )?"([^"\n]+)"'
                                      r'\s+(?:(?:must|should) be|is) visible\b', requirement, re.I):
                if not any(r.kind in PAGE_TEXT_KINDS and r.expected == heading for r in case.expected_results):
                    notes.append(f'{case.case_id}: Keep the visible heading check for "{heading}" with the result count.')
    if email_format_requirement(plan.goal):
        notes.extend(email_coverage_notes(plan, inspection))
    if all(result.kind == "url" for case in active for result in case.expected_results):
        if email_format_requirement(plan.goal):
            notes.append("An address alone cannot verify email format. Check native field validity after accepted "
                         "and rejected examples, or specify an observable application response.")
        if requests_visible_message(outcome_goal):
            notes.append("Your goal asks for a visible message. Add an expectation that checks the message "
                         "before approving this plan. A URL alone cannot verify its contents.")
    titles = {title for sentence in requirement_sentences(outcome_goal) for title in requested_titles(sentence)}
    if titles:
        notes.extend(_title_workflow_notes(plan, inspection, outcome_goal, active))
        checked = {r.expected for case in active for r in case.expected_results if r.kind == "title"}
        for missing in sorted(titles - checked):
            notes.append(f'Add an exact browser title check for "{missing}" before approval.')
    if titles or requests_visible_message(outcome_goal):
        destinations = {r.expected for case in active for r in case.expected_results if r.kind == "url"}
        for missing in sorted(_required_redirects(outcome_goal, inspection.url) - destinations):
            notes.append(f"Your goal also requests navigation to {missing}. Add a destination check before approval.")
    if requests_visible_message(outcome_goal):
        exact = {" ".join(result.expected.split()) for case in active for result in case.expected_results
                 if result.kind in ("text", "page_text_exact")}
        for sentence in requirement_sentences(outcome_goal):
            for message in explicit_exact_messages(sentence):
                if " ".join(message.split()) not in exact:
                    notes.append(f'Add an exact assertion for the requested message "{message}" before approval.')
    for case in active:
        for kind in ("title", "url"):
            if len({result.expected for result in case.expected_results if result.kind == kind}) > 1:
                notes.append(f"{case.case_id} has contradictory final browser {kind} checks. Choose one final value.")
        if any(_weak_explicit_message(result, plan.goal) for result in case.expected_results):
            notes.append(f"{case.case_id} uses a substring check for a message its requirement explicitly marks exact. "
                         "Use an exact assertion for that case before approval.")
        checkbox_states: dict[str, str] = {}
        counts: dict[str, str] = {}
        for result in case.expected_results:
            if result.kind == "count" and result.element_id:
                if counts.setdefault(result.element_id, result.expected) != result.expected:
                    notes.append(f"{case.case_id} has contradictory final counts for {result.element_id}. "
                                 "Choose one expected count or use separate test cases.")
            if result.kind == "checked" and result.element_id:
                previous = checkbox_states.setdefault(result.element_id, result.expected)
                if previous != result.expected:
                    notes.append(f"{case.case_id} has contradictory final checked states for {result.element_id}. "
                                 "Choose one expected state or use separate test cases.")
        if any(result.basis == "assumption" and result.answer != "confirmed" for result in case.expected_results):
            notes.append(f"Confirm the assumptions in {case.case_id}, edit the case or strike it.")
    notes.extend(missing_fill_notes(requirement_sentences(plan.goal, split_after_quoted_text=False), active, inspection))
    return list(dict.fromkeys(notes))
