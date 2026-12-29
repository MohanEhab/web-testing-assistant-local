"""Compare a generated page object with a rescan and explain how drift affects its tests."""

from __future__ import annotations

import ast
import re
from decimal import Decimal

from wta.maintenance.candidates import (
    AMBIGUITY_MARGIN,
    CANDIDATE_MIN_SCORE,
    candidates_for,
    score_candidate,
)
from wta.maintenance.patch import MemberSource, locator_of, page_members, parse_file
from wta.maintenance.link_identity import corroborated_link
from wta.models import (
    CasePlan,
    CodeBundle,
    DriftEntry,
    DriftStatus,
    ElementChange,
    ElementFinding,
    FailureClass,
    Inspection,
    InspectionComparison,
    Locator,
    RepairCandidate,
    TestResult,
)


def _uses(func: ast.FunctionDef, constructors: dict[str, dict[str, str]]) -> set[str]:
    """Read attribute references on constructed page objects in a generated spec function."""
    variables: dict[str, dict[str, str]] = {}

    def receiver(node: ast.expr) -> dict[str, str]:
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            return constructors.get(node.func.id, {})
        return variables.get(node.id, {}) if isinstance(node, ast.Name) else {}

    used = set()
    for statement in func.body:
        for node in ast.walk(statement):
            if isinstance(node, ast.Attribute):
                member = receiver(node.value).get(node.attr)
                if member is not None:
                    used.add(member)
        if isinstance(statement, ast.Assign):
            for target in statement.targets:
                if isinstance(target, ast.Name):
                    variables[target.id] = receiver(statement.value)
    return used


def _case_users(bundle: CodeBundle, plan: CasePlan, members: list[MemberSource]) -> dict[str, list[str]]:
    """Resolve generated page imports, then map their instance members and action methods to cases."""
    classes: dict[tuple[str, str], dict[str, str]] = {}
    for member in members:
        module = member.path.removesuffix(".py").replace("/", ".")
        attributes = classes.setdefault((module, member.class_name), {})
        attributes[member.member] = member.member
        attributes.update({method.name: member.member for method in member.methods})
    active = [case.case_id for case in plan.cases if case.status == "active"]
    users = {member.member: set() for member in members}
    for item in bundle.files:
        if item.role != "spec":
            continue
        module_body = parse_file(item).body
        constructors = {alias.asname or alias.name: classes[(stmt.module, alias.name)]
                        for stmt in module_body if isinstance(stmt, ast.ImportFrom) and stmt.level == 0
                        for alias in stmt.names if (stmt.module, alias.name) in classes}
        for func in module_body:
            if not isinstance(func, ast.FunctionDef):
                continue
            match = re.fullmatch(r"test_(c[0-9]{2})_.+", func.name)
            if match and match[1] in active:
                for name in _uses(func, constructors):
                    users[name].add(match[1])
    return {name: [case for case in active if case in used] for name, used in users.items()}


class _Observations:
    """Index observed locator expressions once per inspection, keeping their recorded counts."""

    def __init__(self, inspection: Inspection):
        self.elements = {element.element_id: element for element in inspection.elements}
        self.locators: dict[str, dict[str, Locator]] = {}
        for element in inspection.elements:
            for loc in element.locators:
                self.locators.setdefault(locator_of(loc.expression), {})[element.element_id] = loc

    def element(self, element_id: str) -> ElementFinding:
        try:
            return self.elements[element_id]
        except KeyError:
            raise ValueError(f"inspection has no element {element_id}") from None


def _partner(old: ElementFinding, paired_id: str | None, removed: bool, change: ElementChange | None,
             observed: _Observations, evidence: list[str]) -> ElementFinding | None:
    if removed:
        evidence.append(f"{old.element_id} ({old.role or old.tag} '{old.accessible_name or ''}') is not on the "
                        "new page: the comparison matched it with no element")
        return None
    if paired_id is None:
        # Older comparison records retained only changed pairs. An unchanged, unique old best locator
        # observed on the new page supplies the identity without assuming capture indexes stayed fixed.
        best = old.best_locator
        if best and best.unique:
            found = observed.locators.get(locator_of(best.expression), {})
            paired_id = next((eid for eid, loc in found.items() if loc.unique), None)
        if paired_id is None:
            evidence.append(f"the comparison found {old.element_id} unchanged, but its best locator does not "
                            "find it alone, so its element on the new page is not known")
            return None
    if paired_id != old.element_id:
        line = f"{old.element_id} is now {paired_id} on the new page"
        evidence.append(line if change else line + "; the comparison found nothing else changed about it")
    return observed.element(paired_id)


def _locator_count(expression: str, observed: dict[str, Locator], change: ElementChange | None,
                   old: ElementFinding) -> tuple[int | None, str]:
    count = None
    where = ""
    if observed:
        eid, loc = next(iter(observed.items()))
        count, where = loc.match_count, f" ({eid})"
    elif change and old.best_locator and locator_of(old.best_locator.expression) == locator_of(expression):
        count = change.best_locator_match_count
    if count == 1:
        return 1, f"{expression} now finds a different element{where}"
    if count is not None and count > 1:
        return count, f"{expression} now matches {count} elements"
    # The inspector omits nonunique contextual and data-attribute selectors. Absence here is
    # insufficient evidence for a numerical count.
    canonical = locator_of(expression)
    if count is None and (canonical.count(".get_by_role(") > 1 or ".filter(has_text=" in canonical
                          or re.match(r"""page\.locator\(['"][a-z][a-z0-9-]*\[data-""", canonical)):
        return None, (f"{expression} was not counted on the new page (the inspector records this kind of "
                      "locator only when it finds one element alone), so it no longer finds this element alone")
    return 0, f"{expression} matches none of the elements on the new page, so a test using it will now fail"


def _rank(old: ElementFinding, new: Inspection, partner: ElementFinding | None) -> list[RepairCandidate]:
    candidates = candidates_for(old, new)
    if partner is None:
        return candidates
    return [score_candidate(old, partner), *[c for c in candidates if c.element_id != partner.element_id]]


def eligible_candidates(candidates: list[RepairCandidate]) -> list[RepairCandidate]:
    """Return eligible repairs in score order. For locator_broken, the first is the clear choice."""
    return sorted((c for c in candidates if c.unique and c.score >= CANDIDATE_MIN_SCORE),
                  key=lambda c: c.score, reverse=True)


def _choice(candidates: list[RepairCandidate]) -> tuple[DriftStatus, str]:
    ranked = eligible_candidates(candidates)
    if not ranked:
        sentence = f"no element on the new page scores at least {CANDIDATE_MIN_SCORE} as its replacement"
        if candidates:
            first = candidates[0]
            if not first.unique:
                return "removed", (f"the matched element {first.element_id} has no locator that finds it alone "
                                   "and no eligible replacement")
            sentence += f"; the matched element {first.element_id} scores {first.score}"
        return "removed", sentence
    first = ranked[0]
    clear = f"{first.element_id} is the clear choice: it scores {first.score}, "
    if len(ranked) == 1:
        return "locator_broken", clear + "and no other element is a candidate"
    second = ranked[1]
    lead = Decimal(str(first.score)) - Decimal(str(second.score))
    if lead >= Decimal(str(AMBIGUITY_MARGIN)):
        return "locator_broken", clear + f"at least {AMBIGUITY_MARGIN} above {second.element_id} ({second.score})"
    return "ambiguous", (f"no candidate is clearly best, so the tester must choose: {first.element_id} scores "
                         f"{first.score} and {second.element_id} scores {second.score} (a clear choice needs "
                         f"a lead of at least {AMBIGUITY_MARGIN})")


def _pairs(comparison: InspectionComparison) -> dict[str, str]:
    """Include changed pairs also when a stored comparison predates the complete pair map."""
    return {**{change.base.element_id: change.other.element_id for change in comparison.changed},
            **comparison.element_pairs}


def drift_entries(bundle: CodeBundle, plan: CasePlan, base: Inspection, new: Inspection,
                  comparison: InspectionComparison) -> list[DriftEntry]:
    """Explain each active member's observed locator and propose candidates when it drifted."""
    if (comparison.base_inspection_id, comparison.other_inspection_id) != (base.inspection_id, new.inspection_id):
        raise ValueError("comparison does not describe these inspections")
    if bundle.inspection_id != base.inspection_id:
        raise ValueError("code does not belong to the base inspection")
    if plan.inspection_id != base.inspection_id or bundle.plan_id != plan.plan_id:
        raise ValueError("plan does not belong to this code and base inspection")

    members = page_members(bundle)
    users = _case_users(bundle, plan, members)
    old_observed, observed = _Observations(base), _Observations(new)
    pairs = _pairs(comparison)
    removed = {item.element_id for item in comparison.removed}
    changes = {item.base.element_id: item for item in comparison.changed}
    entries = []
    for member in members:
        if not users[member.member]:
            continue
        old = old_observed.element(member.element_id)
        change = changes.get(old.element_id)
        evidence = list(change.details) if change else []
        partner = _partner(old, pairs.get(old.element_id), old.element_id in removed, change, observed, evidence)
        hits = observed.locators.get(locator_of(member.locator), {})
        candidates = []
        if partner and partner.element_id in hits and hits[partner.element_id].unique:
            status, count = "unchanged", 1
            evidence.append(f"{member.locator} still finds {partner.element_id} alone")
        else:
            count, sentence = _locator_count(member.locator, hits, change, old)
            if not any(line.startswith("the base's best locator ") and old.best_locator
                       and locator_of(old.best_locator.expression) == locator_of(member.locator)
                       for line in evidence):
                evidence.append(sentence)
            candidates = _rank(old, new, partner)
            status, reason = _choice(candidates)
            if (old.tag.lower() == "a" or old.role == "link") and status != "removed":
                ranked = eligible_candidates(candidates)
                if corroborated_link(old, base, new, ranked):
                    status = "locator_broken"
                    reason = (f"{ranked[0].element_id} leads on structure. Its accessible name matches "
                              "and its full same-site destination is unique in both inspections. Repeated names "
                              "require a stable test ID and matching context. Review the proposed locator.")
                else:
                    status = "ambiguous"
                    reason = ("The stale link needs a tester choice. Its identity could not be corroborated "
                              "by a unique accessible name and simple same-site href in both inspections.")
            evidence.append(reason)
        entries.append(DriftEntry(member=member.member, case_ids=users[member.member], old_element_id=old.element_id,
                                  old_locator=member.locator, status=status, candidates=candidates,
                                  old_locator_match_count=count, evidence=evidence))
    return entries


def classify_failures(entries: list[DriftEntry], results: list[TestResult]) -> dict[str, FailureClass]:
    """Classify failed tests using member drift first, then observed expectation mismatches."""
    drifted = {case for entry in entries if entry.status != "unchanged" for case in entry.case_ids}
    classes = {}
    for result in results:
        if result.case_id is None or result.outcome == "passed":
            continue
        if result.case_id in drifted:
            classes[result.case_id] = "page_change"
        elif (result.outcome == "failed" and result.expected is not None and result.actual is not None
              and result.expected != result.actual):
            classes[result.case_id] = "application_change"
        else:
            classes[result.case_id] = "unknown"
    return classes


def element_map(plan: CasePlan, bundle: CodeBundle, comparison: InspectionComparison,
                decisions: dict[str, str]) -> dict[str, str]:
    """Map referenced IDs across inspections, including struck cases and explicit tester decisions."""
    members = {member.member: member.element_id for member in page_members(bundle)}
    used = set(members.values())
    for case in plan.cases:
        used.update(item.element_id for item in (*case.steps, *case.expected_results) if item.element_id is not None)
    pairs = _pairs(comparison)
    if len(pairs) < len(comparison.changed) + comparison.unchanged_count:
        raise ValueError("missing unchanged element pairs; compare the stored inspections again before repair")
    overrides: dict[str, str] = {}
    for member, new_id in decisions.items():
        old_id = members[member]
        if old_id in overrides and overrides[old_id] != new_id:
            aliases = sorted(name for name in decisions if members[name] == old_id)
            raise ValueError(f"conflicting repair decisions for {old_id} across members {', '.join(aliases)}")
        overrides[old_id] = new_id
    pairs.update(overrides)
    return {old: new for old, new in pairs.items() if old in used and old != new}
