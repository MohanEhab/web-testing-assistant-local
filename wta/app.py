"""Builds the FastAPI app.

The app has three parts:
- the JSON API from wta/api/ under /api (the automatic /docs page stays on);
- the web pages from wta/ui/routes.py at /, included only when that module imports, so the API keeps
  working while the pages are still being built;
- the files in web/static/ at /static.

When the app starts, inspections that a stopped app left "running", and test runs it left "queued" or
"running", are marked failed. A recovery that fails is logged and does not stop the app from starting.
Start it with `python -m wta` (see wta/__main__.py), which listens on 127.0.0.1:8000 only.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import APIRouter, FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from wta import __version__, config, services
from wta.api import router as api_router
from wta.local_requests import LocalRequests
from wta.protocols import InvalidInput, NotFound

log = logging.getLogger(__name__)

API_PREFIX = "/api"


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Run once when the server starts, before it answers any request.

    Each recovery runs on its own: if one raises (for example because the store cannot be read), the
    error and its traceback are logged, the other recovery still runs, and the app still starts, so the
    tester can reach the pages and see what is wrong instead of a server that never comes up.
    """
    try:
        marked = services.recover_interrupted_inspections()
    except Exception:
        log.exception("could not mark interrupted inspections as failed; the app starts anyway")
    else:
        if marked:
            log.warning("marked %d interrupted inspection(s) as failed: %s", len(marked), ", ".join(marked))
    try:
        runs = services.recover_interrupted_runs()
    except Exception:
        log.exception("could not mark interrupted test runs as failed; the app starts anyway")
    else:
        if runs:
            log.warning("marked %d interrupted test run(s) as failed: %s", len(runs), ", ".join(runs))
    yield


def create_app() -> FastAPI:
    """A new app with the API, the pages (when they import), the static files and the error answers."""
    app = FastAPI(
        title="Human-in-the-Loop Web Testing Assistant",
        version=__version__,
        description="Inspect a page, choose elements, and ask the model for test ideas the tester reviews.",
        lifespan=_lifespan,
    )
    app.add_middleware(LocalRequests)
    app.include_router(api_router, prefix=API_PREFIX)

    pages = _page_router()
    if pages is not None:
        app.include_router(pages)
    else:
        @app.get("/", include_in_schema=False)
        def home() -> RedirectResponse:
            """Without the pages, the start address opens the API's /docs page."""
            return RedirectResponse("/docs")

    if config.STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=config.STATIC_DIR), name="static")

    app.add_exception_handler(NotFound, _not_found)
    app.add_exception_handler(InvalidInput, _invalid_input)
    app.add_exception_handler(RequestValidationError, _request_not_valid)
    return app


def _page_router() -> Optional[APIRouter]:
    """The UI's page router, or None when wta/ui/routes.py is missing or does not import."""
    try:
        from wta.ui.routes import router
    except Exception:
        log.exception("the web pages (wta/ui/routes.py) could not be loaded; only the API is served")
        return None
    return router


# ------------------------------------------------------------------------------ error answers


def _message(error: Exception) -> str:
    """The plain message of an error. NotFound is a KeyError, whose str() would add quotes."""
    return str(error.args[0]) if error.args else type(error).__name__


async def _not_found(request: Request, error: Exception) -> JSONResponse:
    return JSONResponse({"detail": _message(error)}, status_code=404)


async def _invalid_input(request: Request, error: Exception) -> JSONResponse:
    return JSONResponse({"detail": _message(error)}, status_code=422)


async def _request_not_valid(request: Request, error: Exception) -> Response:
    """A request whose body or query does not have the right shape.

    API answers keep the contract's {"detail": "<one sentence>"} shape, for example
    "url: Field required". Page requests keep FastAPI's own answer.
    """
    if not request.url.path.startswith(API_PREFIX + "/"):
        return await request_validation_exception_handler(request, error)
    problems = []
    for problem in error.errors():
        place = ".".join(str(part) for part in problem.get("loc", ()) if part not in ("body", "query", "path"))
        problems.append(f"{place or 'request body'}: {problem.get('msg', 'not valid')}")
    return JSONResponse({"detail": "; ".join(problems) or "the request is not valid"}, status_code=422)


app = create_app()
