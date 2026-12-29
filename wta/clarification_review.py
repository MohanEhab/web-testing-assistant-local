"""Carry saved answers forward within the same goal and control selection."""

import re
from collections.abc import Callable

from wta.models import Clarification, ModelCall, TesterSession, plan_question_applies


_UNKNOWN = re.compile(r"(?:i(?: am|'m)?\s+)?(?:not sure|unsure|unknown|do not know|don't know|no idea)[.!]?", re.I)
_UNCERTAIN = re.compile(r"\b(?:not sure|unsure|unknown|don['’]?t know|do not know|no idea|"
                        r"can(?:not|'t) (?:say|tell))\b", re.I)
_LITERAL = re.compile(r"""(?<!\w)(?:"[^"]*"|'[^']*'(?!\w)|“[^”]*”|‘[^’]*’)""")
_VISIBLE_OUTCOME = re.compile(
    r"^(?:what should (?:the tester|the user|i|we|they|you) see|"
    r"what (?:visible )?(?:message|result|outcome) (?:should (?:be (?:checked|displayed|shown)|appear|the tester see)|"
    r"do you expect(?: to (?:appear|see))?)) (?=after\b|before\b|when\b)"
)


_VALID_SUBMISSION = re.compile(
    r"(?:(?:since|given that) (?:the )?(?:successful )?submission (?:result|outcome) (?:can|could|may) be "
    r"either [a-z -]+ or [a-z -]+, )?"
    r"(?:exactly )?(?:which|what) (?:(?:specific|single|observable|visible|expected) )*"
    r"(?:outcome|result|response|message)(?: or success message)? "
    r"(?:is expected|should (?:be (?:verified|checked|shown|displayed)|appear|the (?:tester|user) see)) "
    r"(?:(?:upon|after|when) submitting a valid e-?mail(?: address)?|"
    r"(?:when|after) a valid e-?mail(?: address| format)? is submitted)"
)


_EMAIL_RULE = re.compile(
    r"(?:what|which) (?:specific )?(?:e-?mail formats? (?:and|or) regex patterns?|"
    r"regex patterns? (?:and|or) e-?mail formats?) "
    r"(?:are expected to be accepted or rejected by|should be used (?:for testing|to test)) (e\d+)"
)


def _question_key(question: str) -> str:
    # Deliberately narrow: retain meaningful qualifiers, control IDs and polarity. Ignore only
    # punctuation and the redundant location phrase in otherwise identical outcome questions.
    # Keep quoted labels/literals, path punctuation and qualifiers. An expected success message,
    # a URL, an element state and a generic outcome must never share a key by accident.
    parts = re.split(r"""("[^"]*"|'[^']*')""", question.strip().removesuffix("?"))
    for i in range(0, len(parts), 2):
        plain = re.sub(r"\bon (?:the|this) page\b", "", parts[i].casefold())
        parts[i] = re.sub(r"\s+", " ", plain)
    normalized = "".join(parts).strip()
    if _VALID_SUBMISSION.fullmatch(normalized):
        return "valid email submission outcome"
    if rule := _EMAIL_RULE.fullmatch(normalized):
        return "email syntax rule for " + rule[1]
    return _VISIBLE_OUTCOME.sub("expected visible outcome ", normalized)


def _same_scope(call: ModelCall, session: TesterSession) -> bool:
    if call.inspection_id != session.inspection_id:
        return False
    if call.purpose == "case_plan":
        return plan_question_applies(call, session)
    return (call.purpose == "suggest" and call.goal.strip() == session.goal.strip()
            and set(call.element_ids) == set(session.selected_element_ids))


def explicitly_unknown(answer: str) -> bool:
    return bool(_UNKNOWN.fullmatch(answer.strip().replace("’", "'")))


def uncertain_statements(text: str) -> list[str]:
    """Keep uncertainty local to the tester's own clause, excluding quoted values and expected text."""
    clauses = re.split(r"[.!?;\n]|\bbut\b", _LITERAL.sub(" ", text), flags=re.I)
    return [part for part in clauses if _UNCERTAIN.search(part)]


def scope_unknown_answers(session: TesterSession, lookup: Callable[[str], ModelCall | None]) -> TesterSession:
    """Use the latest scoped answer without rewriting historical calls or the saved session."""
    keep = []
    seen = set()
    for answer in reversed(session.clarifications):
        source = lookup(answer.call_id)
        if (source and _same_scope(source, session)
                and (answer.goal is None or answer.goal.strip() == session.goal.strip())):
            key = _question_key(answer.question)
            if key in seen:
                continue
            seen.add(key)
        elif source is not None or explicitly_unknown(answer.answer):
            continue
        keep.append(answer)
    return session.model_copy(update={"clarifications": keep[::-1]})


def _latest(call: ModelCall, session: TesterSession, history: list[ModelCall]) -> dict[str, Clarification]:
    if not _same_scope(call, session):
        return {}
    sources = {item.call_id: item for item in history}
    latest = {}
    for item in session.clarifications:
        source = sources.get(item.call_id)
        if source and _same_scope(source, session) and (item.goal is None or item.goal.strip() == session.goal.strip()):
            latest[_question_key(item.question)] = item
    return latest


def prior_answers(call: ModelCall, questions: list[str], session: TesterSession,
                  history: list[ModelCall]) -> dict[int, Clarification]:
    """Offer a previous reply for editing, without confirming any model proposal."""
    latest = _latest(call, session, history)
    return {i: saved for i, q in enumerate(questions)
            if (saved := latest.get(_question_key(q))) and saved.call_id != call.call_id
            and not explicitly_unknown(saved.answer)}


def unresolved_answers(call: ModelCall, session: TesterSession, history: list[ModelCall]) -> dict[str, Clarification]:
    """Retain unknown answers only from this inspection, goal and exact control selection."""
    latest = _latest(call, session, history)
    return {key: item for key, item in latest.items() if explicitly_unknown(item.answer)}


def deferred_questions(call: ModelCall, questions: list[str], unknown: dict[str, Clarification]) -> dict[int, Clarification]:
    """Do not demand the same unknown answer on a new proposal; new questions remain editable."""
    return {index: previous for index, question in enumerate(questions)
            if (previous := unknown.get(_question_key(question))) is not None and previous.call_id != call.call_id}
