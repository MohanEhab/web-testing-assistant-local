"""What every page module shares: the HTML error route class `PageRoute` and the page helpers.

wta/ui/routes.py (the Phase 1 pages) and the Phase 2 page modules (wta/ui/routes_plan.py,
routes_runs.py and routes_maintenance.py) all build on this module. It imports neither wta/ui/routes.py
nor any page module, so any of them can be imported first and there is no import cycle: wta/ui/routes.py
imports the page modules at its end and includes their routers with `include_routes`.

- `PageRoute` turns the services' NotFound and InvalidInput into the HTML error page (or the error
  fragment for an htmx request).
- `ServicesDep` gives a route the services through `get_services()`, which the tests replace with a
  fake; `FormDep` and `first` read a posted form; `render`, `is_htmx` and `redirect` answer.
- The template environment has autoescape on for every template: text from the inspected page is shown,
  never interpreted.

wta/ui/routes.py offers every name here too, as the very same objects.
"""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Annotated, Optional
from urllib.parse import parse_qs

import jinja2
from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.routing import APIRoute
from fastapi.templating import Jinja2Templates

from wta.protocols import InvalidInput, NotFound, Services
from wta.recipient import CHANGED, reviewed_recipient
from wta.ui import view

APP_DIR = Path(__file__).resolve().parents[2]
TEMPLATES_DIR = APP_DIR / "web" / "templates"

# Autoescape is on for every template: text from the inspected page is shown, never interpreted.
_env = jinja2.Environment(
    loader=jinja2.FileSystemLoader(str(TEMPLATES_DIR)),
    autoescape=True,
    undefined=jinja2.StrictUndefined,  # a misspelt variable fails loudly in the tests
    trim_blocks=True,
    lstrip_blocks=True,
)
view.register_filters(_env)
_env.globals["call_status"] = view.call_status
templates = Jinja2Templates(env=_env)

# Sent with every HTML response. The pages load scripts only from this server, so even if some page
# text were ever shown unescaped by mistake, a browser would refuse to run it.
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


def get_services() -> Services:
    """Return the services module. It is imported here, when a request needs it, and not at the top of
    the file, so the UI can be loaded and tested with a fake before the real services exist."""
    from wta import services

    return services


ServicesDep = Annotated[Services, Depends(get_services)]


def render(request: Request, name: str, context: dict, status_code: int = 200,
           headers: Optional[dict] = None) -> HTMLResponse:
    context.setdefault("active", "")
    context.setdefault("config", {})
    all_headers = {**SECURITY_HEADERS, **(headers or {})}
    return templates.TemplateResponse(request, name, context, status_code=status_code, headers=all_headers)


def is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


def redirect(url: str) -> RedirectResponse:
    """303 makes the browser follow the redirect with a GET, so a reload never re-posts the form."""
    return RedirectResponse(url, status_code=303)


class PageRoute(APIRoute):
    """Turns the services' NotFound and InvalidInput errors into an HTML answer (404 or 422).

    A full error page for a normal request, a small error fragment for an htmx request. This keeps a
    try/except for the two errors out of every single route."""

    def get_route_handler(self):
        handle_request = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handle_request(request)
            except NotFound as exc:
                # The services word each NotFound as a sentence ("No inspection has the id ..."), so it is
                # shown as written.
                message = str(exc.args[0]) if exc.args else "Nothing was found at this address."
                return _error(request, 404, "Not found", message)
            except InvalidInput as exc:
                return _error(request, 422, "Input not accepted", str(exc))

        return handle


def _error(request: Request, status_code: int, title: str, message: str) -> HTMLResponse:
    template = "partials/error.html" if is_htmx(request) else "error.html"
    context = {"title": title, "message": message}
    if status_code == 422 and request.path_params.get("plan_id"):
        context["review_plan_id"] = request.path_params["plan_id"]
    elif status_code == 422 and request.path_params.get("code_id"):
        context["review_code_id"] = request.path_params["code_id"]
    return render(request, template, context, status_code=status_code)


async def read_form(request: Request) -> dict[str, list[str]]:
    """Read a form sent as application/x-www-form-urlencoded, which is what browsers and htmx send.

    FastAPI's Form() needs the python-multipart package, which is not installed; plain forms do not
    need it, so the standard library parses the body. Each name maps to the list of its values,
    because a group of tick boxes sends the same name several times."""
    if not request.headers.get("content-type", "").startswith("application/x-www-form-urlencoded"):
        return {}
    body = await request.body()
    return parse_qs(body.decode("utf-8", errors="replace"), keep_blank_values=True)


FormDep = Annotated[dict[str, list[str]], Depends(read_form)]


def first(form: dict[str, list[str]], name: str) -> str:
    values = form.get(name)
    return values[0] if values else ""


async def reviewed_model_form(form: FormDep, services: ServicesDep):
    """Bind live generation to the provider/model displayed when the tester reviewed the form."""
    config = services.get_config()
    provider = config.get("provider_identity") or config.get("provider", "")
    model = config.get("model", "")
    bound = "reviewed_provider" in form or "reviewed_model" in form
    if bound or config.get("provider") == "openai-compatible":
        if form.get("reviewed_provider") != [provider] or form.get("reviewed_model") != [model]:
            raise InvalidInput(CHANGED)
    with reviewed_recipient(provider, model):
        yield


def include_routes(target: APIRouter, module_names: tuple[str, ...]) -> None:
    """Add the routes of each named module's `router` to `target`, in order."""
    for name in module_names:
        target.include_router(importlib.import_module(name).router)
