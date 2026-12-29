"""Evidence-backed maintenance of stored tests, without a model call.

The tester explicitly decides each drifted member. The repair check runs on both
in-memory artifacts before automatic plan approval or any artifact version write.
"""

from __future__ import annotations

import ast
import importlib
import re
import secrets
import threading
from types import ModuleType
from typing import Literal, Optional
from urllib.parse import urlsplit

from wta.checks.intent import check_repair_intent
from wta.codeshape import content_hash, render_code_text, render_plan_text
from wta.maintenance.drift import classify_failures, drift_entries, element_map, eligible_candidates
from wta.maintenance.patch import page_members, patch_member, remap_plan, remove_member
from wta.models import (
    CasePlan, CodeBundle, CodeFile, DriftEntry, DriftReport, InspectionComparison,
    PlanApproval, RepairApplyResult, RepairCandidate, RepairDecision, RepairProposal,
)
from wta.plan_grounding import start_state_note
from wta.protocols import InvalidInput, NotFound

_lock = threading.RLock()


def _core() -> ModuleType:
    """The core services, imported when needed to avoid an import cycle."""
    return importlib.import_module("wta.services")


def _id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(12)}"


def _event(kind: str, report: DriftReport, **details: object) -> None:
    _core().get_store().add_event(kind, report.new_inspection_id, {
        "report_id": report.report_id, "code_id": report.code_id, **details,
    })


def rescan_for_code(code_id: str) -> str:
    """Inspect the code's page again, with the same scope and parent."""
    core = _core()
    bundle = core.get_code(code_id)
    base = core.get_inspection(bundle.inspection_id)
    inspection_id = core.start_inspection(base.url, base.scope, headed=False,
                                         parent_inspection_id=base.inspection_id)
    core.get_store().add_event("maintenance_rescan", inspection_id, {"code_id": code_id})
    return inspection_id


def _comparison(base_id: str, new_id: str) -> InspectionComparison:
    core = _core()
    comparison = core.compare(base_id, new_id)
    if not comparison.element_pairs:
        # Stored comparisons before the full pair map omit unchanged identities.
        comparison = core.compare_inspections(core.get_inspection(base_id), core.get_inspection(new_id))
    return comparison


def make_drift_report(code_id: str, new_inspection_id: str) -> DriftReport:
    """Compare the exact code version and a completed inspection of the same page."""
    core = _core()
    version = core.get_version(code_id)
    bundle = core.get_code(code_id, version.version)
    base = core.get_inspection(bundle.inspection_id)
    new = core.get_inspection(new_inspection_id)
    if new.status != "done" or urlsplit(base.url).path != urlsplit(new.url).path:
        raise InvalidInput("Choose a finished inspection of the same page path.")
    plan = core.get_plan(bundle.plan_id, bundle.plan_version)
    try:
        entries = drift_entries(bundle, plan, base, new, _comparison(base.inspection_id, new_inspection_id))
    except ValueError as error:
        raise InvalidInput(str(error)) from error
    # A case ID can recur after edits, repairs and restores. Never attribute
    # another version's outcome to this comparison, even for identical text.
    runs = core.list_runs(code_id=code_id, inspection_id=bundle.inspection_id)
    run = next((r for r in runs if r.status == "done" and r.code_id == code_id
                and r.code_version == version.version and r.inspection_id == bundle.inspection_id
                and r.plan_id == bundle.plan_id and r.plan_version == bundle.plan_version), None)
    results = core.list_results(run.run_id) if run else []
    report = DriftReport(report_id=_id("drift"), code_id=code_id, code_version=version.version,
                         base_inspection_id=base.inspection_id, new_inspection_id=new_inspection_id,
                         entries=entries, case_classes=classify_failures(entries, results),
                         source_run_id=run.run_id if run else None,
                         created_at=core.now_iso())
    core.get_store().add_drift_report(report)
    _event("drift_report_created", report, code_version=version.version)
    return report


def get_drift_report(report_id: str) -> DriftReport:
    """One stored drift report."""
    report = _core().get_store().get_drift_report(report_id)
    if report is None:
        raise NotFound(f"No drift report with ID {report_id}.")
    return report


def list_repair_proposals(report_id: str) -> list[RepairProposal]:
    """The persisted proposals for one existing drift report, in stored order."""
    get_drift_report(report_id)
    return _core().get_store().list_repair_proposals(report_id)


def list_repair_decisions(report_id: str) -> list[RepairDecision]:
    """The persisted tester decisions for one existing drift report, in stored order."""
    get_drift_report(report_id)
    return _core().get_store().list_repair_decisions(report_id)


def eligible_repair_candidates(report_id: str, member: str) -> list[RepairCandidate]:
    """Candidates that the repair service would accept for this report member."""
    report = get_drift_report(report_id)
    entry = next((item for item in report.entries if item.member == member), None)
    if entry is None:
        raise NotFound(f"No drift entry for member {member} in report {report_id}.")
    return eligible_candidates(entry.candidates) if entry.status != "unchanged" else []


def _entry(report: DriftReport, member: str) -> DriftEntry:
    entries = [item for item in report.entries if item.member == member]
    if len(entries) != 1 or entries[0].status == "unchanged":
        raise InvalidInput("Choose one drifted page-object member from this report.")
    return entries[0]


def _current(report: DriftReport) -> tuple[CasePlan, CodeBundle]:
    """A report is valid only for its exact latest code and plan versions."""
    core = _core()
    code = core.get_version(report.code_id)
    if code.version != report.code_version:
        raise InvalidInput("Code changed since this drift report. Rescan again.")
    bundle = core.get_code(report.code_id, report.code_version)
    if core.get_version(bundle.plan_id).version != bundle.plan_version:
        raise InvalidInput("Plan changed since this code was generated. Review the latest plan.")
    return core.get_plan(bundle.plan_id, bundle.plan_version), bundle


def _decisions(report: DriftReport) -> list[RepairDecision]:
    return _core().get_store().list_repair_decisions(report.report_id)


def propose_repair(report_id: str, member: str, element_id: Optional[str] = None) -> RepairProposal:
    """Propose an eligible observed locator; an ambiguous entry needs a tester choice."""
    with _lock:
        core = _core()
        store = core.get_store()
        report = get_drift_report(report_id)
        plan, bundle = _current(report)
        entry = _entry(report, member)
        candidates = eligible_candidates(entry.candidates)
        if not candidates or entry.status == "removed":
            raise InvalidInput("There is no eligible replacement for this member.")
        if entry.status == "ambiguous":
            selected = [item for item in candidates if item.element_id == element_id]
            if len(selected) != 1:
                raise InvalidInput("Choose exactly one eligible candidate for this ambiguous member.")
            candidate = selected[0]
        else:
            candidate = candidates[0]
            if element_id is not None and element_id != candidate.element_id:
                raise InvalidInput("Choose the clear eligible candidate shown in the drift report.")
        previous = [p for p in store.list_repair_proposals(report_id) if p.member == member]
        if len(previous) >= 2:
            raise InvalidInput("attempt limit reached")
        decisions = [d for d in _decisions(report) if d.member == member]
        if any(d.decision != "refused" for d in decisions):
            raise InvalidInput("This member already has a final repair decision.")
        if previous and not any(d.proposal_id == previous[-1].proposal_id for d in decisions):
            raise InvalidInput("Decide the current proposal before requesting another.")
        mapped = {entry.old_element_id: candidate.element_id}
        try:
            patched = patch_member(bundle, member, candidate.locator, candidate.element_id)
            repaired = remap_plan(plan, mapped, report.new_inspection_id, {})
            intent = check_repair_intent(plan, bundle, repaired, patched, mapped)
        except ValueError as error:
            raise InvalidInput(str(error)) from error
        proposal = RepairProposal(
            proposal_id=_id("proposal"), report_id=report_id, member=member, attempt=len(previous) + 1,
            old_element_id=entry.old_element_id, new_element_id=candidate.element_id,
            old_locator=entry.old_locator, new_locator=candidate.locator, intent=intent,
            created_at=core.now_iso(),
        )
        store.add_repair_proposal(proposal)
        _event("repair_proposed", report, member=member, proposal_id=proposal.proposal_id, attempt=proposal.attempt)
        return proposal


def _record_decision(report: DriftReport, member: str, proposal_id: Optional[str],
                     decision: str, reason: str) -> RepairDecision:
    core = _core()
    recorded = RepairDecision(decision_id=_id("decision"), report_id=report.report_id, member=member,
                              proposal_id=proposal_id, decision=decision, reason=reason.strip(),
                              decided_at=core.now_iso())
    core.get_store().add_repair_decision(recorded)
    _event("repair_decided", report, member=member, proposal_id=proposal_id,
           decision_id=recorded.decision_id, decision=decision)
    return recorded


def decide_repair(
    proposal_id: str, decision: Literal["approved", "refused"], reason: str = ""
) -> RepairDecision:
    """Accept or refuse one pending proposal, with a reason for refusal."""
    with _lock:
        if decision not in ("approved", "refused") or (decision == "refused" and not reason.strip()):
            raise InvalidInput("Approve or refuse the proposal; refusal needs a reason.")
        proposal = _core().get_store().get_repair_proposal(proposal_id)
        if proposal is None:
            raise NotFound(f"No repair proposal with ID {proposal_id}.")
        report = get_drift_report(proposal.report_id)
        _current(report)
        _entry(report, proposal.member)
        for old in _decisions(report):
            if old.member == proposal.member and (old.proposal_id == proposal_id or old.decision != "refused"):
                raise InvalidInput("This proposal or member already has a decision.")
        return _record_decision(report, proposal.member, proposal_id, decision, reason)


def mark_unrepairable(report_id: str, member: str, reason: str) -> RepairDecision:
    """Record that no candidate preserves this member's intent."""
    with _lock:
        if not reason.strip():
            raise InvalidInput("A reason is required when a member cannot be repaired.")
        report = get_drift_report(report_id)
        _current(report)
        _entry(report, member)
        if any(d.member == member and d.decision != "refused" for d in _decisions(report)):
            raise InvalidInput("This member already has a final repair decision.")
        return _record_decision(report, member, None, "unrepairable", reason)


def _resolved(report: DriftReport) -> dict[str, tuple[RepairDecision, Optional[RepairProposal]]]:
    """Require one explicit final decision per drifted member; refused proposals never apply."""
    store = _core().get_store()
    proposals = {p.proposal_id: p for p in store.list_repair_proposals(report.report_id)}
    entries = {e.member: e for e in report.entries if e.status != "unchanged"}
    resolved: dict[str, tuple[RepairDecision, Optional[RepairProposal]]] = {}
    seen = set()
    for decision in _decisions(report):
        member = decision.member
        if member not in entries or member in resolved or decision.proposal_id in seen:
            raise InvalidInput("Duplicate or conflicting repair decisions.")
        proposal = proposals.get(decision.proposal_id)
        if decision.decision == "unrepairable":
            if decision.proposal_id is not None or not decision.reason.strip():
                raise InvalidInput("Invalid unrepairable decision.")
        else:
            if proposal is None or proposal.report_id != report.report_id or proposal.member != member:
                raise InvalidInput("Repair decision does not belong to this report and member.")
            seen.add(decision.proposal_id)
            if decision.decision == "refused":
                continue
        resolved[member] = (decision, proposal)
    if resolved.keys() != entries.keys():
        raise InvalidInput("Approve a repair or mark every drifted member unrepairable first.")
    return resolved


def _drop_tests(bundle: CodeBundle, struck: dict[str, str]) -> CodeBundle:
    """Delete the complete test functions of newly struck cases without rewriting other text."""
    files = []
    for item in bundle.files:
        if item.role != "spec":
            files.append(item)
            continue
        lines = item.text.split("\n")
        for node in reversed(ast.parse(item.text).body):
            if isinstance(node, ast.FunctionDef):
                match = re.match(r"test_(c[0-9]{2})_", node.name)
                if match and match[1] in struck:
                    start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
                    del lines[start - 1:node.end_lineno]
        files.append(CodeFile(path=item.path, role=item.role, text="\n".join(lines)))
    return CodeBundle(**{**dict(bundle), "files": files})


def _check_distinct_elements(plan: CasePlan, report: DriftReport, mapped: dict[str, str]) -> None:
    """Independent original controls must not collapse into one replacement.

    Include active plan references and the members used by active tests. An omitted
    map entry is an identity mapping; an empty target is explicitly unrepairable.
    Group by original element, not member name, so existing aliases and swaps
    of capture IDs continue to work.
    """
    original_ids = {entry.old_element_id for entry in report.entries}
    for case in plan.cases:
        if case.status == "active":
            original_ids.update(item.element_id for item in (*case.steps, *case.expected_results)
                                if item.element_id is not None)
    seen: dict[str, str] = {}
    for old_id in sorted(original_ids):
        target = mapped.get(old_id, old_id)
        if not target:
            continue
        if target in seen:
            raise InvalidInput(
                f"Conflicting repair decisions: distinct controls {seen[target]} and {old_id} "
                f"would both target {target}. Choose distinct replacements or mark one "
                "unrepairable in a fresh report."
            )
        seen[target] = old_id



def _artifacts(report: DriftReport, plan: CasePlan, bundle: CodeBundle) -> tuple[CasePlan, CodeBundle, list[str]]:
    """Build both artifacts in memory. Comparing the inspections records an audit event."""
    resolved = _resolved(report)
    by_member = {e.member: e for e in report.entries}
    choices = {m: p.new_element_id if p else "" for m, (_, p) in resolved.items()}
    comparison = _comparison(report.base_inspection_id, report.new_inspection_id)
    mapped = element_map(plan, bundle, comparison, choices)
    _check_distinct_elements(plan, report, mapped)
    struck: dict[str, str] = {}
    affected = set()
    repaired = bundle
    for member in page_members(bundle):
        entry = by_member.get(member.member)
        if member.member in resolved:
            decision, proposal = resolved[member.member]
            affected.update(entry.case_ids)
            if proposal is None:
                repaired = remove_member(repaired, member.member)
                for case_id in entry.case_ids:
                    struck[case_id] = "; ".join(filter(None, (struck.get(case_id), decision.reason)))
                continue
            # Recheck the stored proposal against the report's observed candidates.
            if not any(c.element_id == proposal.new_element_id and c.locator == proposal.new_locator
                       for c in eligible_candidates(entry.candidates)):
                raise InvalidInput("The approved proposal is not an eligible observed candidate.")
            repaired = patch_member(repaired, member.member, proposal.new_locator, proposal.new_element_id)
        else:
            target = mapped.get(member.element_id, member.element_id)
            if entry is not None and target != comparison.element_pairs.get(member.element_id):
                raise InvalidInput("Conflicting repair decisions for aliases of an unchanged member.")
            if member.element_id not in mapped:
                continue
            if target:
                repaired = patch_member(repaired, member.member, member.locator, mapped[member.element_id])
            else:
                repaired = remove_member(repaired, member.member)
    updated_plan = remap_plan(plan, mapped, report.new_inspection_id, struck)
    repaired = _drop_tests(repaired, struck)
    repaired = CodeBundle(**{**dict(repaired), "inspection_id": report.new_inspection_id,
                             "plan_version": bundle.plan_version + 1})
    intent = check_repair_intent(plan, bundle, updated_plan, repaired, mapped)
    if not intent.ok:
        raise InvalidInput("; ".join(issue.message for issue in intent.issues))
    return updated_plan, repaired, [case.case_id for case in plan.cases if case.case_id in affected]


def apply_repairs(report_id: str) -> RepairApplyResult:
    """Check repair intent before writing the approved plan and code as new versions."""
    with _lock:
        core = _core()
        store = core.get_store()
        report = get_drift_report(report_id)
        plan, bundle = _current(report)
        for inspection_id in (report.base_inspection_id, report.new_inspection_id):
            if note := start_state_note(core.get_inspection(inspection_id), plan):
                raise InvalidInput(note)
        # The comparison also records an event. Keep it and every repair write together.
        with store.repair_transaction():
            try:
                updated, repaired, affected = _artifacts(report, plan, bundle)
            except ValueError as error:
                raise InvalidInput(str(error)) from error
            # Recheck both parents while no other writer can change them.
            _current(report)
            plan_version = store.add_version(
                plan.plan_id, "plan", updated.inspection_id, "repair", updated.model_dump(mode="json"),
                content_hash(render_plan_text(updated)), expected_parent=bundle.plan_version, note=report_id,
            )
            approval = PlanApproval(approval_id=_id("approval"), plan_id=plan.plan_id, version=plan_version.version,
                                    content_hash=plan_version.content_hash, basis="repair", report_id=report_id,
                                    approved_at=core.now_iso())
            store.add_plan_approval(approval)
            _event("plan_repair_approved", report, plan_id=plan.plan_id, version=plan_version.version)
            code_version = store.add_version(
                bundle.code_id, "code", repaired.inspection_id, "repair", repaired.model_dump(mode="json"),
                content_hash(render_code_text(repaired)), expected_parent=report.code_version, note=report_id,
            )
            check = core.check_code(bundle.code_id, code_version.version)
            _event("repairs_applied", report, plan_version=plan_version.version, code_version=code_version.version,
                   affected_case_ids=affected, check_ok=check.ok)
            return RepairApplyResult(plan_version=plan_version.version, code_version=code_version.version,
                                     check=check, affected_case_ids=affected)
