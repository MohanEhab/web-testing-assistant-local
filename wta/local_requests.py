"""Accept local browser actions from the assistant's own origin and support direct CLI clients."""

from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send


def foreign_browser_write(headers: Headers, origin: str) -> bool:
    site = headers.get("sec-fetch-site")
    # Chromium submits no-referrer forms with an opaque Origin. The browser
    # independently supplies the forbidden-to-JavaScript Fetch Metadata header.
    accepted_origins = {origin, "null"} if site == "same-origin" else {origin}
    return (site in {"cross-site", "same-site"}
            or any(value not in accepted_origins for value in headers.getlist("origin"))
            or any(ref != origin and not ref.startswith(origin + "/") for ref in headers.getlist("referer")))


class LocalRequests:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        # The server tuple comes from the listener, independently of the client's Host header.
        scheme = scope["scheme"]
        default_port = 443 if scheme == "https" else 80
        listener, port = scope.get("server") or (None, None)
        port = port or default_port
        names = {"127.0.0.1", "localhost"}
        if listener:
            names.add(listener)
        authorities = {f"{name}:{port}" for name in names}
        if port == default_port:
            authorities.update(names)
        hosts = headers.getlist("host")
        if len(hosts) != 1 or hosts[0].lower() not in authorities:
            await PlainTextResponse("Use the local Web Testing Assistant address.", 400)(scope, receive, send)
            return
        if scope["method"] not in {"GET", "HEAD", "OPTIONS"}:
            authority = hosts[0].lower()
            if port == default_port:
                authority = authority.removesuffix(f":{port}")
            origin = f"{scheme}://{authority}"
            if foreign_browser_write(headers, origin):
                response = PlainTextResponse("Open the local app to perform this action.", 403,
                                             headers={"Cache-Control": "no-store"})
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
