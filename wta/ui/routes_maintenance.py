"""Maintenance review and immutable version history, through service dependencies."""
from __future__ import annotations

from typing import Annotated
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from wta.models import DriftReport, RepairApplyResult
from wta.protocols import HistoryServices, InvalidInput, MaintenanceServices, PlanServices, RunServices, Services
from wta.ui.page_route import FormDep, PageRoute, ServicesDep, first, is_htmx, redirect, render
from wta.ui.view import progress_context

router = APIRouter(route_class=PageRoute)


def get_maintenance_services() -> MaintenanceServices:
    """Use the maintenance service boundary."""
    from wta import services
    return services


def get_history_services() -> HistoryServices:
    """Use the version history service boundary."""
    from wta import services
    return services


def get_run_services() -> RunServices:
    """Read the reviewed code bundle."""
    from wta import services
    return services


def get_plan_services() -> PlanServices:
    """Read the repaired plan's active cases."""
    from wta import services
    return services


MaintenanceDep = Annotated[MaintenanceServices, Depends(get_maintenance_services)]
HistoryDep = Annotated[HistoryServices, Depends(get_history_services)]
RunDep = Annotated[RunServices, Depends(get_run_services)]
PlanDep = Annotated[PlanServices, Depends(get_plan_services)]


def maintenance_url(code_id: str, **query: str) -> str:
    path = f"/code/{quote(code_id, safe='')}/maintenance"
    return path + ("?" + urlencode(query) if query else "")


def versions_url(subject_id: str) -> str:
    return f"/versions/{quote(subject_id, safe='')}"


def navigate(request: Request, url: str):
    """A successful form navigates, regardless of whether htmx submitted it."""
    if is_htmx(request):
        return HTMLResponse("", headers={"HX-Redirect": url})
    return redirect(url)


def required(form: dict[str, list[str]], field: str) -> str:
    values = form.get(field, [])
    if len(values) != 1 or not values[0].strip():
        raise InvalidInput(f"Choose one {field.replace('_', ' ')}.")
    return values[0]


def number(value: str) -> int:
    try:
        result = int(value)
    except ValueError as exc:
        raise InvalidInput("Choose a positive version number.") from exc
    if result < 1:
        raise InvalidInput("Choose a positive version number.")
    return result


def report_for(maintenance: MaintenanceServices, code_id: str, report_id: str) -> DriftReport:
    report = maintenance.get_drift_report(report_id)
    if report.code_id != code_id:
        raise InvalidInput("Choose a drift report for this code bundle.")
    return report


def report_context(report: DriftReport, maintenance: MaintenanceServices, core: Services,
                   history: HistoryServices, runs: RunServices) -> dict:
    """Read persisted proposals and decisions; do not make decisions on a page visit."""
    bundle = runs.get_code(report.code_id, report.code_version)
    current = (history.get_version(report.code_id).version == report.code_version
               and history.get_version(bundle.plan_id).version == bundle.plan_version)
    proposals = maintenance.list_repair_proposals(report.report_id)
    decisions = maintenance.list_repair_decisions(report.report_id)
    observation = core.get_inspection(report.new_inspection_id)
    by_element = {element.element_id: element for element in observation.elements}
    changed = []
    unchanged = []
    for entry in report.entries:
        if entry.status == "unchanged":
            unchanged.append(entry)
            continue
        attempts = [p for p in proposals if p.member == entry.member]
        choices = [d for d in decisions if d.member == entry.member]
        proposal = attempts[-1] if attempts else None
        final = next((d for d in choices if d.decision != "refused"), None)
        pending = proposal is not None and not any(d.proposal_id == proposal.proposal_id for d in choices)
        selected = next((c for c in entry.candidates if proposal and c.element_id == proposal.new_element_id), None)
        eligible = (maintenance.eligible_repair_candidates(report.report_id, entry.member)
                    if entry.status in ("ambiguous", "locator_broken") else [])
        changed.append(dict(entry=entry, attempts=attempts, choices=choices, final=final,
                            proposal=proposal, pending=pending, selected=selected,
                            eligible={c.element_id for c in eligible}))
    return dict(report=report, changed=changed, unchanged=unchanged, by_element=by_element,
                current=current, can_apply=current and bool(changed) and all(row["final"] for row in changed))


def rescan_context(code_id: str, runs: RunServices, history: HistoryServices) -> dict:
    """A repair writes both versions. Only offer it for a code bundle bound to the latest plan."""
    bundle = runs.get_code(code_id)
    latest = history.get_version(bundle.plan_id).version
    return dict(rescan_bundle=bundle, latest_plan_version=latest, aligned=latest == bundle.plan_version)


@router.get("/code/{code_id}/maintenance")
def maintenance_page(request: Request, code_id: str, maintenance: MaintenanceDep, history: HistoryDep,
                     runs: RunDep, plans: PlanDep, core: ServicesDep, inspection: str = "", report: str = "", applied: str = ""):
    scope = rescan_context(code_id, runs, history)
    bundle = scope["rescan_bundle"]
    context = dict(code_id=code_id, config=core.get_config(), bundle=bundle, progress=None,
                   report=None, result=None, apply_error="", rerun_url="", **scope)
    if applied:
        saved_report = report_for(maintenance, code_id, applied)
        # The event records a completed apply, not just a plan append. A partial CAS cannot create a result page.
        event = next((e for e in core.list_events(saved_report.new_inspection_id)
                      if e.kind == "repairs_applied" and e.detail.get("report_id") == applied
                      and e.detail.get("code_id") == code_id), None)
        if event is None:
            raise InvalidInput("No completed repair was recorded for this drift report.")
        detail = event.detail
        result = RepairApplyResult(plan_version=detail["plan_version"], code_version=detail["code_version"],
                                   check=runs.check_code(code_id, detail["code_version"]),
                                   affected_case_ids=detail["affected_case_ids"])
        patched = runs.get_code(code_id, result.code_version)
        active = {c.case_id for c in plans.get_plan(patched.plan_id, result.plan_version).cases if c.status == "active"}
        affected = [cid for cid in result.affected_case_ids if cid in active]
        url = ""
        if affected:
            query = urlencode([("version", result.code_version), *(("case_ids", cid) for cid in affected)])
            url = f"/code/{quote(code_id, safe='')}?{query}#run-approval"
        can_rerun = (result.check.ok and history.get_version(code_id).version == result.code_version
                     and history.get_version(patched.plan_id).version == result.plan_version)
        context.update(bundle=patched, result=result, rerun_url=url, active_affected=affected, can_rerun=can_rerun,
                       result_report_url=maintenance_url(code_id, report=applied))
    elif report:
        context.update(report_context(report_for(maintenance, code_id, report), maintenance, core, history, runs))
    elif inspection:
        observation = core.get_inspection(inspection)
        if observation.parent_inspection_id != bundle.inspection_id:
            raise InvalidInput("Choose a rescan of this code's inspection.")
        context["progress"] = progress_context(observation, core.get_progress(inspection))
    return render(request, "maintenance.html", context)


@router.post("/ui/code/{code_id}/maintenance/rescan")
def rescan(request: Request, code_id: str, maintenance: MaintenanceDep, runs: RunDep, history: HistoryDep):
    if not rescan_context(code_id, runs, history)["aligned"]:
        return navigate(request, maintenance_url(code_id))
    inspection = maintenance.rescan_for_code(code_id)
    return navigate(request, maintenance_url(code_id, inspection=inspection))


@router.post("/ui/code/{code_id}/maintenance/compare")
def compare(request: Request, code_id: str, form: FormDep, maintenance: MaintenanceDep,
            runs: RunDep, core: ServicesDep, history: HistoryDep):
    inspection = required(form, "inspection")
    scope = rescan_context(code_id, runs, history)
    if not scope["aligned"]:
        return navigate(request, maintenance_url(code_id))
    if core.get_inspection(inspection).parent_inspection_id != scope["rescan_bundle"].inspection_id:
        raise InvalidInput("Choose a rescan of this code's inspection.")
    report = maintenance.make_drift_report(code_id, inspection)
    # A clear replacement may be proposed automatically, but it is never approved automatically.
    for entry in report.entries:
        if entry.status == "locator_broken":
            maintenance.propose_repair(report.report_id, entry.member)
    return navigate(request, maintenance_url(code_id, report=report.report_id))


@router.post("/ui/code/{code_id}/maintenance/{report_id}/choose")
def choose(request: Request, code_id: str, report_id: str, form: FormDep, maintenance: MaintenanceDep):
    report_for(maintenance, code_id, report_id)
    member = required(form, "member")
    choice = required(form, "choice")
    if choice == "none":
        maintenance.mark_unrepairable(report_id, member, required(form, "reason"))
    else:
        maintenance.propose_repair(report_id, member, None if choice == "clear" else choice)
    return navigate(request, maintenance_url(code_id, report=report_id))


@router.post("/ui/code/{code_id}/maintenance/{report_id}/decide")
def decide(request: Request, code_id: str, report_id: str, form: FormDep, maintenance: MaintenanceDep):
    report_for(maintenance, code_id, report_id)
    proposal_id = required(form, "proposal_id")
    if not any(p.proposal_id == proposal_id for p in maintenance.list_repair_proposals(report_id)):
        raise InvalidInput("Choose a proposal from this drift report.")
    decision = required(form, "decision")
    if decision == "approved":
        maintenance.decide_repair(proposal_id, "approved")
    elif decision == "refused":
        maintenance.decide_repair(proposal_id, "refused", required(form, "reason"))
    else:
        raise InvalidInput("Choose approval or refusal.")
    return navigate(request, maintenance_url(code_id, report=report_id))


@router.post("/ui/code/{code_id}/maintenance/{report_id}/apply")
def apply(request: Request, code_id: str, report_id: str, maintenance: MaintenanceDep, history: HistoryDep,
          runs: RunDep, core: ServicesDep):
    report = report_for(maintenance, code_id, report_id)
    bundle = runs.get_code(code_id, report.code_version)
    context = dict(code_id=code_id, config=core.get_config(), bundle=bundle, progress=None,
                   report=None, result=None, apply_error="", rerun_url="")
    try:
        maintenance.apply_repairs(report_id)
    except InvalidInput as exc:
        plan_saved = any(v.origin == "repair" and v.note == report_id for v in history.list_versions(bundle.plan_id))
        code_saved = any(v.origin == "repair" and v.note == report_id for v in history.list_versions(code_id))
        if plan_saved and not code_saved:
            context["apply_error"] = ("The repair plan was saved, but no repaired code was saved by this attempt. "
                                      "Generate code for the latest plan before starting a fresh drift review. " + str(exc))
        else:
            context["apply_error"] = str(exc)
        context.update(report_context(report, maintenance, core, history, runs))
        context.update(rescan_context(code_id, runs, history))
        return render(request, "maintenance.html", context, status_code=422)
    return navigate(request, maintenance_url(code_id, applied=report_id))


@router.get("/versions/{subject_id}")
def versions(request: Request, subject_id: str, history: HistoryDep, core: ServicesDep,
             from_version: str = "", to_version: str = "", restored: str = ""):
    items = history.list_versions(subject_id)
    latest = items[-1]
    old = number(from_version) if from_version else items[max(0, len(items) - 2)].version
    new = number(to_version) if to_version else latest.version
    if bool(from_version) != bool(to_version):
        raise InvalidInput("Choose both versions to compare.")
    diff = history.diff_versions(subject_id, old, new) if from_version else None
    restored_version = history.get_version(subject_id, number(restored)) if restored else None
    return render(request, "versions.html", dict(config=core.get_config(), subject_id=subject_id, items=items,
                                                  latest=latest, old=old, new=new, diff=diff, restored=restored_version))


@router.post("/ui/versions/{subject_id}/restore")
def restore(request: Request, subject_id: str, form: FormDep, history: HistoryDep):
    version = number(required(form, "version"))
    restored = history.restore_version(subject_id, version, first(form, "note"))
    return navigate(request, versions_url(subject_id) + "?" + urlencode({"restored": restored.version}))
