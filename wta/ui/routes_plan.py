"""Pages and form handlers for reviewing test plans and generated code."""

from __future__ import annotations

from itertools import zip_longest
from typing import Annotated, get_args
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from wta.case_count import case_count_note, requested_case_count
from wta.codeshape import blocked_submit_field, marker_question_case, result_groups
from wta.form_feedback import feedback_messages, required_feedback, suggested_feedback
from wta.models import (
    PAGE_KINDS, ArtifactVersion, CasePlan, CaseStep, ExpectationKind, ExpectedResult,
    ModelCall, StepAction, TestCase, plan_question_applies,
)
from wta.clarification_review import deferred_questions as match_deferred_questions, scope_unknown_answers, unresolved_answers
from wta.plan_grounding import approval_blockers, start_state_note
from wta.submission_repair import reviewed_block_plan
from wta.native_email_scope import native_email_choice
from wta.protocols import HistoryServices, InvalidInput, NotFound, PlanServices, RunServices, Services
from wta.ui.page_route import FormDep, PageRoute, ServicesDep, first, is_htmx, redirect, render, reviewed_model_form

router = APIRouter(route_class=PageRoute)


def get_plan_services() -> PlanServices:
    """Use the plan service boundary."""
    from wta import services
    return services


def get_history_services() -> HistoryServices:
    """Read immutable versions at the history boundary."""
    from wta import services
    return services


def get_run_services() -> RunServices:
    """Use the generated-code and run service boundary."""
    from wta import services
    return services


PlanDep = Annotated[PlanServices, Depends(get_plan_services)]
HistoryDep = Annotated[HistoryServices, Depends(get_history_services)]
RunDep = Annotated[RunServices, Depends(get_run_services)]


def navigate(request: Request, url: str):
    """A form changes the page on success, with or without htmx."""
    if is_htmx(request):
        return HTMLResponse("", headers={"HX-Redirect": url})
    return redirect(url)


def plan_url(plan_id: str) -> str:
    return f"/plans/{quote(plan_id, safe='')}"


def saved_field_plan(inspection_id: str, source: str, core: Services, plans: PlanServices,
                     reviewed_goal: str | None = None) -> str | None:
    """Recover only a local draft derived from this call for the still-current field and goal."""
    session = core.get_session(inspection_id)
    if not source or len(session.selected_element_ids) != 1 or (reviewed_goal is not None and reviewed_goal != session.goal):
        return None
    for event in core.list_events(inspection_id):  # newest first
        if event.kind != "plan_proposed" or event.detail.get("source_call_id") != source:
            continue
        plan = plans.get_plan(event.detail["plan_id"])
        if plan != plans.get_plan(plan.plan_id, 1):
            return None  # never describe edited actions as the original field-only check
        ids = {s.element_id for c in plan.cases for s in c.steps if s.element_id}
        if plan.inspection_id == inspection_id and plan.goal == session.goal and ids == set(session.selected_element_ids):
            return plan.plan_id
    return None


def changed_scope(request: Request, inspection_id: str, draft: str | None = None):
    return render(request, "plan_scope.html", {"inspection_id": inspection_id, "field_plan": draft}, status_code=422)


def number(form: dict[str, list[str]], name: str) -> int:
    try:
        return int(first(form, name))
    except ValueError as exc:
        raise InvalidInput(f"Enter a valid {name.replace('_', ' ')}.") from exc


def review_version(history: HistoryServices, subject_id: str, form: dict[str, list[str]]) -> int:
    version = number(form, "version")
    if history.get_version(subject_id).version != version:
        raise InvalidInput("Review the latest version before saving your decision.")
    return version


@router.post("/ui/inspections/{inspection_id}/plans", dependencies=[Depends(reviewed_model_form)])
def propose(request: Request, inspection_id: str, plans: PlanDep, core: ServicesDep, form: FormDep,
            history: HistoryDep):
    session = core.get_session(inspection_id)
    if "goal" in form and first(form, "goal").strip() != session.goal:
        message = "Save the current goal before proposing test cases"
        if not is_htmx(request):
            raise InvalidInput(message)
        return render(request, "partials/goal_status.html", {
            "session": session, "saved": False, "goal_error": message,
        }, status_code=422, headers={"HX-Retarget": "#goal-status", "HX-Reswap": "outerHTML"})
    prior = first(form, "proposal_plan")
    retry_version = None
    has_saved_answers = False
    if prior:
        retry_version = review_version(history, prior, form)
        original = history.get_version(prior, 1)
        call = next((item for item in core.list_model_calls(inspection_id) if item.call_id == original.call_id), None)
        if original.kind != "plan" or original.inspection_id != inspection_id or not call or not plan_question_applies(call, session):
            draft = saved_field_plan(inspection_id, call.call_id, core, plans) if call and original.inspection_id == inspection_id else None
            return changed_scope(request, inspection_id, draft)
        has_saved_answers = any(item.call_id == call.call_id for item in session.clarifications)
    result = (plans.propose_plan(inspection_id, fresh=True, followup=(prior, retry_version))
              if prior else plans.propose_plan(inspection_id))
    if result.plan_id:
        suffix = "?" + urlencode({"reuse": result.call.call_id}) if result.call.cached else ""
        return navigate(request, plan_url(result.plan_id) + suffix)
    if is_htmx(request):
        return render(request, "partials/inspection_phase2.html", {
            **inspection_plan_context(inspection_id, plans, core), "failed_calls": [result.call],
        })
    return render(request, "plan.html", {
        "config": core.get_config(), "failed_calls": [result.call], "inspection_id": inspection_id,
        "retry_plan": prior or None, "retry_version": retry_version, "has_saved_answers": has_saved_answers,
        "inspection": core.get_inspection(inspection_id) if prior else None,
    })


def earlier_draft(events, history: HistoryServices, plan: CasePlan) -> ArtifactVersion | None:
    """Only an explicit source on this plan's creation event establishes a link."""
    source = next((event.detail for event in events if event.kind == "plan_proposed"
                   and event.inspection_id == plan.inspection_id and event.detail.get("plan_id") == plan.plan_id
                   and event.detail.get("version") == 1), {})
    previous, version = source.get("from_plan"), source.get("from_version")
    if not isinstance(previous, str) or previous == plan.plan_id or type(version) is not int or version < 1:
        return None
    try:
        draft = history.get_version(previous, version)
    except NotFound:
        return None
    if draft.kind == "plan" and draft.inspection_id == plan.inspection_id:
        return draft
    return None


def changed_cases(events, plans: PlanServices, plan: CasePlan, version: int) -> tuple[set[str], str]:
    """Mark changes against the last approved version, or the original proposal."""
    approved = [event.detail["version"] for event in events
                if event.kind == "plan_approved" and event.detail.get("plan_id") == plan.plan_id
                and event.detail["version"] <= version]
    baseline = max(approved, default=1)
    label = "Changed since approval" if approved else "Changed since proposal"
    if baseline >= version:
        return set(), label
    prior = {case.case_id: case for case in plans.get_plan(plan.plan_id, baseline).cases}
    return {case.case_id for case in plan.cases if prior.get(case.case_id) != case}, label

@router.get("/plans/{plan_id}")
def plan_page(request: Request, plan_id: str, plans: PlanDep, history: HistoryDep, runs: RunDep,
              core: ServicesDep, version: int | None = None):
    saved = history.get_version(plan_id, version)
    plan = plans.get_plan(plan_id, saved.version)
    latest = saved.version == history.get_version(plan_id).version
    events = core.list_events(plan.inspection_id)
    changes, change_label = changed_cases(events, plans, plan, saved.version)
    active = [case for case in plan.cases if case.status == "active"]
    inspection = core.get_inspection(plan.inspection_id)
    address_note = start_state_note(inspection)
    blockers = approval_blockers(plan, inspection) if latest else []
    reuse = request.query_params.get("reuse")
    reused = None
    if reuse and saved.call_id:
        calls = {c.call_id: c for c in core.list_model_calls(plan.inspection_id)}
        receipt, source = calls.get(reuse), calls.get(saved.call_id)
        if (receipt and receipt.cached and source and source.request_hash == receipt.request_hash
                and receipt.purpose == "case_plan"):
            reused = receipt
    review_notes = {case.case_id: [note for note in blockers if note.startswith(f"{case.case_id}: ")]
                    for case in active} if latest else {}
    proposal_source = history.get_version(plan_id, 1).call_id if latest and blockers else None
    question_source = None
    question_answers = {}
    generic_unknown = {}
    earlier = {}
    deferred_questions = {}
    native_choice = None
    can_retry_proposal = False
    field_plan = None
    if proposal_source:
        session = core.get_session(plan.inspection_id)
        model_calls = core.list_model_calls(plan.inspection_id)
        source_call = next((c for c in model_calls if c.call_id == proposal_source), None)
        if source_call and not plan_question_applies(source_call, session):
            field_plan = saved_field_plan(plan.inspection_id, proposal_source, core, plans)
        elif source_call:
            can_retry_proposal = saved.origin == "model" and not plan.clarifying_questions and not address_note
            if plan.clarifying_questions or can_retry_proposal:
                sources = {item.call_id: item for item in model_calls}
                native_choice = native_email_choice(inspection, scope_unknown_answers(session, sources.get), source_call)
            if plan.clarifying_questions:
                from wta.clarification_review import prior_answers

                question_source = proposal_source
                earlier = prior_answers(source_call, plan.clarifying_questions, session, model_calls)
                question_answers = {c.index: c.answer for c in session.clarifications if c.call_id == question_source}
                if not native_choice:
                    generic_unknown = unresolved_answers(source_call, session, model_calls)
                    deferred_questions = match_deferred_questions(source_call, plan.clarifying_questions, generic_unknown)
    repair = (reviewed_block_plan(plan, inspection, core.get_session(plan.inspection_id).selected_element_ids)
              if blockers else None)
    edit_error = getattr(request.state, "draft_error", "")
    return render(request, "plan.html", {
        "config": core.get_config(), "plan": plan, "inspection": inspection, "saved": saved, "latest": latest,
        "start_state_note": address_note,
        "can_request_edit": bool(latest and active and not start_state_note(inspection, plan)),
        "repair_cases": [c.case_id for c in repair.cases if blocked_submit_field(c, repair.goal)] if repair else [],
        "edit_error": edit_error, "draft_text": getattr(request.state, "draft_text", ""),
        "draft_target": getattr(request.state, "draft_target", "all"),
        "blocked_submits": {case.case_id for case in active if blocked_submit_field(case, plan.goal)},
        "approval": plans.plan_approval(plan_id) if latest else None,
        "changes": changes, "change_label": change_label,
        "earlier_draft": earlier_draft(events, history, plan),
        "active_cases": active, "blockers": blockers, "review_notes": review_notes, "codes": runs.list_code(plan_id),
        "result_groups": result_groups(plan, inspection) if latest and blockers else {},
        "marker_case": marker_question_case(plan),
        "elements": {e.element_id: e for e in inspection.elements},
        **EDITOR_OPTIONS,
        "failed_calls": [],
        "question_source": question_source, "question_answers": question_answers,
        "native_choice": native_choice, "proposal_source": proposal_source,
        "field_plan": field_plan,
        "has_unknown_answer": bool(generic_unknown),
        "deferred_questions": deferred_questions,
        "prior_answers": earlier,
        "can_retry_proposal": can_retry_proposal,
        "count_issue": case_count_note(plan) if latest and active and blockers else "",
        "requested_total": requested_case_count(plan.goal),
        "reused_proposal": reused,
    }, status_code=422 if edit_error else 200, headers={"Cache-Control": "no-store"})


@router.post("/ui/plans/{plan_id}/confirm-block")
def confirm_block(request: Request, plan_id: str, plans: PlanDep, form: FormDep):
    plans.confirm_blocked_submission(plan_id, number(form, "version"))
    return navigate(request, plan_url(plan_id))


@router.post("/ui/plans/{plan_id}/request-edit", dependencies=[Depends(reviewed_model_form)])
def request_edit(request: Request, plan_id: str, plans: PlanDep, form: FormDep, history: HistoryDep,
                 runs: RunDep, core: ServicesDep):
    text, target = first(form, "instructions"), first(form, "target")
    try:
        plans.revise_draft(plan_id, number(form, "version"), target, text)
    except InvalidInput as exc:
        request.state.draft_error = str(exc)
        request.state.draft_text = text
        request.state.draft_target = target
        return plan_page(request, plan_id, plans, history, runs, core)
    return navigate(request, plan_url(plan_id))


@router.post("/ui/inspections/{inspection_id}/calls/{call_id}/native-email-plan")
def review_native_email(request: Request, inspection_id: str, call_id: str, form: FormDep, plans: PlanDep, core: ServicesDep):
    reviewed = first(form, "reviewed_goal")
    try:
        saved = plans.create_native_email_plan(inspection_id, call_id, reviewed)
    except InvalidInput:
        draft = saved_field_plan(inspection_id, call_id, core, plans, reviewed)
        if draft:
            return navigate(request, plan_url(draft))
        if reviewed == core.get_session(inspection_id).goal:
            return changed_scope(request, inspection_id)
        raise
    return navigate(request, plan_url(saved.subject_id))


@router.post("/ui/inspections/{inspection_id}/calls/{call_id}/native-email")
def choose_native_email(request: Request, inspection_id: str, call_id: str, form: FormDep, core: ServicesDep, plans: PlanDep):
    inspection = core.get_inspection(inspection_id)
    session = core.get_session(inspection_id)
    calls = core.list_model_calls(inspection_id)
    call = next((c for c in calls if c.call_id == call_id), None)
    choice = native_email_choice(inspection, scope_unknown_answers(session, {c.call_id: c for c in calls}.get), call)
    if not choice or choice.goal != first(form, "reviewed_goal"):
        if session.goal == first(form, "reviewed_goal"):
            return changed_scope(request, inspection_id, saved_field_plan(inspection_id, call_id, core, plans))
        raise InvalidInput("The goal, examples or controls changed. Return to the inspection and review the current choice.")
    core.update_session(inspection_id, goal=choice.goal, selected_element_ids=[choice.element_id],
                        goal_unclear=False, expected_session=session)
    return navigate(request, f"/inspections/{quote(inspection_id)}#test-plan-section")


@router.post("/ui/plans/{plan_id}/clarifications/{index}")
def save_plan_clarification(request: Request, plan_id: str, index: int, form: FormDep, core: ServicesDep,
                            plans: PlanDep, history: HistoryDep):
    version = review_version(history, plan_id, form)
    plan = plans.get_plan(plan_id, version)
    source = history.get_version(plan_id, 1).call_id
    if not source or not 0 <= index < len(plan.clarifying_questions):
        raise InvalidInput("Review the current plan questions before answering.")
    draft = saved_field_plan(plan.inspection_id, source, core, plans)
    if draft:
        return changed_scope(request, plan.inspection_id, draft)
    core.answer_clarification(plan.inspection_id, source, index, first(form, "answer"))
    return navigate(request, plan_url(plan_id) + "#plan-questions")


STEP_HELP = {
    "goto": "Choose Whole page and enter a site path starting with a single slash, such as /login.",
    "fill": "Choose a field and enter text. Leave Value empty to clear the field.",
    "click": "Choose a button or link to activate it. Leave Value empty.",
    "check": "Choose a checkbox or radio button to turn on. Leave Value empty.",
    "uncheck": "Choose a checkbox to turn off. Leave Value empty.",
    "select": "Choose a dropdown and enter the option value.",
    "press": "Choose an element and enter a keyboard key, such as Enter. To activate a button, use click instead.",
}
EDITOR_OPTIONS = {"step_actions": get_args(StepAction), "step_help": STEP_HELP,
                  "expectation_kinds": get_args(ExpectationKind)}
STEP_FIELDS = ("action", "step_element", "step_value")
RESULT_FIELDS = ("kind", "result_element", "expected", "basis", "source", "evidence", "question")


def _rows(form, fields):
    # Keep removed rows and their original positions when a later row fails validation.
    return [dict(zip(fields, row)) for row in zip_longest(*(form.get(key, []) for key in fields), fillvalue="")]


def _result_help(row):
    kind = row["kind"]
    if kind not in EDITOR_OPTIONS["expectation_kinds"]:
        return "Choose an expected result kind."
    if (kind in PAGE_KINDS) == bool(row["result_element"]):
        return "Choose Whole page for this result." if kind in PAGE_KINDS else "Choose the element to check."
    if row["basis"] == "observed" and row["source"] not in ("page", "requirement"):
        return "Choose Page or Requirement as the source for an observed result."
    if row["basis"] == "assumption" and not row["question"].strip():
        return "Enter a yes/no question for the tester to confirm."
    if kind in ("visible", "hidden", "enabled", "disabled"):
        return "Leave Expected empty for this state check."
    return {"url": "Enter a site path such as /login.", "count": "Enter a count in digits, such as 3.",
            "checked": "Enter true or false.", "field_validity": "Enter valid or invalid."}.get(
        kind, "Enter the expected text and check the basis and source.")


def edited_case(form: dict[str, list[str]], case: TestCase) -> TestCase:
    """Validate original row numbers. Do not expose model validation errors or submitted values."""
    for fields in (STEP_FIELDS, RESULT_FIELDS):
        if len({len(form.get(key, [])) for key in fields}) != 1:
            raise InvalidInput("The form is incomplete. Review the rows before trying again.")
    if not first(form, "name").strip() or not first(form, "intent").strip():
        raise InvalidInput("Enter a name and intent for this case.")
    steps = []
    for index, row in enumerate(_rows(form, STEP_FIELDS), 1):
        action, element, value = row.values()
        if not action:
            continue
        try:
            if action == "press" and not value.strip():
                raise ValueError
            steps.append(CaseStep(action=action, element_id=element or None,
                                  value=None if not value and action in ("click", "check", "uncheck") else value))
        except ValueError:
            raise InvalidInput(f"Step {index}. " + STEP_HELP.get(action, "Choose an action from the list.")) from None
    if not steps:
        raise InvalidInput("Keep at least one step.")
    results = []
    for index, row in enumerate(_rows(form, RESULT_FIELDS), 1):
        kind, element, value, basis, source, evidence, question = row.values()
        if not kind:
            continue
        try:
            results.append(ExpectedResult(kind=kind, element_id=element or None, expected=value, basis=basis,
                                          source=source or None, evidence=evidence, question=question or None))
        except ValueError:
            raise InvalidInput(f"Expected result {index}. " + _result_help(row)) from None
    if not results:
        raise InvalidInput("Keep at least one expected result.")
    return TestCase(case_id=case.case_id, name=first(form, "name"), intent=first(form, "intent"),
                    steps=steps, expected_results=results)


@router.post("/ui/plans/{plan_id}/cases/{case_id}/edit")
def edit(request: Request, plan_id: str, case_id: str, form: FormDep, plans: PlanDep,
         history: HistoryDep, core: ServicesDep):
    version = number(form, "version")
    plan = plans.get_plan(plan_id, version)
    case = next((item for item in plan.cases if item.case_id == case_id and item.status == "active"), None)
    if case is None:
        raise NotFound(f"No active case {case_id}.")

    def recover(problem):
        stale = history.get_version(plan_id).version != version
        inspection = core.get_inspection(plan.inspection_id)
        return render(request, "case_edit.html", {
            **EDITOR_OPTIONS, "config": core.get_config(), "plan": plan, "case": case,
            "saved": {"version": version}, "problem": problem, "stale": stale,
            "elements": {e.element_id: e for e in inspection.elements},
            "draft": {"name": first(form, "name"), "intent": first(form, "intent"),
                      "steps": _rows(form, STEP_FIELDS), "results": _rows(form, RESULT_FIELDS)},
        }, status_code=422, headers={"Cache-Control": "no-store"})

    try:
        review_version(history, plan_id, form)
        changed = edited_case(form, case)
    except InvalidInput as exc:
        return recover(str(exc))
    try:
        plans.edit_case(plan_id, changed, expected_version=version)
    except ValueError:
        return recover("The case could not be saved. Check the fields against the current plan.")
    return navigate(request, plan_url(plan_id))


@router.post("/ui/plans/{plan_id}/cases/{case_id}/result-group")
def choose_result_group(request: Request, plan_id: str, case_id: str, form: FormDep, plans: PlanDep,
                        history: HistoryDep, core: ServicesDep):
    """Only a tester may bind a repeated marker. It still needs confirmation and plan approval."""
    version = review_version(history, plan_id, form)
    plan = plans.get_plan(plan_id, version)
    case = next((c for c in plan.cases if c.case_id == case_id and c.status == "active"), None)
    groups = result_groups(plan, core.get_inspection(plan.inspection_id))
    group = groups.get(first(form, "marker"))
    if not case or not group:
        raise InvalidInput("Choose a repeated marker from the current plan.")
    changed = case.model_copy(deep=True)
    changed.expected_results = [r for r in changed.expected_results if not (r.kind == "count" and r.expected == "0")]
    changed.expected_results.append(ExpectedResult(kind="count", expected="0", element_id=group.element_id,
                                                   basis="assumption", question=group.question))
    plans.edit_case(plan_id, changed, expected_version=version)
    return navigate(request, plan_url(plan_id) + "#case-" + quote(case_id, safe=""))


@router.post("/ui/plans/{plan_id}/cases/{case_id}/strike")
def strike(request: Request, plan_id: str, case_id: str, form: FormDep, plans: PlanDep,
           history: HistoryDep):
    version = review_version(history, plan_id, form)
    plans.strike_case(plan_id, case_id, first(form, "reason"), expected_version=version)
    return navigate(request, plan_url(plan_id))


@router.post("/ui/plans/{plan_id}/cases/{case_id}/answer")
def answer(request: Request, plan_id: str, case_id: str, form: FormDep, plans: PlanDep,
           history: HistoryDep):
    version = review_version(history, plan_id, form)
    verdict = first(form, "answer")
    if verdict not in ("confirmed", "rejected"):
        raise InvalidInput("Choose Confirm or Reject.")
    plans.answer_plan_question(plan_id, case_id, number(form, "result_index"), verdict, expected_version=version)
    return navigate(request, plan_url(plan_id))


@router.post("/ui/plans/{plan_id}/approve")
def approve(request: Request, plan_id: str, form: FormDep, plans: PlanDep):
    plans.approve_plan(plan_id, number(form, "version"))
    return navigate(request, plan_url(plan_id) + "#plan-approval-title")


@router.post("/ui/plans/{plan_id}/local-code")
def local_code(request: Request, plan_id: str, form: FormDep, history: HistoryDep, runs: RunDep, core: ServicesDep):
    try:
        version = review_version(history, plan_id, form)
        saved = runs.build_local_code(plan_id, version, number(form, "previous_code_version"))
    except InvalidInput as exc:
        response = render(request, "plan.html", {"config": core.get_config(), "failed_calls": [],
                                                 "local_error": str(exc), "retry_plan": plan_id})
        response.status_code = 422
        return response
    return navigate(request, f"{code_url(saved.subject_id)}?version={saved.version}")


@router.post("/ui/plans/{plan_id}/generate", dependencies=[Depends(reviewed_model_form)])
def generate(request: Request, plan_id: str, form: FormDep, history: HistoryDep,
             runs: RunDep, core: ServicesDep, plans: PlanDep):
    version = review_version(history, plan_id, form)
    result = runs.generate_code(plan_id, expected_version=version)
    if result.code_id:
        return navigate(request, f"{code_url(result.code_id)}?version={result.version}")
    return render(request, "plan.html", {"config": core.get_config(), "failed_calls": result.calls,
                                         "inspection_id": plans.get_plan(plan_id).inspection_id,
                                         "retry_plan": plan_id})

def inspection_plan_context(inspection_id: str, plans: PlanServices, core: Services) -> dict:
    inspection = core.get_inspection(inspection_id)
    session = core.get_session(inspection_id)
    summaries = [(saved, plans.plan_approval(saved.subject_id))
                 for saved in plans.list_plans(inspection_id)]
    return {"inspection": inspection, "session": session, "plan_summaries": summaries,
            "start_state_note": start_state_note(inspection),
            "config": core.get_config()}


@router.get("/ui/inspections/{inspection_id}/plans")
def inspection_plans(request: Request, inspection_id: str, plans: PlanDep, core: ServicesDep):
    context = inspection_plan_context(inspection_id, plans, core)
    if is_htmx(request):
        return render(request, "partials/inspection_phase2.html", context)
    return render(request, "plan.html", {**context, "failed_calls": [], "inspection_list": True})

def code_url(code_id: str) -> str:
    return f"/code/{quote(code_id, safe='')}"


def _local_build(saved, events):
    return any(event.kind == "code_built_locally" and event.detail.get("code_id") == saved.subject_id
               and event.detail.get("version") == saved.version for event in events)


def generation_calls(core: Services, history: HistoryServices, saved: ArtifactVersion, events=None) -> list[ModelCall]:
    """Find the generation event that produced the selected version's model-written ancestor."""
    versions = {item.version: item for item in history.list_versions(saved.subject_id)}
    source = saved
    if events is None:
        events = core.list_events(saved.inspection_id)
    while source.origin != "model":
        if _local_build(source, events):
            return []
        previous = source.restored_from if source.origin == "restore" else source.parent_version
        if previous is None or previous not in versions:
            return []
        source = versions[previous]
    ids = []
    for event in events:
        if (event.kind == "code_generated" and event.detail.get("code_id") == saved.subject_id
                and event.detail.get("version") == source.version):
            ids = event.detail.get("call_ids", [])
            break
    if not ids and source.call_id:
        ids = [source.call_id]
    calls = {call.call_id: call for call in core.list_model_calls(saved.inspection_id)
             if call.purpose == "codegen"}
    return [calls[call_id] for call_id in ids if call_id in calls]

@router.get("/code/{code_id}")
def code_page(request: Request, code_id: str, plans: PlanDep, history: HistoryDep,
              runs: RunDep, core: ServicesDep, version: int | None = None, refusal: str = ""):
    saved = history.get_version(code_id, version)
    decision = runs.get_run_approval(refusal) if refusal else None
    if decision and (decision.decision != "refused" or decision.code_id != code_id
                     or decision.code_version != saved.version or decision.content_hash != saved.content_hash):
        raise NotFound("No refusal receipt for this code version.")
    bundle = runs.get_code(code_id, saved.version)
    check = runs.check_code(code_id, saved.version)
    inspection = core.get_inspection(bundle.inspection_id)
    plan = plans.get_plan(bundle.plan_id, bundle.plan_version)
    current = saved.version == history.get_version(code_id).version
    case_ids = [c.case_id for c in plan.cases if c.status == "active"]
    preselected_ids = request.query_params.getlist("case_ids")
    if preselected_ids and (len(set(preselected_ids)) != len(preselected_ids)
                            or not set(preselected_ids) <= set(case_ids)):
        raise InvalidInput("Choose distinct active cases from this code version.")
    options = {case.case_id: texts for case in plan.cases if (texts := feedback_messages(case))}
    suggested = suggested_feedback(plan) if not preselected_ids else set()
    previous = request.query_params.get("feedback_from")
    if previous:
        prior = runs.get_run_approval(previous)
        if (prior.decision != "approved" or prior.code_id != code_id or prior.code_version != saved.version
                or prior.content_hash != saved.content_hash):
            raise InvalidInput("The previous form feedback check belongs to different code. Review the latest code.")
        suggested = set(prior.feedback_case_ids).intersection(preselected_ids)
    events = core.list_events(saved.inspection_id)
    calls = generation_calls(core, history, saved, events)
    reused = next((e.detail for e in events if e.kind == "code_generation_reused"
                   and e.detail.get("code_id") == code_id and e.detail.get("version") == saved.version), None)
    return render(request, "code.html", {
        "config": core.get_config(), "bundle": bundle, "saved": saved, "check": check,
        "local_build": _local_build(saved, events),
        "latest_plan_version": history.get_version(bundle.plan_id).version,
        "inspection": inspection, "current": current, "calls": calls, "refusal": decision, "reused": reused,
        "specs": [f.path for f in bundle.files if f.role == "spec"],
        "case_ids": case_ids, "preselected_ids": preselected_ids,
        "feedback_options": options, "suggested_feedback": suggested, "required_feedback": required_feedback(plan),
        "file_numbers": {f.path: n for n, f in enumerate(bundle.files, 1)},
    })


@router.post("/ui/code/{code_id}/edit")
def edit_file(request: Request, code_id: str, form: FormDep, history: HistoryDep, runs: RunDep):
    version = review_version(history, code_id, form)
    runs.edit_code(code_id, first(form, "path"), first(form, "text"), expected_version=version)
    return navigate(request, code_url(code_id))


@router.post("/ui/code/{code_id}/refuse")
def refuse(request: Request, code_id: str, form: FormDep, runs: RunDep):
    reason = first(form, "reason").strip()
    if not reason:
        raise InvalidInput("Give a reason for refusing the run.")
    decision = runs.refuse_run(code_id, number(form, "version"), reason)
    query = urlencode({"version": decision.code_version, "refusal": decision.approval_id})
    return navigate(request, f"{code_url(code_id)}?{query}")


@router.post("/ui/code/{code_id}/run")
def run(request: Request, code_id: str, form: FormDep, runs: RunDep):
    paths = form.get("spec_paths", [])
    cases = form.get("case_ids", [])
    if not paths or not cases:
        raise InvalidInput("Choose at least one spec file and one test case.")
    feedback = [cid for cid in form.get("feedback_case_ids", []) if cid in cases]
    approval = runs.approve_run(code_id, number(form, "version"), first(form, "target_origin"),
                                paths, cases, "headed" in form,
                                **({"feedback_case_ids": feedback} if feedback else {}))
    run_id = runs.start_run(approval.approval_id)
    return navigate(request, f"/runs/{quote(run_id, safe='')}")
