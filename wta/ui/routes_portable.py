"""Review and download the selected files of an approved Playwright run."""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import Response

from wta.portable_suite import prepare_suite
from wta.protocols import InvalidInput
from wta.ui.page_route import FormDep, PageRoute, first, render

router = APIRouter(route_class=PageRoute)


@router.get("/runs/{run_id}/portable-suite")
def preview(request: Request, run_id: str):
    suite = prepare_suite(run_id)
    return render(request, "portable_suite.html", {"suite": suite, "run_id": run_id},
                  headers={"Cache-Control": "no-store"})


@router.post("/runs/{run_id}/portable-suite/download")
def download(run_id: str, form: FormDep):
    if first(form, "confirm") != "yes":
        raise InvalidInput("Review the source and confirm it is suitable for export.")
    suite = prepare_suite(run_id)
    if first(form, "digest") != suite.digest:
        raise InvalidInput("Open the current export review before downloading.")
    return Response(suite.archive(), media_type="application/zip", headers={
        "Content-Disposition": 'attachment; filename="approved-playwright-suite.zip"',
        "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
    })
