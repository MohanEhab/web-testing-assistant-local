"""Representative, reviewable test data for a single-address email format requirement."""

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class EmailSample:
    value: str
    category: str
    partition: str
    supplied: bool = False

    @property
    def intent(self):
        origin = "Tester example" if self.supplied else "Generated example"
        return f"{origin} for {self.partition}."


_VALID = "well-formed"
_INVALID = "malformed"
EXAMPLES = (
    EmailSample("reader@example.test", _VALID, "ordinary address"),
    EmailSample("missing-at-sign", _INVALID, "missing @ separator"),
    EmailSample("reader+news@example.test", _VALID, "plus tag"),
    EmailSample("reader@books.example.test", _VALID, "subdomain"),
    EmailSample("@example.test", _INVALID, "missing local part"),
    EmailSample("reader@", _INVALID, "missing domain"),
    EmailSample("reader@@example.test", _INVALID, "repeated @ separator"),
    EmailSample("two words@example.test", _INVALID, "embedded whitespace"),
)
# Two independent phases share the eight-case proposal limit.
BOTH_PHASE_EXAMPLES = tuple(EXAMPLES[i] for i in (0, 1, 2, 6))
_ONLY = re.compile(
    r"\b(?:only|just)\s+(?:(?:test|use|check|cover|try)\s+)?(?:the\s+|these\s+|those\s+|my\s+)?"
    r"(?:(?:two|three|four|\d+|given|named|supplied|provided|listed|following|explicit)\s+)*"
    r"(?:examples?|samples?|addresses|inputs?|values?)\b|"
    r"\b(?:these|those|given|listed|provided|supplied)\s+(?:\d+\s+)?(?:examples?|samples?|addresses|inputs?|values?)\s+only\b", re.I,
)


def examples_only(text):
    masked = re.sub(r'"[^"]*"|\'[^\']*\'', '""', text)
    return bool(_ONLY.search(masked) or re.search(r'\b(?:only|just) (?:test|use|try|check) (?:valid )?""', masked, re.I))


SCOPE_QUESTION = "Should the plan test only the supplied examples or also generate representative email formats?"
_BROAD = re.compile(r"\bgenerally\b|\b(?:representative|additional|other|general)\s+(?:email\s+)?"
                    r"(?:formats?|examples?|addresses|coverage|behavior|behaviour|rule)\b", re.I)
_NEGATED_SCOPE = re.compile(r"\b(?:do not|don['’]t|never)\s+(?:test|check|try|include|generate|add|use)"
                            r"\s+(?:any\s+)?$", re.I)


def sample_scope(original, history):
    decision = history.get(SCOPE_QUESTION, "").strip()
    if decision.casefold().strip(".!") in {"examples only", "only those", "only these", "listed only"}:
        return "limited"
    if decision.casefold().strip(".!") in {"general", "general coverage", "representative", "broader coverage"}:
        return "general"
    texts = [decision] if decision else [original, *history.values()]
    limited = any(examples_only(text) for text in texts)
    general = False
    for text in texts:
        for mention in _BROAD.finditer(text):
            if _NEGATED_SCOPE.search(text[:mention.start()]):
                limited = True
            else:
                general = True
    if limited and general or decision and not (limited or general):
        return "unclear"
    return "limited" if limited else "general"


def partition_for(value, category):
    """Describe an example already assigned an expected category; this is not an email validator."""
    if category == _VALID:
        local, _, domain = value.partition("@")
        if "+" in local:
            return "plus tag"
        if domain.count(".") > 1:
            return "subdomain"
        if "." in local:
            return "dotted local part"
        if "-" in domain:
            return "hyphenated domain label"
        if "_" in local or "-" in local:
            return "punctuation in local part"
        if any(char.isupper() for char in value):
            return "mixed-case address"
        if any(char.isdigit() for char in value):
            return "address containing digits"
        return "ordinary address"
    if re.search(r"\S\s+\S", value):
        return "embedded whitespace"
    if value.count("@") > 1:
        return "repeated @ separator"
    if "@" not in value:
        return "missing @ separator"
    if value.startswith("@"):
        return "missing local part"
    if value.endswith("@"):
        return "missing domain"
    domain = value.partition("@")[2]
    if any(not label for label in domain.split(".")):
        return "empty domain label"
    if any(label.startswith("-") or label.endswith("-") for label in domain.split(".")):
        return "hyphen at domain label boundary"
    return "other malformed format"


def reviewed_samples(given, *, limited, both):
    """Preserve supplied values first, then select missing partitions within the proposal budget."""
    cases = []
    for category in (_VALID, _INVALID):
        for value in dict.fromkeys(given.get(category, [])):
            cases.append(EmailSample(value, category, partition_for(value, category), True))
    defaults = BOTH_PHASE_EXAMPLES if both else EXAMPLES
    limit = 4 if both else 8
    if len(cases) > limit:
        return [], (f"This scope allows {limit} independently runnable examples per phase. "
                    "Which examples should this plan cover? Specify 'only these examples' or split the goal.")
    if not limited:
        seen = {case.partition for case in cases}
        options = [example for example in defaults if example.partition not in seen]
        # Keep supplied addresses. Fill the remaining slots with distinct valid and invalid partitions first.
        for category in (_VALID, _INVALID):
            represented = {c.partition for c in cases if c.category == category}
            for option in [e for e in options if e.category == category][:max(0, 2 - len(represented))]:
                if len(cases) == limit:
                    return [], "Split this broad goal into two plans or specify only the supplied examples."
                cases.append(option)
                options.remove(option)
        cases.extend(options[:limit - len(cases)])
    if not cases:
        return [], "Which exact email examples should the plan use?"
    supplied = [case for case in cases if case.supplied]
    generated = [case for case in defaults if case in cases]
    return supplied + generated, ""

