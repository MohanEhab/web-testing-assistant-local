"""Apply explicit feedback edits to uniquely identified existing steps and assertions."""
import re
from copy import deepcopy

from wta.goal_actions import bind_feedback_action
from wta.goal_outcomes import TITLE_EDIT
from wta.plan_grounding import revision_text_citation

_OPERAND = re.compile(r'"[^"\n]*"')
_SPLIT = re.compile(r"(?:[.,;!?]\s*(?:(?:and\s+)?then\s+|and\s+)?|\s+(?:and\s+then|and|then)\s+)(?=(?:instead\s+)?"
                    r"(?:enter|fill|type|click|tap|check|uncheck|expect|show)\b)|\n+", re.I)
_EXPECT = re.compile(r'(?:expect|show)\s+"([^"\n]+)"', re.I)
_ACTION = re.compile(r"(?:enter|fill|type|click|tap|check|uncheck)\b", re.I)


def _clauses(note):
    masked = _OPERAND.sub(lambda m: "_" * len(m[0]), note)
    start = 0
    for boundary in [*_SPLIT.finditer(masked), None]:
        clause = note[start:boundary.start() if boundary else len(note)].strip(" \t\r\n.,;!?")
        if clause:
            yield clause
        if boundary:
            start = boundary.end()


def _replace_action(case, clause, selected):
    if not _ACTION.match(clause):
        raise ValueError('Specify the field and a quoted value, a named button, or Expect "the exact message".')
    binding = bind_feedback_action(clause, selected)
    if binding.questions or len(binding.steps) != 1:
        raise ValueError(" ".join(binding.questions) or "Identify one existing step to revise.")
    step = binding.steps[0]
    if step["action"] == "fill" and step["value"] not in [value[1:-1] for value in _OPERAND.findall(clause)]:
        raise ValueError("Quote the complete replacement value and identify its selected field.")
    kinds = {"check", "uncheck"} if step["action"] in {"check", "uncheck"} else {step["action"]}
    matches = [i for i, old in enumerate(case["steps"]) if old["action"] in kinds]
    same_target = [i for i in matches if case["steps"][i]["element_id"] == step["element_id"]]
    candidates = same_target or matches
    if len(candidates) != 1:
        raise ValueError("Indicate the exact existing step in the case editor before revising this action.")
    index = candidates[0]
    case["steps"][index].update(step)
    return ("step", index), (step["action"], step["element_id"], step["value"])


def _replace_expectation(case, expected, goal):
    results = [(i, item) for i, item in enumerate(case["expected_results"])
               if item["kind"] in {"page_text", "page_text_exact"}]
    if len(results) > 1:
        # A complete grounded receipt can refine a uniquely identified previous message.
        # Preserve the original matcher and leave unrelated headings and statuses alone.
        results = [(i, item) for i, item in results if item["expected"] == expected or
                   (expected.startswith(item["expected"] + " ")
                    and revision_text_citation(goal, expected, item.get("evidence", "")))]
    if len(results) != 1:
        raise ValueError("Indicate the exact expected message in the case editor.")
    index, result = results[0]
    if result["expected"] != expected:
        citation = revision_text_citation(goal, expected, result.get("evidence", ""))
        result.update(expected=expected, answer=None, basis="observed" if citation else "assumption",
                      source="requirement" if citation else None, evidence=citation or "",
                      question=None if citation else f'Should the page display "{expected}" after these steps?')
    return ("expected", index), expected


def revise_cases(data, notes, goal):
    revised = []
    for original in data["current_cases"]:
        cid = original["case_id"]
        if cid not in notes:
            continue
        case = deepcopy(original)
        edits = {}
        conflicts = set()
        if notes[cid].strip().casefold().rstrip(".") in {"keep the test", "keep the case", "keep the case unchanged"}:
            revised.append(case)
            continue
        if title := TITLE_EDIT.fullmatch(notes[cid].strip()):
            matches = [r for r in case["expected_results"] if r["kind"] == "title"]
            if len(matches) != 1 or not title[1].strip():
                return {"summary": "Choose one existing browser title and quote the new title.", "revised_cases": []}
            matches[0].update(expected=title[1], answer=None)
            revised.append(case)
            continue
        try:
            for clause in _clauses(notes[cid]):
                replace = re.match(r"instead\s+", clause, re.I)
                clause = clause[replace.end():] if replace else clause
                message = _EXPECT.fullmatch(clause)
                target, value = (_replace_expectation(case, message[1], goal) if message
                                 else _replace_action(case, clause, data["selected_elements"]))
                if replace:
                    conflicts.discard(target)
                elif target in edits and edits[target] != value:
                    conflicts.add(target)
                edits[target] = value
            if conflicts:
                raise ValueError('Conflicting instructions target the same edit. Say "Instead" before the replacement.')
        except ValueError as error:
            return {"summary": f"Clarify {cid}: {error}", "revised_cases": []}
        revised.append(case)
    return {"summary": "Reviewed the requested case edits.", "revised_cases": revised}


def execution_signature(case):
    """Ignore wording and citations when comparing which operations and checks will execute."""
    return ([(s["action"], s.get("element_id"), s.get("value")) for s in case["steps"]],
            [(r["kind"], r.get("element_id"), r.get("expected")) for r in case["expected_results"]])


def mismatched_explicit_edits(cases, proposed, notes, selected_elements, goal):
    """Detect missing or extra executable changes for notes whose complete intent can be bound locally."""
    mismatches = []
    for cid, note in notes.items():
        original = cases[cid].model_dump()
        expected = revise_cases({"current_cases": [original], "selected_elements": selected_elements}, {cid: note}, goal)
        if expected["revised_cases"]:
            actual = proposed[cid].model_dump() if cid in proposed else original
            if execution_signature(actual) != execution_signature(expected["revised_cases"][0]):
                mismatches.append(cid)
    return mismatches
