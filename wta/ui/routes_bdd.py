"""Business feature authoring and review pages for one finished inspection."""

from __future__ import annotations

from hashlib import sha256

from fastapi import APIRouter, Request
from fastapi.responses import Response

from wta.business_scenarios import compile_feature, controls
from wta.protocols import InvalidInput
from wta.scenario_records import feature_download, save_feature, scenario_history
from wta.ui.page_route import FormDep, PageRoute, ServicesDep, first, redirect, render

router = APIRouter(route_class=PageRoute)
_EDITOR = "/inspections/{inspection_id}/scenarios"


def _preview_digest(source: str) -> str:
    # Browsers submit textarea line endings as CRLF, regardless of the rendering platform.
    return sha256(source.replace("\r\n", "\n").replace("\r", "\n").encode()).hexdigest()


def _editor(request, inspection, source="", preview=None, error=None):
    return render(request, "business_scenarios.html", {
        "inspection": inspection, "source": source, "preview": preview, "problem": error,
        "preview_digest": _preview_digest(source) if preview else None,
        "controls": controls(inspection).values(), "features": scenario_history(inspection.inspection_id),
    }, status_code=422 if error else 200, headers={"Cache-Control": "no-store"})


@router.get(_EDITOR)
def editor(request: Request, inspection_id: str, core: ServicesDep):
    return _editor(request, core.get_inspection(inspection_id))


@router.post(_EDITOR + "/preview")
def preview(request: Request, inspection_id: str, core: ServicesDep, form: FormDep):
    inspection = core.get_inspection(inspection_id)
    source = first(form, "source")
    try:
        draft = compile_feature(source, inspection)
    except InvalidInput as exc:
        return _editor(request, inspection, source, error=str(exc))
    return _editor(request, inspection, source, preview=draft)


@router.post(_EDITOR + "/save")
def save(request: Request, inspection_id: str, core: ServicesDep, form: FormDep):
    inspection = core.get_inspection(inspection_id)
    source = first(form, "source")
    if first(form, "preview_digest") != _preview_digest(source):
        return _editor(request, inspection, source, error="Preview the changed feature before saving it.")
    try:
        plan_id = save_feature(source, inspection)
    except InvalidInput as exc:
        return _editor(request, inspection, source, error=str(exc))
    return redirect(f"/plans/{plan_id}")


@router.get("/plans/{plan_id}/scenarios.feature")
def download(plan_id: str):
    source = feature_download(plan_id)
    return Response(source, media_type="text/plain; charset=utf-8", headers={
        "Content-Disposition": 'attachment; filename="business-scenarios.feature"',
        "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
    })
