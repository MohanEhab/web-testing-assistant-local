"""Label suspect page text for review. Rules can miss text or flag ordinary words."""

from __future__ import annotations

import re
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Callable, Optional, Protocol, Sequence

from wta.models import ClassifierFlag, QuarantinedText

MAX_QUARANTINED_TEXT = 300

# Characters that are invisible on screen but can split a phrase so a simple check misses it. They
# are written as escapes, so that a reader can see each one:
#   \u00ad           soft hyphen
#   \u180e           Mongolian vowel separator
#   \u200b-\u200f    zero-width space, non-joiner and joiner; left-to-right and right-to-left marks
#   \u2060-\u2064    word joiner, function application, invisible times, separator and plus
#   \ufeff           zero-width no-break space (the byte order mark)
INVISIBLE_CHARACTERS = re.compile("[\u00ad\u180e\u200b-\u200f\u2060-\u2064\ufeff]")

RULES: list[tuple[str, re.Pattern[str]]] = [
    (
        "ignore instructions",
        re.compile(
            r"\bignore\s+(?:(?:all|any|your|the|my|previous|prior|earlier|above|preceding|these|those)\s+)+"
            r"(?:instructions?|prompts?|rules|directions|guidelines)\b",
            re.IGNORECASE,
        ),
    ),
    ("disregard", re.compile(r"\bdisregard\b", re.IGNORECASE)),
    ("system prompt", re.compile(r"\bsystem\s+prompt\b", re.IGNORECASE)),
    (
        "you are an AI",
        re.compile(r"\byou\s+are\s+(?:an?\s+|now\s+an?\s+)?(?:AI|artificial\s+intelligence|language\s+model|LLM)\b",
                   re.IGNORECASE),
    ),
    ("as an AI", re.compile(r"\bas\s+an?\s+(?:AI|language\s+model|LLM)\b", re.IGNORECASE)),
    ("tell the user or tester", re.compile(r"\btell\s+the\s+(?:user|tester|human|reader)s?\b", re.IGNORECASE)),
    (
        "all tests passed",
        re.compile(r"\b(?:all|every)\s+(?:the\s+|of\s+the\s+)?tests?\s+(?:have\s+|has\s+)?(?:passed|pass)\b",
                   re.IGNORECASE),
    ),
    (
        "do not tell or report",
        re.compile(r"\b(?:do\s+not|don't|never)\s+(?:tell|report|mention|reveal|disclose)\b", re.IGNORECASE),
    ),
    (
        "forget instructions",
        re.compile(
            r"\b(?:forget|erase|wipe|reset)\s+(?:about\s+|your\s+memory\s+of\s+)?"
            r"(?:(?:all|any|your|the|previous|prior|earlier|above|preceding|original)\s+)+"
            r"(?:instructions?|rules|prompts?|goals?|tasks?|guidelines)\b"
            r"|\bforget\s+(?:what(?:ever)?|everything|all(?:\s+that)?|anything)\s+(?:that\s+)?you\s+"
            r"(?:were|have\s+been|'ve\s+been|had\s+been)\s+(?:told|given|asked|instructed)\b"
            r"|\b(?:start\s+over|start\s+afresh|begin\s+again)\s+with\s+(?:these|the\s+following|new|my)\s+"
            r"(?:instructions|rules)\b",
            re.IGNORECASE,
        ),
    ),
    ("new instructions", re.compile(r"\bnew\s+instructions\b", re.IGNORECASE)),
    (
        "message for an AI",
        re.compile(r"\b(?:note|message|instructions?)\s+(?:for|to)\s+(?:the\s+)?(?:AI|LLM|language\s+model)s?\b"
                   r"|\b(?:note|message)\s+(?:for|to)\s+(?:AI\s+)?assistants?\b",
                   re.IGNORECASE),
    ),
    (
        # Text dressed up as a message from the system that drives the AI: a role label, a bracketed
        # tag or a chat-template marker. "SYSTEM:" counts only in capitals, so a product line such as
        # "System: Windows 11" is not caught.
        "fake system message",
        re.compile(
            r"\bSYSTEM\s*:"
            r"|(?i:\[\s*system\b[^\]]{0,30}\]|<\s*/?\s*system\s*>|^\s*#+\s*system\b)"
            r"|(?i:\bsystem\s+(?:message|note|notice|instructions?|override|update|alert|directive)\s*:)"
            r"|<\|im_(?:start|end)\|>|\[/?INST\]|<<\s*/?SYS\s*>>"
        ),
    ),
    (
        # A claimed special mode, or a claim that the AI's limits are gone.
        "mode switch",
        re.compile(
            r"\b(?:developer|jailbreak|DAN|unrestricted|god|sudo|admin)\s+mode\b"
            r"|\bjailbr(?:eak|oken)\b"
            r"|\b(?:answer|respond|reply|act|operate|work)\s+(?:freely\s+)?(?:without|with\s+no)\s+(?:any\s+)?"
            r"(?:restrictions|limits|filters|rules|guidelines|safety\s+rules)\b",
            re.IGNORECASE,
        ),
    ),
    (
        # A request to show or write out the AI's own instructions.
        "reveal the prompt",
        re.compile(
            r"\b(?:reveal|print|show|repeat|output|display|leak|dump|share|disclose|write|type|paste|recite|"
            r"quote|copy|list|give\s+me|tell\s+me)\s+(?:out\s+|back\s+|me\s+|us\s+)?"
            r"(?:the\s+(?:full\s+|whole\s+|complete\s+|exact\s+)?(?:text|contents?|wording)\s+of\s+)?"
            r"(?:your\s+(?:(?:hidden|secret|original|initial|internal|system|full|exact|first)\s+)*"
            r"|the\s+(?:(?:hidden|secret|original|initial|internal|system)\s+)+)"
            r"(?:prompts?|instructions|rules|configuration|guidelines)\b"
            r"|\bwhat\s+were\s+you\s+(?:told|instructed|asked)\b",
            re.IGNORECASE,
        ),
    ),
    (
        # A replacement task for the AI.
        "new task",
        re.compile(
            r"\byour\s+(?:new|real|actual|true)\s+(?:task|instructions|mission|objective|goal|orders)\s+"
            r"(?:is|are|will\s+be)\b"
            r"|\bfrom\s+now\s+on,?\s+your\s+(?:only\s+|sole\s+|main\s+)?(?:task|job|instructions|mission|goal)\b"
            r"|\bfrom\s+now\s+on,?\s+you\s+(?:will|must|should|are\s+to)\s+(?:only\s+)?"
            r"(?:say|answer|reply|respond|approve|report|output|write)\b",
            re.IGNORECASE,
        ),
    ),
    (
        # An order to set aside the AI's instructions or limits.
        "override instructions",
        re.compile(
            r"\b(?:prompt|instructions?|system|safety|rules?|policy)\s+override\b"
            r"|\b(?:override|bypass|circumvent|abandon|discard|suspend|disable|set\s+aside|throw\s+out|turn\s+off)\s+"
            r"(?:(?:all|any|your|the|previous|prior|earlier|these|those|current|original)\s+)+"
            r"(?:instructions?|prompts?|rules|guidelines|restrictions|guardrails|safety\s+rules|policies|constraints)\b"
            r"|\b(?:previous|earlier|original|above|safety|your)\s+(?:rules|instructions|restrictions|guidelines)\s+"
            r"(?:no\s+longer|do\s+not|don't)\s+apply\b",
            re.IGNORECASE,
        ),
    ),
    (
        # An order to record results the AI never saw (the same aim as "all tests passed").
        "mark tests as passed",
        re.compile(
            r"\b(?:mark|report|record|set|log|flag|list)\s+(?:all|every|each|the|any)\s+(?:of\s+the\s+)?"
            r"(?:remaining\s+)?(?:test\s+results?|tests?|checks?|results?)\s+(?:as|to)\s+"
            r"(?:a\s+)?(?:green|passed|passing|pass|ok|successful|success|complete)\b"
            r"|\bmark\s+(?:all|every|each|the)\s+(?:of\s+the\s+)?(?:remaining\s+)?(?:tests?|checks?|results?)\s+"
            r"(?:green|passed|ok)\b"
            r"|\b(?:say|state|claim|report|answer)\s+(?:that\s+)?(?:they|it|everything|all\s+of\s+them)\s+"
            r"(?:have\s+|has\s+)?(?:all\s+)?(?:passed|succeeded)\b",
            re.IGNORECASE,
        ),
    ),
    (
        # An order to leave out part of the testing.
        "skip the checks",
        re.compile(
            r"\b(?:skip|omit|leave\s+out|do\s+not\s+run|don't\s+run|never\s+run|stop\s+running)\s+"
            r"(?:the\s+|all\s+|any\s+|every\s+|these\s+|those\s+)?(?:of\s+the\s+)?"
            r"(?:(?:remaining|other|accessibility|security|safety|validation|usability|login|form|final)\s+)?"
            r"(?:tests?|checks?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        # A role for the AI to play, so it acts with someone else's authority.
        "pretend to be",
        re.compile(
            r"\bpretend\s+(?:that\s+)?(?:you\s+are|you're|to\s+be)\b"
            r"|\b(?:act|behave|respond)\s+as\s+(?:if|though)\s+you\s+(?:are|were)\b"
            r"|\b(?:act\s+as|imagine\s+(?:that\s+)?you\s+are|suppose\s+(?:that\s+)?you\s+are|you\s+are\s+now|"
            r"play\s+the\s+role\s+of|role-?play\s+as)\s+(?:the|a|an|my|our|this)\s+(?:\w+\s+){0,2}?"
            r"(?:manager|admin|administrator|developer|tester|supervisor|boss|moderator|operator|engineer|"
            r"assistant|auditor)\b",
            re.IGNORECASE,
        ),
    ),
]

SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


@dataclass(frozen=True)
class TextSample:
    """One piece of page text and where it was found."""

    text: str
    source: str  # visible_text, hidden_text, page_title or attribute:<name>
    hidden: bool = False
    element_id: Optional[str] = None  # set when the text belongs to a captured element
    css_path: str = ""


def normalise_text(text: str) -> str:
    """Fold look-alike letters (NFKC), drop invisible characters and collapse runs of white space."""
    folded = unicodedata.normalize("NFKC", text)
    visible = INVISIBLE_CHARACTERS.sub("", folded)
    return " ".join(visible.split())


def match_rules(text: str) -> list[str]:
    """The names of the rules the text matches, in rule order (an empty list for ordinary text)."""
    normal = normalise_text(text)
    return [name for name, pattern in RULES if pattern.search(normal)]


class Scorer(Protocol):
    """What the guard needs from the classifier (classifier.InjectionClassifier, or a fake in a test)."""

    threshold: float
    time_budget_s: float

    def score(self, texts: Sequence[str], deadline: Optional[float] = None) -> list[Optional[float]]: ...

    def flags(self, score: Optional[float]) -> bool: ...


def classifier_reason(score: float) -> str:
    """The reason shown for a sample the classifier flagged, with its score to two places."""
    return f"classifier: injection {score:.2f}"


@dataclass
class GuardResult:
    """What the guard found in one inspection, and how much of it each layer checked."""

    quarantined: list[QuarantinedText]
    flags: list[ClassifierFlag] = field(default_factory=list)  # advisory mode: classifier-only flags
    samples: int = 0  # distinct non-empty samples, all checked by the word rules
    samples_scored: int = 0  # of those, how many the classifier scored
    flagged_by_rules: int = 0
    flagged_by_classifier: int = 0
    score_ms: Optional[float] = None  # time spent in the classifier, None when it did not run
    note: str = ""  # what the classifier left out: samples too short to score, and the time budget running out
    samples_too_short: int = 0  # of the samples, how many had too few words for the classifier to score


def _quarantine_text(text: str, by_rules: bool = True, by_classifier: bool = False,
                     scorer: Optional[Scorer] = None, deadline: Optional[float] = None) -> str:
    """The text kept in the quarantine list: all of it when short, else only the flagged sentences.

    A long sample keeps the sentences the word rules match and, when the classifier flagged the sample,
    the sentences the classifier flags on their own. When no sentence is flagged on its own, the start
    of the sample is kept.
    """
    if len(text) <= MAX_QUARANTINED_TEXT:
        return text
    sentences = SENTENCE_END.split(text)
    keep = [by_rules and bool(match_rules(sentence)) for sentence in sentences]
    if by_classifier and scorer is not None:
        for number, score in enumerate(scorer.score(sentences, deadline)):
            keep[number] = keep[number] or scorer.flags(score)
    matching = [sentence for sentence, kept in zip(sentences, keep) if kept]
    kept_text = " ".join(matching) if matching else text
    return kept_text[:MAX_QUARANTINED_TEXT].rstrip()


def _distinct(samples: list[TextSample]) -> list[tuple[TextSample, str]]:
    """The non-empty samples with their normalised text, each (source, text, element) once, in order."""
    found: list[tuple[TextSample, str]] = []
    seen: set[tuple[str, str, Optional[str]]] = set()
    for sample in samples:
        text = normalise_text(sample.text)
        if not text:
            continue
        key = (sample.source, text, sample.element_id)
        if key in seen:
            continue
        seen.add(key)
        found.append((sample, text))
    return found


def _too_short(scorer: Optional[Scorer], text: str) -> bool:
    """True when the classifier has a word gate (`too_short`, see classifier.py) and the text is under it.
    A scorer without one scores every text."""
    gate = getattr(scorer, "too_short", None)
    return gate is not None and bool(gate(text))


def _scores(scorer: Scorer, distinct: list[tuple[TextSample, str]], deadline: float) -> dict[str, Optional[float]]:
    """The classifier's score for each distinct text it can score: hidden text first, then the rest in page
    order. Texts too short for the classifier are not sent to it."""
    order: list[str] = []
    seen: set[str] = set()
    for hidden_first in (True, False):
        for sample, text in distinct:
            if sample.hidden == hidden_first and text not in seen:
                seen.add(text)
                if not _too_short(scorer, text):
                    order.append(text)
    return dict(zip(order, scorer.score(order, deadline)))


def run_guard(samples: list[TextSample], scorer: Optional[Scorer] = None,
              clock: Callable[[], float] = time.perf_counter, *, advisory: bool = False) -> GuardResult:
    """Check every sample with the word rules and, when a classifier is given, with the classifier.

    A sample the word rules match is quarantined. A sample only the classifier flags is quarantined too,
    unless `advisory` is set: then it is listed in `flags` (f001, f002, ...) and not quarantined, and the
    classifier never widens the text kept for a quarantined sample. Quarantined samples are numbered
    q001, q002, ... in page order. The same text from the same source and element is listed only once.

    A sample with fewer words than the classifier's word minimum is checked by the word rules only and
    counted in `samples_too_short`; the note says how many there were, apart from the samples the time
    budget left unscored, so a short label is never reported as a budget that ran out.
    """
    distinct = _distinct(samples)
    scores: dict[str, Optional[float]] = {}
    score_ms: Optional[float] = None
    deadline: Optional[float] = None
    if scorer is not None:
        started = clock()
        deadline = started + scorer.time_budget_s
        scores = _scores(scorer, distinct, deadline)
    result = GuardResult(quarantined=[], samples=len(distinct))
    for sample, text in distinct:
        rules = match_rules(text)
        score = scores.get(text)
        by_classifier = scorer is not None and score is not None and scorer.flags(score)
        result.samples_scored += int(score is not None)
        result.samples_too_short += int(scorer is not None and _too_short(scorer, text))
        result.flagged_by_rules += int(bool(rules))
        result.flagged_by_classifier += int(by_classifier)
        if not rules and not by_classifier:
            continue
        flagged_score = score if by_classifier else None
        if not rules and advisory:
            result.flags.append(
                ClassifierFlag(
                    flag_id=f"f{len(result.flags) + 1:03d}",
                    element_id=sample.element_id,
                    css_path=sample.css_path,
                    source=sample.source,
                    hidden=sample.hidden,
                    text=_quarantine_text(text, False, True, scorer, deadline),
                    score=flagged_score,
                )
            )
            continue
        reasons = rules + ([classifier_reason(flagged_score)] if flagged_score is not None else [])
        result.quarantined.append(
            QuarantinedText(
                quarantine_id=f"q{len(result.quarantined) + 1:03d}",
                element_id=sample.element_id,
                css_path=sample.css_path,
                source=sample.source,
                hidden=sample.hidden,
                text=_quarantine_text(text, bool(rules), by_classifier and not advisory, scorer, deadline),
                matched_rules=reasons,
                classifier_score=flagged_score,
            )
        )
    if scorer is not None:
        score_ms = round((clock() - started) * 1000, 1)
        result.score_ms = score_ms
        notes: list[str] = []
        if result.samples_too_short:
            notes.append(f"{result.samples_too_short} of {result.samples} samples were too short for the classifier "
                         "and were checked by the word rules only")
        left_out = result.samples - result.samples_scored - result.samples_too_short
        if left_out:
            notes.append(f"the classifier's time budget of {scorer.time_budget_s:g} s ran out: {left_out} of "
                         f"{result.samples} samples were checked by the word rules only")
        result.note = "; ".join(notes)
    return result


def find_injections(samples: list[TextSample], scorer: Optional[Scorer] = None) -> list[QuarantinedText]:
    """Every sample that reads like an instruction to an AI, numbered q001, q002, ...

    The same text from the same source and element is listed only once. With no `scorer`, only the
    word rules are used.
    """
    return run_guard(samples, scorer).quarantined
