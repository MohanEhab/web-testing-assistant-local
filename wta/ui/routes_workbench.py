"""Read-only tester workbench for a single recorded run."""
from __future__ import annotations

from typing import Annotated, Protocol

from fastapi import APIRouter, Depends, Request

from wta.ui.page_route import PageRoute, get_services, render

router = APIRouter(route_class=PageRoute)


class WorkbenchReader(Protocol):
    def build_workbench(self, run_id: str, *, diagnostics: bool = False) -> dict: ...


WorkbenchDep = Annotated[WorkbenchReader, Depends(get_services)]


@router.get("/runs/{run_id}/workbench")
def workbench_page(request: Request, run_id: str, core: WorkbenchDep, diagnostics: bool = False):
    context = core.build_workbench(run_id, diagnostics=diagnostics)
    return render(request, "workbench.html", {**context, "active": "runs"}, headers={"Cache-Control": "no-store"})
