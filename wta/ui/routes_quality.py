"""Tester-controlled, local assertion challenges and a public offline benchmark."""

from __future__ import annotations

import json
from dataclasses import asdict
from urllib.parse import parse_qs

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse
from playwright.sync_api import Error as BrowserError
from starlette.concurrency import run_in_threadpool

from wta import quality_lab
from wta.local_requests import foreign_browser_write
from wta.ui.page_route import PageRoute, render

router = APIRouter(route_class=PageRoute, include_in_schema=False)


def _page(request: Request, *, form: dict | None = None, results=None, candidate=None,
          candidate_input: str | None = None, error: str = "", status: int = 200):
    return render(request, "quality_lab.html", {"active": "quality", "card": quality_lab.scorecard(),
                  "form": form if form is not None else asdict(quality_lab.EXAMPLE),
                  "results": results, "candidate": candidate, "candidate_input": candidate_input, "error": error}, status_code=status,
                  headers={"Cache-Control": "no-store"})


@router.get("/quality-lab", response_class=HTMLResponse)
def quality_page(request: Request):
    return _page(request)


@router.get("/quality-lab/scorecard.json")
def scorecard_download():
    return JSONResponse(quality_lab.scorecard(), headers={"Content-Disposition": 'attachment; filename="plan-scorecard.json"'})


@router.get("/quality-lab/responses.json")
def sample_responses():
    return JSONResponse(quality_lab.baseline_responses(), headers={"Content-Disposition": 'attachment; filename="public-plan-responses.json"'})


async def _read_fields(request: Request, keys: tuple[str, ...], max_bytes: int) -> dict | HTMLResponse:
    if foreign_browser_write(request.headers, str(request.base_url).rstrip("/")):
        return _page(request, error="Open the quality lab on this app to run a challenge.", status=403)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > max_bytes:
            return _page(request, error="The submitted input exceeds the size limit.", status=413)
        body.extend(chunk)
    try:
        fields = parse_qs(body.decode("utf-8"), keep_blank_values=True, max_num_fields=len(keys))
        return {key: fields[key][0] for key in keys}
    except (KeyError, ValueError):
        return _page(request, error="Complete each required field and submit the form again.", status=422)


@router.post("/quality-lab/compare", response_class=HTMLResponse)
async def compare(request: Request):
    data = await _read_fields(request, ("candidate",), 98304)
    if isinstance(data, HTMLResponse):
        return data
    try:
        responses = json.loads(data["candidate"])
        if not isinstance(responses, dict) or set(responses) - {case.key for case in quality_lab.SCENARIOS}:
            raise ValueError
    except (ValueError, RecursionError):
        return _page(request, candidate_input=data["candidate"],
                     error="Use a JSON object keyed by the public case IDs in the response template.", status=422)
    report = quality_lab.scorecard(responses)
    if request.query_params.get("format") == "json":
        return JSONResponse(report, headers={"Content-Disposition": 'attachment; filename="candidate-scorecard.json"',
                                            "Cache-Control": "no-store"})
    return _page(request, candidate=report, candidate_input=data["candidate"])


@router.post("/quality-lab/challenge", response_class=HTMLResponse)
async def challenge(request: Request):
    data = await _read_fields(request, tuple(asdict(quality_lab.EXAMPLE)), 8192)
    if isinstance(data, HTMLResponse):
        return data
    try:
        sample = quality_lab.Challenge(**data)
        result = await run_in_threadpool(quality_lab.run_challenge, sample)
    except ValueError as problem:
        return _page(request, form=data, error=str(problem), status=422)
    except quality_lab.ChallengeBusy:
        return _page(request, form=data, error="Another challenge is running. Try again in a moment.", status=429)
    except BrowserError:
        return _page(request, form=data, error="Chromium could not finish the fixture. Check the local Playwright browser installation and retry.", status=503)
    return _page(request, form=data, results=result)
