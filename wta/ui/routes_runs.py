"""Review approved test runs, results, feedback and model timing."""

from __future__ import annotations

from typing import Annotated
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse, HTMLResponse

from wta.codeshape import blocked_submit_field
from wta.models import CasePlan, Event, Inspection, ModelCall
from wta.protocols import HistoryServices, InvalidInput, NotFound, PlanServices, RunServices, Services
from wta.ui.page_route import FormDep, PageRoute, ServicesDep, first, is_htmx, redirect, render, reviewed_model_form
from wta.ui.view import build_meter

router = APIRouter(route_class=PageRoute)


def get_run_services() -> RunServices:
    from wta import services
    return services


def get_plan_services() -> PlanServices:
    from wta import services
    return services


def get_history_services() -> HistoryServices:
    from wta import services
    return services


RunDep = Annotated[RunServices, Depends(get_run_services)]
PlanDep = Annotated[PlanServices, Depends(get_plan_services)]
HistoryDep = Annotated[HistoryServices, Depends(get_history_services)]

OPEN = ("queued", "running")
ARTIFACT_EVENTS = {
    "plan_proposed": ("plan", "case_plan", "/plans"),
    "plan_revised": ("plan", "case_plan_revision", "/plans"),
    "code_generated": ("code", "codegen", "/code"),
}


def artifact_links(calls: list[ModelCall], events: list[Event], history: HistoryServices) -> dict[str, str]:
    """Link calls to the exact saved artifact versions, not to prospective subject IDs."""
    by_id = {call.call_id: call for call in calls}
    scopes = {(call.inspection_id, call.purpose) for call in calls}
    links = {}
    for event in events:
        shape = ARTIFACT_EVENTS.get(event.kind)
        if shape is None:
            continue
        kind, purpose, prefix = shape
        if (event.inspection_id, purpose) not in scopes:
            continue
        subject_id = event.detail[f"{kind}_id"]
        try:
            saved = history.get_version(subject_id, event.detail["version"])
        except NotFound:
            continue
        if saved.kind != kind or saved.inspection_id != event.inspection_id:
            continue
        ids = event.detail.get("call_ids", [saved.call_id]) if kind == "code" else [saved.call_id]
        if saved.call_id not in ids:
            continue
        for call_id in ids:
            call = by_id.get(call_id)
            if call is not None and call.inspection_id == saved.inspection_id and call.purpose == purpose:
                links[call_id] = f"{prefix}/{quote(subject_id, safe='')}?version={saved.version}"
    return links


def run_url(run_id: str) -> str:
    return f"/runs/{quote(run_id, safe='')}"


def navigate(request: Request, url: str):
    if is_htmx(request):
        return HTMLResponse("", headers={"HX-Redirect": url})
    return redirect(url)


@router.get("/runs")
def runs_page(request: Request, runs: RunDep, core: ServicesDep):
    rows = [(run, core.get_inspection(run.inspection_id)) for run in runs.list_runs()]
    return render(request, "runs.html", {"rows": rows, "config": core.get_config(), "active": "runs"})


def run_context(run_id: str, runs: RunServices, core: Services) -> dict:
    """Load the immutable approval and the run record, plus evidence when final."""
    run = runs.get_run(run_id)
    final = run.status not in OPEN
    feedback = runs.list_feedback(run_id) if final else []
    latest = {item.case_id: item.verdict for item in feedback}
    return {"run": run, "final": final, "approval": runs.get_run_approval(run.approval_id),
            "inspection": core.get_inspection(run.inspection_id), "config": core.get_config(),
            "lines": runs.run_progress(run_id), "results": runs.list_results(run_id) if final else [],
            "feedback": feedback, "decisions": latest, "has_revision": "revise" in latest.values(), "active": "runs"}


def field_only_validity(plan: CasePlan, inspection: Inspection, case_ids: list[str]) -> dict[str, list[tuple[str, str]]]:
    labels = {element.element_id: element.accessible_name or element.label_text or element.element_id
              for element in inspection.elements}
    return {
        case.case_id: [(labels.get(result.element_id, result.element_id), result.expected)
                       for result in case.expected_results if result.element_id]
        for case in plan.cases
        if case.case_id in case_ids and case.status == "active"
        and any(step.action == "fill" for step in case.steps)
        and all(step.action in {"goto", "fill"} for step in case.steps)
        and all(result.kind == "field_validity" for result in case.expected_results)
    }


@router.get("/runs/{run_id}")
def run_page(request: Request, run_id: str, runs: RunDep, core: ServicesDep, history: HistoryDep, plans: PlanDep,
             revision_call: str = "",
             reviewed_feedback: str = ""):
    context = run_context(run_id, runs, core)
    run = context["run"]
    if reviewed_feedback:
        receipt = next((e.detail for e in core.list_events(run.inspection_id)
                        if e.kind == "plan_revision_unchanged" and e.detail.get("call_id") == reviewed_feedback
                        and e.detail.get("run_id") == run_id and e.detail.get("plan_id") == run.plan_id), None)
        if receipt is None:
            raise NotFound("No feedback review for this run.")
        return render(request, "error.html", {
            "title": "Plan unchanged", "message": f"Reviewed plan version {receipt['version']}. {receipt['notice']}",
            "review_plan_id": run.plan_id, "review_run_id": run_id,
        })
    try:
        original = history.get_version(run.plan_id, 1)
    except NotFound:
        context["business_feature"] = False
    else:
        context["business_feature"] = original.kind == "plan" and "feature_source" in original.content
    if context["final"]:
        try:
            approved_plan = plans.get_plan(run.plan_id, run.plan_version)
        except NotFound:
            pass  # Historical results and images are still available without the plan.
        else:
            context["review_cases"] = {case.case_id: case for case in approved_plan.cases}
            submitters = {el.element_id for el in context["inspection"].elements
                          if el.attributes.get("type", "").lower() == "submit"}
            context["form_cases"] = {
                case.case_id for case in approved_plan.cases
                if any(step.action == "fill" or step.element_id in submitters for step in case.steps)
            }
            context["rejection_checks"] = {
                case.case_id for case in approved_plan.cases if blocked_submit_field(case, approved_plan.goal)
            }
            context["field_only_validity"] = field_only_validity(approved_plan, context["inspection"], run.case_ids)
    if revision_call:
        failure = next((call for call in core.list_model_calls(run.inspection_id)
                        if call.call_id == revision_call and call.purpose == "case_plan_revision"
                        and call.subject_id == run.plan_id and call.payload is None), None)
        if failure is None:
            raise NotFound("No failed revision call for this run's plan.")
        context["revision_failure"] = failure
    return render(request, "run.html", context)


@router.get("/ui/runs/{run_id}/progress")
def progress(request: Request, run_id: str, runs: RunDep):
    run = runs.get_run(run_id)
    final = run.status not in OPEN
    return render(request, "partials/run_progress.html",
                  {"run": run, "final": final, "lines": runs.run_progress(run_id)},
                  headers={"HX-Refresh": "true"} if final else {})


@router.get("/ui/runs/{run_id}/files/{relative:path}")
def run_file(run_id: str, relative: str, runs: RunDep):
    """Serve only recorded evidence, never arbitrary files or executable HTML."""
    results = runs.list_results(run_id)
    screenshots = {path for result in results for path in result.screenshot_paths}
    traces = {result.trace_path for result in results if result.trace_path}
    if relative not in screenshots | traces:
        raise NotFound("No such run evidence.")
    path = runs.run_file(run_id, relative)
    if relative in screenshots:
        return FileResponse(path, media_type="image/png", headers={"X-Content-Type-Options": "nosniff"})
    return FileResponse(path, media_type="application/zip", filename=path.name,
                        headers={"X-Content-Type-Options": "nosniff"})


@router.post("/ui/runs/{run_id}/feedback")
def feedback(request: Request, run_id: str, form: FormDep, runs: RunDep):
    verdict, note = first(form, "verdict"), first(form, "note").strip()
    if verdict not in ("accept", "revise") or (verdict == "revise" and not note):
        raise InvalidInput("Choose Looks right or Needs revision, with a note for revision.")
    runs.give_feedback(run_id, first(form, "case_id"), verdict, note)
    return navigate(request, run_url(run_id))


@router.post("/ui/runs/{run_id}/revise", dependencies=[Depends(reviewed_model_form)])
def revise(request: Request, run_id: str, runs: RunDep, plans: PlanDep):
    """Redirect after the model operation so refreshing cannot create another plan version."""
    run = runs.get_run(run_id)
    try:
        result = plans.revise_plan(run.plan_id, run_id)
        if result.notice:
            return navigate(request, f"{run_url(run_id)}?{urlencode({'reviewed_feedback': result.call.call_id})}")
    except InvalidInput as exc:
        return render(request, "error.html", {
            "title": "Review the plan before revising", "message": str(exc), "review_plan_id": run.plan_id,
            "review_run_id": run_id,
        }, status_code=422)
    if result.plan_id is not None and result.version is not None:
        return navigate(request, f"/plans/{quote(result.plan_id, safe='')}?version={result.version}")
    return navigate(request, f"{run_url(run_id)}?{urlencode({'revision_call': result.call.call_id})}#feedback")


@router.get("/ui/runs/{run_id}/rerun")
def rerun(request: Request, run_id: str, runs: RunDep, case_ids: Annotated[list[str] | None, Query()] = None):
    run = runs.get_run(run_id)
    if run.status in OPEN or not case_ids or len(set(case_ids)) != len(case_ids) or not set(case_ids) <= set(run.case_ids):
        raise InvalidInput("Choose distinct cases from a finished run.")
    query = urlencode([("case_ids", case_id) for case_id in case_ids])
    previous = runs.get_run_approval(run.approval_id)
    if set(previous.feedback_case_ids).intersection(case_ids):
        query += "&" + urlencode({"feedback_from": previous.approval_id})
    return navigate(request, f"/code/{quote(run.code_id, safe='')}?{query}#run-approval")


@router.get("/ui/inspections/{inspection_id}/timing")
def inspection_timing(request: Request, inspection_id: str, history: HistoryDep, core: ServicesDep):
    summary = history.timing_summary(inspection_id)
    return render(request, "partials/timing.html", {"summary": summary,
                  "calls": core.list_model_calls(inspection_id), "config": core.get_config(),
                  "standalone": not is_htmx(request)})


@router.get("/ui/usage/phase2")
def usage_phase2(request: Request, core: ServicesDep):
    return render(request, "partials/usage_phase2.html",
                  {"meter": build_meter(core.usage_summary())})
