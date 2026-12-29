"""The JSON API.

Every route is a thin wrapper over one function of wta.services, so the web pages and the API always
behave the same way. The app (wta/app.py) mounts this router under /api and turns the services'
errors into {"detail": "..."} answers: NotFound becomes 404 and InvalidInput becomes 422.

The routes are plain `def` functions, so FastAPI runs them in its thread pool and the blocking
SQLite calls never hold up the server.
"""

from __future__ import annotations

import importlib
from typing import Literal, Optional

from fastapi import APIRouter, Query
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from wta import __version__, services
from wta.models import (
    Event,
    Inspection,
    InspectionComparison,
    InspectionSummary,
    ModelCall,
    ProgressLine,
    Scope,
    TesterSession,
    UsageSummary,
)

router = APIRouter()


# ------------------------------------------------------------------------------ request bodies


class StartInspectionRequest(BaseModel):
    """Body of POST /api/inspections."""

    url: str = Field(description="The page to inspect; http or https only.")
    allow_remote_screen: bool = Field(default=False, strict=True, description=(
        "Authorize Gemini to screen this inspection's eligible page title, labels, text, nearby text and attributes, "
        "including unselected controls and captured hidden fields from the page and same-origin frames."))
    scope: Optional[Scope] = Field(default=None, description="Leave out to inspect the whole page (or keep the parent's scope).")
    headed: bool = Field(default=True, description="Show the browser window while it reads the page.")
    parent_inspection_id: Optional[str] = Field(default=None, description="Set for a rescan or a refinement.")


class StartInspectionResponse(BaseModel):
    inspection_id: str
    status: Literal["running"] = "running"


class SessionUpdateRequest(BaseModel):
    """Body of PUT /api/inspections/{id}/session. Fields left out are not changed."""

    goal: Optional[str] = None
    selected_element_ids: Optional[list[str]] = None
    goal_unclear: Optional[bool] = Field(default=None, description='The tester ticks "my goal is not clear yet".')


class AssumptionAnswerRequest(BaseModel):
    """Body of POST /api/inspections/{id}/assumptions."""

    call_id: str
    index: int = Field(description="Position of the assumption in the call's answer, starting at 0.")
    answer: Literal["confirmed", "rejected"]


class ClarificationAnswerRequest(BaseModel):
    """Body of POST /api/inspections/{id}/clarifications."""

    call_id: str
    index: int = Field(description="Position of the question in the call's clarifying_questions, starting at 0.")
    answer: str = Field(description="The tester's typed answer.")


class SuggestRequest(BaseModel):
    """Body of POST /api/model/suggest."""

    inspection_id: str
    element_ids: list[str] = Field(description="The ticked elements; an empty list sends every element in scope.")
    goal: str
    fresh: bool = Field(default=False, description="Ask the model again even when a stored answer matches.")


# ------------------------------------------------------------------------------------- routes


@router.get("/health")
def health() -> dict:
    """Is the app up, and which version is it."""
    return {"ok": True, "version": __version__}


@router.get("/config")
def get_config() -> dict:
    """Provider, model, whether a key is configured, headed default and demo mode. Never a key."""
    return services.get_config()


@router.post("/inspections", status_code=202, response_model=StartInspectionResponse)
def start_inspection(body: StartInspectionRequest) -> StartInspectionResponse:
    """Start an inspection in the background; poll its progress until it is done or failed."""
    inspection_id = services.start_inspection(
        body.url, scope=body.scope, headed=body.headed, parent_inspection_id=body.parent_inspection_id,
        allow_remote_screen=body.allow_remote_screen,
    )
    return StartInspectionResponse(inspection_id=inspection_id)


@router.get("/inspections", response_model=list[InspectionSummary])
def list_inspections() -> list[InspectionSummary]:
    """Every stored inspection, newest first."""
    return services.list_inspections()


@router.get("/inspections/{inspection_id}", response_model=Inspection)
def get_inspection(inspection_id: str) -> Inspection:
    return services.get_inspection(inspection_id)


@router.get("/inspections/{inspection_id}/progress", response_model=list[ProgressLine])
def get_progress(inspection_id: str) -> list[ProgressLine]:
    """Progress lines so far, oldest first."""
    return services.get_progress(inspection_id)


@router.get("/inspections/{inspection_id}/screenshot", response_class=FileResponse)
def get_screenshot(inspection_id: str) -> FileResponse:
    """The full-page screenshot as image/png."""
    return FileResponse(services.screenshot_file(inspection_id), media_type="image/png")


@router.get("/inspections/{inspection_id}/export")
def export_inspection(inspection_id: str, shape: Literal["native", "design"] = "native") -> JSONResponse:
    """The inspection as a JSON file download: native (as stored) or design (the page-record shape)."""
    data = services.export_inspection(inspection_id, shape=shape)
    filename = f"{inspection_id}-{shape}.json"
    return JSONResponse(data, headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.get("/inspections/{inspection_id}/session", response_model=TesterSession)
def get_session(inspection_id: str) -> TesterSession:
    return services.get_session(inspection_id)


@router.put("/inspections/{inspection_id}/session", response_model=TesterSession)
def update_session(inspection_id: str, body: SessionUpdateRequest) -> TesterSession:
    return services.update_session(
        inspection_id, goal=body.goal, selected_element_ids=body.selected_element_ids, goal_unclear=body.goal_unclear
    )


@router.post("/inspections/{inspection_id}/assumptions", response_model=TesterSession)
def answer_assumption(inspection_id: str, body: AssumptionAnswerRequest) -> TesterSession:
    return services.answer_assumption(inspection_id, body.call_id, body.index, body.answer)


@router.post("/inspections/{inspection_id}/clarifications", response_model=TesterSession)
def answer_clarification(inspection_id: str, body: ClarificationAnswerRequest) -> TesterSession:
    """Store the tester's answer to one of the model's clarifying questions; the next call sends it."""
    return services.answer_clarification(inspection_id, body.call_id, body.index, body.answer)


@router.post("/model/suggest", response_model=ModelCall)
def suggest(body: SuggestRequest) -> ModelCall:
    """Ask the model about the selected elements. A refused or failed call still comes back as a
    ModelCall with refusal_reason or error filled in."""
    return services.suggest(body.inspection_id, body.element_ids, body.goal, fresh=body.fresh)


@router.get("/model/calls", response_model=list[ModelCall])
def list_model_calls(inspection_id: Optional[str] = Query(default=None)) -> list[ModelCall]:
    """Stored model calls, newest first; only one inspection's calls when inspection_id is given."""
    return services.list_model_calls(inspection_id)


@router.get("/usage", response_model=UsageSummary)
def usage_summary() -> UsageSummary:
    """The free-quota and timing meter."""
    return services.usage_summary()


@router.get("/usage/project")
def project_usage() -> dict:
    """Read the last dashboard or monitoring data without triggering an external call."""
    from wta.project_usage import project_usage as snapshot
    return snapshot(services.usage_summary())


@router.get("/compare", response_model=InspectionComparison)
def compare(base: str = Query(), other: str = Query()) -> InspectionComparison:
    """The rescan preview: what was added, removed or changed from `base` to `other`."""
    return services.compare(base, other)


@router.get("/events", response_model=list[Event])
def list_events(inspection_id: Optional[str] = Query(default=None)) -> list[Event]:
    """The audit trail of tester actions, newest first."""
    return services.list_events(inspection_id)


# ------------------------------------------------------------------------------ Phase 2 routes
# The test plan, test run and maintenance routes live in their own modules, so
# the tasks that build them never edit this file. They are included here, at the very end, when every
# name above exists; wta/api/__init__.py imports this module, so it always loads before them.
PHASE2_ROUTE_MODULES = ("wta.api.plan_routes", "wta.api.run_routes", "wta.api.maintenance_routes")


def include_routes(target: APIRouter, module_names: tuple[str, ...]) -> None:
    """Add the routes of each named module's `router` to `target`, in order."""
    for name in module_names:
        target.include_router(importlib.import_module(name).router)


include_routes(router, PHASE2_ROUTE_MODULES)
