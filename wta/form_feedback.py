"""Extra run checks the tester can approve without changing generated files."""
from __future__ import annotations

import re

from wta.goal_outcomes import feedback_messages, form_messages
from wta.models import PAGE_TEXT_KINDS, CasePlan
from wta.plan_grounding import affirmed_outcome_requirements
from wta.protocols import InvalidInput


def required_feedback(plan: CasePlan) -> set[str]:
    """A new exact message in the clicked form cannot pass on page text alone."""
    required = form_messages(affirmed_outcome_requirements(plan.goal))
    return {case.case_id for case in plan.cases if case.status == "active"
            and any(r.kind in PAGE_TEXT_KINDS and r.expected in required for r in case.expected_results)}


def suggested_feedback(plan: CasePlan) -> set[str]:
    """Suggest only an explicit change in form feedback. Never infer this from a case title."""
    active = [case for case in plan.cases if case.status == "active"]
    goal = " ".join(plan.goal.casefold().split())
    if (len(active) == 1 and feedback_messages(active[0])
            and not re.search(r"\b(no|not|never|without|anywhere|already|remain|still|don't)\b", goal)
            and re.search(r"\bafter (?:a |the )?(?:click|clicking|submit|submitting|submission)\b", goal)
            and re.search(r"\b(?:newly (?:appear|visible|displayed|shown)|new (?:exact )?(?:messages?|errors?))\b", goal)
            and re.search(r"\bexact(?:ly)?\b", goal)
            and re.search(r"\bform(?:'s)? (?:feedback|error|message) (?:area|region)\b", goal)):
        return {active[0].case_id}
    return set()


def selected_feedback(plan: CasePlan, chosen: list[str], requested: list[str]) -> dict[str, list[str]]:
    """Resolve only approved messages from the pinned plan. No user-submitted selectors or text."""
    eligible = {case.case_id: feedback_messages(case) for case in plan.cases if case.case_id in chosen}
    missing = required_feedback(plan).intersection(chosen).difference(requested)
    if missing:
        raise InvalidInput("Approve the new exact message check in the same form for "
                           + ", ".join(sorted(missing)) + ", or revise the goal before running.")
    if len(set(requested)) != len(requested) or any(not eligible.get(cid) for cid in requested):
        raise InvalidInput("Choose distinct selected cases with a single final click and page text for form feedback.")
    return {cid: eligible[cid] for cid in requested}
