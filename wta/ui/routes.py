"""Web pages and htmx fragments for the tester.

Every route reaches the rest of the system only through `protocols.Services`, which the dependency
`get_services()` returns. The tests replace that dependency with a fake object.

There are two kinds of routes:

- pages (`/`, `/inspections/{id}`, `/compare`, `/usage`) return a whole HTML document;
- fragments under `/ui/` return a small piece of HTML that htmx swaps into the open page. When a
  fragment route receives a plain form post (no JavaScript, so no `HX-Request` header), it redirects
  back to the page instead, so the main forms also work without JavaScript.

All page-derived text reaches the templates as data and is escaped by Jinja2 (autoescape is on).
"""

from __future__ import annotations

import re
from typing import Annotated, Literal, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from wta.inspector.findings import origin_of
from wta.project_usage import project_usage, save_project_usage
from wta.models import Event, Inspection, ModelCall, Scope, TesterSession
from wta.plan_grounding import start_state_note
from wta.protocols import InvalidInput, NotFound, Services
from wta.ui import view
from wta.ui.view import progress_context
from wta.ui.routes_runs import HistoryDep, artifact_links

# PageRoute and the helpers every page module shares live in wta/ui/page_route.py, so the Phase 2 page
# modules never import this module. They stay importable from here as the very same objects.
from wta.ui.page_route import (  # noqa: F401
    APP_DIR,
    SECURITY_HEADERS,
    TEMPLATES_DIR,
    FormDep,
    PageRoute,
    ServicesDep,
    _env,
    first,
    get_services,
    include_routes,
    is_htmx,
    read_form,
    redirect,
    render,
    reviewed_model_form,
    templates,
)

STATIC_DIR = APP_DIR / "web" / "static"

# Element types offered as tick boxes in the scope forms; any other role or tag can be typed in.
COMMON_TYPES = [
    ("button", "Buttons"),
    ("link", "Links"),
    ("textbox", "Text boxes"),
    ("searchbox", "Search boxes"),
    ("checkbox", "Checkboxes"),
    ("radio", "Radio buttons"),
    ("combobox", "Drop-down lists"),
    ("slider", "Sliders"),
]


router = APIRouter(route_class=PageRoute)


# --------------------------------------------------------------------------------------------
# Reading forms (read_form, FormDep and first are in wta/ui/page_route.py)
# --------------------------------------------------------------------------------------------


def scope_from_form(form: dict[str, list[str]]) -> Scope:
    """The scope options of the start and refine forms. An unticked box is simply not sent."""
    types: list[str] = []
    typed = [t.strip() for t in first(form, "other_types").split(",")]
    for name in [*form.get("include_types", []), *typed]:
        if name and name not in types:
            types.append(name)
    return Scope(
        root_selector=first(form, "root_selector").strip() or None,
        include_types=types or None,
        include_hidden="include_hidden" in form,
    )


def scope_values(config: dict, scope: Optional[Scope] = None, url: str = "",
                 parent_inspection_id: str = "") -> dict:
    """What the scope form shows: empty for a new inspection, or the scope of the one being refined."""
    scope = scope or Scope()
    chosen = scope.include_types or []
    common = {name for name, _ in COMMON_TYPES}
    return {
        "url": url,
        "root_selector": scope.root_selector or "",
        "types": [t for t in chosen if t in common],
        "other_types": ", ".join(t for t in chosen if t not in common),
        "include_hidden": scope.include_hidden,
        "headed": bool(config.get("headed_default", True)),
        "parent_inspection_id": parent_inspection_id,
    }


def values_from_form(config: dict, form: dict[str, list[str]]) -> dict:
    """Show the tester's own entries again after an error, so nothing has to be typed twice."""
    values = scope_values(config, scope_from_form(form), first(form, "url"), first(form, "parent_inspection_id"))
    values["headed"] = "headed" in form
    return values


# --------------------------------------------------------------------------------------------
# Context builders shared by the pages and the fragments
# --------------------------------------------------------------------------------------------


def element_names(inspection: Inspection) -> dict[str, str]:
    return {e.element_id: view.element_label(e) for e in inspection.elements}


def findings_context(inspection: Inspection, session: TesterSession, type_: str = "", region: str = "",
                     visibility: str = "") -> dict:
    a11y: dict[str, list] = {}
    for issue in inspection.a11y_issues:
        a11y.setdefault(issue.element_id, []).append(issue)
    quarantined: dict[str, list] = {}
    for item in inspection.quarantined:
        quarantined.setdefault(item.element_id, []).append(item)
    # Advisory-mode classifier flags: shown on their element, never withheld.
    flags: dict[str, list] = {}
    for flag in inspection.classifier_flags:
        flags.setdefault(flag.element_id, []).append(flag)
    return {
        "inspection_id": inspection.inspection_id,
        "rows": view.filter_elements(inspection.elements, type_, region, visibility),
        "total": len(inspection.elements),
        "filters": {"type": type_, "region": region, "visibility": visibility},
        "options": view.filter_options(inspection),
        "selected": set(session.selected_element_ids),
        "a11y": a11y,
        "quarantined": quarantined,
        "flags": flags,
        # Each finding names the page it came from and links to its box on the screenshot.
        "page_url": inspection.final_url or inspection.url,
        "has_screenshot": bool(inspection.screenshot_path),
        "boxed": {box.element_id for box in view.map_boxes(inspection)},
    }


def selection_context(inspection: Inspection, session: TesterSession, error: str = "") -> dict:
    selected = set(session.selected_element_ids)
    return {
        "inspection_id": inspection.inspection_id,
        "hidden": sum(1 for e in inspection.elements if e.element_id in selected and not e.visible),
        "ids": list(session.selected_element_ids),
        "names": element_names(inspection),
        # With nothing ticked, the model gets every element in the inspection's scope.
        "total": len(inspection.elements),
        "error": error,
    }


def result_context(inspection: Inspection, call: Optional[ModelCall], session: TesterSession, history: list[ModelCall],
                   events: list[Event] | None = None) -> dict:
    """Everything the model answer panel shows for one call (or its empty state when call is None)."""
    unselected = set(call.grounding.unselected_ids) if call and call.grounding else set()
    from wta.native_email_scope import native_email_choice
    from wta.clarification_review import deferred_questions, prior_answers, scope_unknown_answers, unresolved_answers
    scope = session if session.selected_element_ids else session.model_copy(
        update={"selected_element_ids": [element.element_id for element in inspection.elements]})
    unknown = unresolved_answers(call, scope, history) if call else {}
    sources = {item.call_id: item for item in history}
    native_choice = native_email_choice(inspection, scope_unknown_answers(session, sources.get), call)
    deferred = deferred_questions(call, call.response.clarifying_questions, unknown) if call and call.response else {}
    suggestions = answer_calls(history)
    current = bool(call and suggestions and suggestions[0].call_id == call.call_id
                   and call.goal == session.goal and set(call.element_ids) == set(scope.selected_element_ids))
    previous = suggestions[1] if current and len(suggestions) > 1 else None
    prior = prior_answers(call, call.response.clarifying_questions, scope, history) if call and call.response else {}
    clarified = {f"{c.call_id}#{c.index}": c.answer for c in session.clarifications}
    remaining = decisions = 0
    if current and call.response:
        remaining = sum(index not in prior and index not in deferred and f"{call.call_id}#{index}" not in clarified
                        for index in range(len(call.response.clarifying_questions)))
        decisions = sum(f"{call.call_id}#{index}" not in session.assumption_answers
                        for index in range(len(call.response.assumptions)))
    return {
        "has_plans": any(event.kind == "plan_proposed" for event in events or ()),
        "remaining": remaining,
        "decisions": decisions,
        "current": current,
        "whole_scope": not session.selected_element_ids,
        "goal_unclear": session.goal_unclear,
        "saved_answers": [item for item in scope_unknown_answers(scope, sources.get).clarifications
                          if item.goal is None or item.goal.strip() == session.goal.strip()],
        "previous": previous if previous and previous.goal != call.goal else None,
        "previous_blocked": bool(previous and "summary" in view.blocked_reasons(previous)),
        "native_choice": native_choice,
        "deferred_questions": deferred,
        "prior_answers": prior,
        "suggestion_sources": {item.call_id for item in history if item.purpose == "suggest"},
        "has_unknown_answer": bool(unknown and not native_choice),
        "inspection_id": inspection.inspection_id,
        "call": call,
        "status": view.call_status(call) if call else None,
        "blocked": view.blocked_reasons(call) if call else {},
        "unselected": unselected,
        "answers": session.assumption_answers,
        # The tester's saved answers to clarifying questions, keyed "<call_id>#<question index>".
        "clarified": clarified,
        "names": element_names(inspection),
        # Each element by id, so an observation that only repeats a name can say what the element is.
        "elements": {e.element_id: e for e in inspection.elements},
    }


def answer_calls(calls: list[ModelCall]) -> list[ModelCall]:
    """The calls that answered the tester: only suggestion calls (`purpose == "suggest"`). Model screen
    calls check page text for the injection guard, and the quarantine panel reports them; the Phase 2
    calls write or revise a test plan or write test code, and the plan and code pages show them. So
    the answer panel never shows either kind."""
    return [call for call in calls if call.purpose == "suggest"]


def find_call(calls: list[ModelCall], call_id: str) -> ModelCall:
    for call in calls:
        if call.call_id == call_id:
            return call
    raise NotFound(f"This inspection has no model call with the id {call_id}.")


def home_context(services: Services, error: str = "", values: Optional[dict] = None) -> dict:
    config = services.get_config()
    return {
        "active": "home",
        "config": config,
        "inspections": services.list_inspections(),
        "meter": view.build_meter(services.usage_summary()),
        "error": error,
        "values": values or scope_values(config),
        "common_types": COMMON_TYPES,
    }


# --------------------------------------------------------------------------------------------
# Pages
# --------------------------------------------------------------------------------------------


@router.get("/", response_class=HTMLResponse)
def home(request: Request, services: ServicesDep):
    context = home_context(services)
    if target := getattr(request.app.state, "demo_target", None):
        context["values"]["url"] = target
    return render(request, "home.html", context)


@router.post("/inspections")
def start_inspection(request: Request, form: FormDep, services: ServicesDep):
    """The start form on the home page and the refine form on an inspection page both post here."""
    allow_remote_screen = form.get("allow_remote_screen") == ["1"]
    # LocalRequests validates the origin and referrer. A headerless direct client can explicitly use the JSON API.
    if allow_remote_screen and not (request.headers.get("sec-fetch-site") == "same-origin"
                                    or request.headers.get("origin") or request.headers.get("referer")):
        return HTMLResponse("Open the local inspection form to authorize remote screening.", status_code=403)
    try:
        new_id = services.start_inspection(
            first(form, "url").strip(),
            scope=scope_from_form(form),
            headed="headed" in form,
            allow_remote_screen=allow_remote_screen,
            parent_inspection_id=first(form, "parent_inspection_id").strip() or None,
        )
    except InvalidInput as exc:
        context = home_context(services, error=str(exc))
        context["values"] = values_from_form(context["config"], form)
        return render(request, "home.html", context, status_code=422)
    return redirect(f"/inspections/{quote(new_id)}")


@router.get("/inspections/{inspection_id}", response_class=HTMLResponse)
def inspection_page(
    request: Request,
    inspection_id: str,
    services: ServicesDep,
    history: HistoryDep,
    type_: Annotated[str, Query(alias="type")] = "",
    region: str = "",
    visibility: str = "",
    call: str = "",
):
    inspection = services.get_inspection(inspection_id)
    config = services.get_config()
    retry = scope_values(config, inspection.scope, inspection.url, inspection.parent_inspection_id or "")
    if inspection.status != "done":
        return render(request, "inspection_progress.html", {
            "config": config,
            "active": "home",
            "inspection": inspection,
            "progress": progress_context(inspection, services.get_progress(inspection_id)),
            "values": retry,
            "common_types": COMMON_TYPES,
        })
    session = services.get_session(inspection_id)
    calls = services.list_model_calls(inspection_id)
    events = services.list_events(inspection_id)
    answers = answer_calls(calls)
    shown = find_call(answers, call) if call else (answers[0] if answers else None)
    return render(request, "inspection.html", {
        "config": config,
        "active": "home",
        "inspection": inspection,
        "start_state_note": start_state_note(inspection),
        "session": session,
        "boxes": view.map_boxes(inspection, session.selected_element_ids),
        "map_size": view.map_dimensions(inspection),
        "findings": findings_context(inspection, session, type_, region, visibility),
        "selection": selection_context(inspection, session),
        "result": result_context(inspection, shown, session, calls, events),
        "calls": calls,
        "artifact_links": artifact_links(calls, events, history),
        "events": events,
        "values": scope_values(config, inspection.scope, inspection.url, inspection.inspection_id),
        "common_types": COMMON_TYPES,
    })


@router.get("/compare", response_class=HTMLResponse)
def compare_page(request: Request, services: ServicesDep, base: str = "", other: str = ""):
    inspections = services.list_inspections()
    finished = [i for i in inspections if i.status == "done"]
    comparison, error, status_code = None, "", 200
    if base and other:
        try:
            comparison = services.compare(base, other)
        except InvalidInput as exc:
            error, status_code = str(exc), 422
    elif len(finished) >= 2:
        # Suggest the usual case: the older inspection as the base, the newest as the other.
        base, other = finished[1].inspection_id, finished[0].inspection_id
    return render(request, "compare.html", {
        "config": services.get_config(),
        "active": "compare",
        "inspections": finished,
        "base": base,
        "other": other,
        "comparison": comparison,
        "error": error,
    }, status_code=status_code)


@router.get("/usage", response_class=HTMLResponse)
def usage_page(request: Request, services: ServicesDep, history: HistoryDep, updated: str = ""):
    return _usage_page(request, services, history, updated=updated)


@router.post("/ui/usage/project")
def update_project_usage(request: Request, services: ServicesDep, history: HistoryDep, form: FormDep):
    try:
        save_project_usage(services.usage_summary(), form)
    except InvalidInput as exc:
        return _usage_page(request, services, history, error=str(exc), failed_action=first(form, "action"))
    return redirect("/usage?updated=" + quote(first(form, "action")) + "#project-usage")


def _usage_page(request, services, history, *, error="", updated="", failed_action=""):
    calls = services.list_model_calls()
    events = services.list_events() if any(call.purpose not in ("suggest", "screen") for call in calls) else []
    usage = services.usage_summary()
    response = render(request, "usage.html", {
        "config": services.get_config(),
        "active": "usage",
        "meter": view.build_meter(usage),
        "project_usage": project_usage(usage, for_form=True),
        "project_error": error,
        "project_failed_action": failed_action,
        "project_updated": updated,
        "calls": calls,
        "artifact_links": artifact_links(calls, events, history),
    }, status_code=422 if error else 200)
    response.headers["Cache-Control"] = "no-store"
    return response


# --------------------------------------------------------------------------------------------
# Fragments for htmx (and the files the pages show)
# --------------------------------------------------------------------------------------------


@router.get("/ui/inspections/{inspection_id}/progress", response_class=HTMLResponse)
def progress_fragment(request: Request, inspection_id: str, services: ServicesDep):
    """Polled once a second while the inspection runs. When it has finished, the answer has no polling
    attributes (so htmx stops) and asks htmx to reload the page, which then shows the findings."""
    inspection = services.get_inspection(inspection_id)
    context = {"progress": progress_context(inspection, services.get_progress(inspection_id))}
    headers = {"HX-Refresh": "true"} if inspection.status != "running" else {}
    return render(request, "partials/progress.html", context, headers=headers)


@router.get("/ui/inspections/{inspection_id}/findings", response_class=HTMLResponse)
def findings_fragment(
    request: Request,
    inspection_id: str,
    services: ServicesDep,
    type_: Annotated[str, Query(alias="type")] = "",
    region: str = "",
    visibility: str = "",
):
    inspection = services.get_inspection(inspection_id)
    session = services.get_session(inspection_id)
    context = {"findings": findings_context(inspection, session, type_, region, visibility)}
    return render(request, "partials/findings.html", context)


def merge_visible_selection(inspection: Inspection, session: TesterSession, form: dict[str, list[str]]) -> list[str]:
    """Replace ticks on the displayed rows, preserve filtered-out selections, and order in page order.

    The session service validates all selected ids before persisting.
    """
    on_screen = set(form.get("shown_ids", []))
    kept = {i for i in session.selected_element_ids if i not in on_screen}
    chosen = kept | set(form.get("element_ids", []))
    page_order = {e.element_id: e.index for e in inspection.elements}
    return sorted(chosen, key=lambda i: (page_order.get(i, len(page_order)), i))


@router.post("/ui/inspections/{inspection_id}/selection", response_class=HTMLResponse)
def save_selection(request: Request, inspection_id: str, form: FormDep, services: ServicesDep):
    """Save the ticked elements. The form sends every ticked box plus the id of every row on screen
    (`shown_ids`). Only rows on screen can change, so a selected element that the filters hide stays
    selected."""
    inspection = services.get_inspection(inspection_id)
    session = services.get_session(inspection_id)
    ordered = merge_visible_selection(inspection, session, form)
    session = services.update_session(inspection_id, selected_element_ids=ordered)
    if not is_htmx(request):
        return redirect(f"/inspections/{quote(inspection_id)}#findings-card")
    return render(request, "partials/selection.html", {"selection": selection_context(inspection, session)},
                  headers={"HX-Trigger": "phase2-state-changed"})


@router.post("/ui/inspections/{inspection_id}/goal", response_class=HTMLResponse)
def save_goal(request: Request, inspection_id: str, form: FormDep, services: ServicesDep):
    """The Save goal button and the "my goal is not clear yet" box both post the goal form here."""
    try:
        session = services.update_session(inspection_id, goal=first(form, "goal").strip(),
                                          goal_unclear="goal_unclear" in form)
    except InvalidInput as exc:
        if not is_htmx(request):
            raise
        return render(request, "partials/goal_status.html", {
            "session": services.get_session(inspection_id), "saved": False, "goal_error": str(exc),
        }, status_code=422)
    if not is_htmx(request):
        return redirect(f"/inspections/{quote(inspection_id)}#ask")
    return render(request, "partials/goal_status.html", {"session": session, "saved": True, "refresh_clarifications": True},
                  headers={"HX-Trigger": "phase2-state-changed"})


@router.post("/ui/inspections/{inspection_id}/suggest", response_class=HTMLResponse, dependencies=[Depends(reviewed_model_form)])
def ask_model(request: Request, inspection_id: str, form: FormDep, services: ServicesDep, history: HistoryDep):
    """Ask the model about the selected elements.

    The main Ask button includes the current findings (even if an autosave failed); without JavaScript
    it uses the saved selection. With nothing ticked, the call is about the goal and every element in
    the inspection's scope (an empty element list).
    The "fresh call" button of an answer sends that answer's own elements (or whole_scope=1) and goal
    again, with fresh=1, and leaves the saved goal alone (only the main form sends remember_goal)."""
    inspection = services.get_inspection(inspection_id)
    session = services.get_session(inspection_id)
    goal = first(form, "goal").strip()
    snapshot = "remember_goal" in form and "selection_snapshot" in form and "whole_scope" not in form
    if snapshot:
        element_ids = merge_visible_selection(inspection, session, form)
        session = services.update_session(inspection_id, selected_element_ids=element_ids)
    elif "whole_scope" in form:
        element_ids = []
    else:
        element_ids = form.get("element_ids") or list(session.selected_element_ids)
    if not element_ids and not goal:
        message = "Write a goal or tick at least one element first, in the findings table or on the map."
        if not is_htmx(request):
            raise InvalidInput(message)
        context = {"selection": selection_context(inspection, session, error=message)}
        # Show the message next to the selection, not in the answer panel the form usually targets.
        headers = {"HX-Retarget": "#selection-summary", "HX-Reswap": "outerHTML"}
        if snapshot:
            headers["HX-Trigger"] = "phase2-state-changed"
        return render(request, "partials/selection.html", context, status_code=422, headers=headers)
    unclear = "goal_unclear" in form
    if "remember_goal" in form and (goal != session.goal or unclear != session.goal_unclear):
        try:
            session = services.update_session(inspection_id, goal=goal, goal_unclear=unclear)
        except InvalidInput as exc:
            if not is_htmx(request):
                raise
            return render(request, "partials/goal_status.html", {
                "session": services.get_session(inspection_id), "saved": False, "goal_error": str(exc),
            }, status_code=422, headers={"HX-Retarget": "#goal-status", "HX-Reswap": "outerHTML"})
    call = services.suggest(inspection_id, element_ids, goal, fresh="fresh" in form)
    if not is_htmx(request):
        return redirect(f"/inspections/{quote(inspection_id)}?call={quote(call.call_id)}#model-result")
    # Read the session again: a reused answer gets the assumption answers the tester gave it before.
    session = services.get_session(inspection_id)
    calls = services.list_model_calls(inspection_id)
    events = services.list_events(inspection_id)
    context = {
        "config": services.get_config(),
        "result": result_context(inspection, call, session, calls, events),
        "calls": calls,
        "artifact_links": artifact_links(calls, events, history),
        "events": events,
        "inspection": inspection,
        "session": session,
    }
    if snapshot:
        context["selection"] = selection_context(inspection, session)
    return render(request, "partials/suggest_response.html", context,
                  headers={"HX-Trigger": "phase2-state-changed"})


@router.get("/ui/inspections/{inspection_id}/calls/{call_id}", response_class=HTMLResponse)
def call_fragment(request: Request, inspection_id: str, call_id: str, services: ServicesDep):
    """Show an earlier model call from the history in the answer panel."""
    inspection = services.get_inspection(inspection_id)
    calls = services.list_model_calls(inspection_id)
    call = find_call(answer_calls(calls), call_id)
    context = {"config": services.get_config(), "inspection": inspection,
               "result": result_context(inspection, call, services.get_session(inspection_id), calls,
                                        services.list_events(inspection_id))}
    return render(request, "partials/model_result.html", context)


@router.post("/ui/inspections/{inspection_id}/explain", dependencies=[Depends(reviewed_model_form)])
def explain_goal(inspection_id: str, form: FormDep, services: ServicesDep):
    """Replace the entire saved goal, then ask once. A failed call leaves the correction saved."""
    goal = first(form, "goal").strip()
    inspection = services.get_inspection(inspection_id)
    session = services.get_session(inspection_id)
    calls = services.list_model_calls(inspection_id)
    source = find_call(answer_calls(calls), first(form, "call_id"))
    review = result_context(inspection, source, session, calls)
    if (not source.response or not review["current"] or not first(form, "reviewed_provider")
            or not first(form, "reviewed_model")
            or first(form, "reviewed_scope") != ("all" if review["whole_scope"] else "selection")
            or first(form, "reviewed_questions") != str(int(session.goal_unclear))):
        raise InvalidInput("The goal, selection or answer changed. Review the latest model answer before correcting it.")
    if not goal or goal == session.goal.strip():
        raise InvalidInput("Change the goal before sending it. Use Ask again to repeat the same request.")
    if any(item.goal is None or item.goal.strip() == goal for item in session.clarifications):
        raise InvalidInput("This wording would bring back saved answers. Use different wording for a fresh goal, "
                           "or review the earlier answers under the inspection goal before reusing it.")
    saved = services.update_session(inspection_id, goal=goal, goal_unclear="goal_unclear" in form,
                                    expected_session=session)
    call = services.suggest(inspection_id, saved.selected_element_ids, saved.goal, fresh=True)
    return redirect(f"/inspections/{quote(inspection_id)}?call={quote(call.call_id)}#model-result")


@router.post("/ui/inspections/{inspection_id}/assumptions", response_class=HTMLResponse)
def answer_assumption(request: Request, inspection_id: str, form: FormDep, services: ServicesDep):
    """The Confirm and Reject buttons next to each assumption of a model answer."""
    call_id, answer = first(form, "call_id"), first(form, "answer")
    if not first(form, "index").isdigit():
        raise InvalidInput("The assumption number must be a whole number.")
    if answer not in ("confirmed", "rejected"):
        raise InvalidInput("The answer must be confirmed or rejected.")
    index = int(first(form, "index"))
    inspection = services.get_inspection(inspection_id)
    calls = services.list_model_calls(inspection_id)
    call = find_call(calls, call_id)
    if call.response is None or index >= len(call.response.assumptions):
        raise NotFound(f"Model call {call_id} has no assumption number {index + 1}.")
    session = services.answer_assumption(inspection_id, call_id, index, answer)
    if not is_htmx(request):
        return redirect(f"/inspections/{quote(inspection_id)}?call={quote(call_id)}#model-result")
    return render(request, "partials/assumption_saved.html", {
        "result": result_context(inspection, call, session, calls, services.list_events(inspection_id)),
        "item": call.response.assumptions[index],
        "index": index,
    })


@router.post("/ui/inspections/{inspection_id}/clarifications", response_class=HTMLResponse)
def answer_clarification(request: Request, inspection_id: str, form: FormDep, services: ServicesDep):
    """Save the tester's typed answer to one of the model's clarifying questions.

    The answer is the tester's own text; the model layer sends it with the next call as the tester's
    requirements, apart from the page data."""
    call_id, answer = first(form, "call_id"), first(form, "answer").strip()
    if not first(form, "index").isdigit():
        raise InvalidInput("The question number must be a whole number.")
    index = int(first(form, "index"))
    inspection = services.get_inspection(inspection_id)
    calls = services.list_model_calls(inspection_id)
    call = find_call(calls, call_id)
    if call.response is None or index >= len(call.response.clarifying_questions):
        raise InvalidInput(f"Model call {call_id} has no question number {index + 1}.")
    question = call.response.clarifying_questions[index]
    session = services.get_session(inspection_id)
    context = {"question": question, "index": index, "session": session}
    try:
        if not answer:
            raise InvalidInput("Type an answer before saving it.")
        session = services.answer_clarification(inspection_id, call_id, index, answer)
    except InvalidInput as exc:
        if not is_htmx(request):
            raise
        # Keep the question and what was typed on screen, with the reason next to the box.
        context.update(result=result_context(inspection, call, session, calls), error=str(exc), typed=answer)
        return render(request, "partials/clarify_question.html", context, status_code=422)
    if not is_htmx(request):
        return redirect(f"/inspections/{quote(inspection_id)}?call={quote(call_id)}#clarify")
    context.update(result=result_context(inspection, call, session, calls, services.list_events(inspection_id)),
                   session=session, just_saved=True)
    return render(request, "partials/clarification_saved.html", context)


@router.post("/ui/inspections/{inspection_id}/live-map")
def open_live_map(inspection_id: str, form: FormDep, services: ServicesDep):
    """Capture a fresh pass so each live marker has an exact node and finding in that pass."""
    inspection = services.get_inspection(inspection_id)
    address = inspection.url
    if inspection.final_url and origin_of(inspection.final_url) == origin_of(address):
        address = inspection.final_url
    new_id = services.start_inspection(address, parent_inspection_id=inspection_id, live_map=True,
                                       refresh_map_assets=first(form, "refresh_map_assets") == "1",
                                       live_load_site_resources=first(form, "load_site_resources") == "1")
    return redirect(f"/inspections/{quote(new_id)}")


@router.post("/ui/inspections/{inspection_id}/finish-live-map")
def finish_live_map(inspection_id: str, services: ServicesDep):
    services.finish_live_map(inspection_id)
    return redirect(f"/inspections/{quote(inspection_id)}")


@router.get("/ui/inspections/{inspection_id}/screenshot")
def screenshot(inspection_id: str, services: ServicesDep):
    return FileResponse(services.screenshot_file(inspection_id), media_type="image/png")


@router.get("/ui/inspections/{inspection_id}/export")
def export(inspection_id: str, services: ServicesDep, shape: Literal["native", "design"] = "native"):
    """Download the inspection as JSON: the app's own shape, or the design's page-record shape."""
    data = services.export_inspection(inspection_id, shape)
    safe_name = re.sub(r"[^A-Za-z0-9_.-]", "_", inspection_id)
    headers = {"Content-Disposition": f'attachment; filename="{safe_name}-{shape}.json"'}
    return JSONResponse(data, headers=headers)


# --------------------------------------------------------------------------------------------
# Phase 2 pages
# --------------------------------------------------------------------------------------------
# The test plan, test run and maintenance pages live in their own modules, so
# the tasks that build them never edit this file. They build their routers on `PageRoute` and the
# helpers of wta/ui/page_route.py, never on this module, so they load in any order; this module
# includes their routers here, at the very end.
PHASE2_PAGE_MODULES = (
    "wta.ui.routes_plan", "wta.ui.routes_runs", "wta.ui.routes_maintenance",
    "wta.ui.routes_workbench", "wta.ui.routes_portable", "wta.ui.routes_quality",
    "wta.ui.routes_bdd",
)

include_routes(router, PHASE2_PAGE_MODULES)
