"""Reuse explicitly public responses already delivered to an ordinary Chromium inspection.

Workers never contact asset hosts to populate this cache. Chromium's decoded byte counts bound
body reads; URL digests identify local files, and a completed manifest binds them to one origin.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError

from wta.inspector.findings import origin_of

MAX_ITEM = 2 * 1024 * 1024
MAX_TOTAL = 12 * 1024 * 1024
MAX_ITEMS = 96
MAX_CANDIDATES = 192
MAX_AGE = 86400
MANIFEST = "manifest.json"
MIMES = {"stylesheet": {"text/css"}, "font": {"font/woff", "font/woff2", "application/font-woff"},
         "image": {"image/png", "image/jpeg", "image/gif", "image/webp", "image/avif", "image/x-icon", "image/vnd.microsoft.icon"}}
SCRIPT_MIMES = {"text/javascript", "application/javascript", "application/x-javascript",
                "text/ecmascript", "application/ecmascript"}
DISPLAY_MIMES = {**MIMES, "script": SCRIPT_MIMES, "image": MIMES["image"] | {"image/svg+xml"}}
MAX_DISPLAY_ITEMS = 384
MAX_DISPLAY_TOTAL = 32 * 1024 * 1024
MAX_DISPLAY_ITEM = 6 * 1024 * 1024
_PUBLIC_HEADERS = {":method", ":authority", ":scheme", ":path", "accept", "accept-encoding",
                   "accept-language", "cache-control", "connection", "dnt",
                   "host", "if-modified-since", "if-none-match", "origin", "pragma", "priority", "referer",
                   "upgrade-insecure-requests", "user-agent"}


def _key(url):
    return hashlib.sha256(url.encode("utf8")).hexdigest()


def _eligible_url(url, origin):
    if len(url) > 2048:
        return False
    try:
        parts = urlsplit(url)
        return (parts.scheme in {"http", "https"} and parts.hostname and parts.username is None
                and parts.password is None and not parts.fragment and origin_of(url) != origin
                and (parts.scheme == "https" or parts.hostname in {"localhost", "127.0.0.1", "::1"})
                and (not parts.query or re.fullmatch(r"(?:v|ver|version)=[a-zA-Z0-9._-]{1,48}", parts.query)))
    except ValueError:
        return False


def _anonymous(headers):
    return all(k in _PUBLIC_HEADERS or k.startswith(("sec-ch-", "sec-fetch-")) for k in headers)


def allow_preparation_request(request, page, origin, start_url):
    try:
        if (request.frame != page.main_frame or request.method != "GET" or request.redirected_from
                or not _anonymous(request.all_headers())):
            return False
        if request.is_navigation_request():
            expected = urlsplit(start_url)
            observed = urlsplit(request.url)
            return (request.resource_type == "document" and origin_of(request.url) == origin
                    and (observed.path or "/", observed.query) == (expected.path or "/", expected.query))
        return (request.resource_type in DISPLAY_MIMES and
                (origin_of(request.url) == origin or _eligible_url(request.url, origin)))
    except PlaywrightError:
        return False


def guard_preparation_responses(context, page):
    # Chromium routes do not intercept the second hop of an HTTP redirect. Stop it at
    # response headers, before Chromium starts that hop. Keep the browser's native body.
    session = context.new_cdp_session(page)
    def response(event):
        request_id = event["requestId"]
        try:
            if 300 <= event.get("responseStatusCode", 0) < 400:
                session.send("Fetch.failRequest", {"requestId": request_id, "errorReason": "BlockedByClient"})
            else:
                session.send("Fetch.continueResponse", {"requestId": request_id})
        except PlaywrightError:
            pass  # The browser can close a request during preparation teardown.
    session.on("Fetch.requestPaused", response)
    session.send("Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": "Response"}]})


def _metadata(kind, headers, origin, now, mimes=MIMES):
    ctype = headers.get("content-type", "").lower()
    mime = ctype.split(";", 1)[0].strip()
    directives = {part.strip().lower().partition("=")[0]: part.strip().lower().partition("=")[2]
                  for part in headers.get("cache-control", "").split(",")}
    vary = {v.strip().lower() for v in headers.get("vary", "").split(",")}
    if (mime not in mimes[kind] or "public" not in directives or directives.keys() & {"no-store", "no-cache", "private"}
            or not vary <= {"", "origin", "accept-encoding"} or any(k in headers for k in (
                "set-cookie", "set-cookie2", "www-authenticate", "proxy-authenticate", "authentication-info",
                "content-disposition", "access-control-allow-credentials"))):
        return None
    age, ttl = headers.get("age", "0"), directives.get("max-age", "")
    if not re.fullmatch(r"[0-9]{1,12}", age) or not re.fullmatch(r"[0-9]{1,12}", ttl):
        return None
    remaining = min(MAX_AGE, int(ttl) - int(age))
    if remaining <= 0 or (kind == "stylesheet" and ";" in ctype and not re.fullmatch(
            r'text/css\s*;\s*charset\s*=\s*"?utf-8"?', ctype)):
        return None
    replay = {"content-type": mime, "x-content-type-options": "nosniff", "cache-control": "no-store"}
    cors = headers.get("access-control-allow-origin", "")
    if cors in {"*", origin}:
        replay["access-control-allow-origin"] = cors
    corp = headers.get("cross-origin-resource-policy", "")
    if corp in {"cross-origin", "same-origin", "same-site"}:
        replay["cross-origin-resource-policy"] = corp
    return {"kind": kind, "headers": replay, "expires": now + remaining}


def _matches(body, mime):
    if mime == "text/css" or mime in SCRIPT_MIMES or mime == "image/svg+xml":
        try:
            text = body.decode("utf-8-sig").lstrip()
            if mime == "image/svg+xml":
                return bool(re.match(r"(?:<\?xml[^?]*\?>\s*)?<svg(?:\s|>)", text)) and b"\x00" not in body
            return not text.startswith("<") and b"\x00" not in body
        except UnicodeDecodeError:
            return False
    if mime == "image/webp":
        return body[:4] == b"RIFF" and body[8:12] == b"WEBP"
    if mime == "image/avif":
        return body[4:8] == b"ftyp" and body[8:12] in {b"avif", b"avis"}
    signatures = {"image/png": (b"\x89PNG\r\n\x1a\n",), "image/jpeg": (b"\xff\xd8\xff",),
                  "image/gif": (b"GIF87a", b"GIF89a"), "image/x-icon": (b"\x00\x00\x01\x00",),
                  "image/vnd.microsoft.icon": (b"\x00\x00\x01\x00",), "font/woff": (b"wOFF",),
                  "application/font-woff": (b"wOFF",), "font/woff2": (b"wOF2",)}
    return body.startswith(signatures[mime])


class PassiveCollector:
    def __init__(self, context, page, origin, *, memory_only=False):
        self.page, self.origin = page, origin
        self.memory_only = memory_only
        self.mimes = DISPLAY_MIMES if memory_only else MIMES
        self.max_candidates = MAX_DISPLAY_ITEMS if memory_only else MAX_CANDIDATES
        self.max_items = MAX_DISPLAY_ITEMS if memory_only else MAX_ITEMS
        self.max_total = MAX_DISPLAY_TOTAL if memory_only else MAX_TOTAL
        self.max_item = MAX_DISPLAY_ITEM if memory_only else MAX_ITEM
        self.responses, self.ids, self.sizes = {}, {}, {}
        self.completed = set()
        self.private_document = False
        try:
            wire = context.new_cdp_session(page)
            wire.on("Network.responseReceived", self._response_id)
            wire.on("Network.dataReceived", self._size)
            wire.on("Network.loadingFinished", self._finished)
            wire.send("Network.enable", {"maxTotalBufferSize":self.max_total, "maxResourceBufferSize":self.max_item})
            page.on("response", self._response)
        except (AttributeError, PlaywrightError):
            pass  # A browser without decoded size accounting can still finish the inspection.

    def _response_id(self, event):
        url = event["response"]["url"]
        if (len(self.ids) < self.max_candidates and event.get("type", "").lower() in self.mimes
                and _eligible_url(url, self.origin)):
            self.ids[event["requestId"]] = url
            self.sizes[url] = 0

    def _size(self, event):
        url = self.ids.get(event["requestId"])
        if url is not None:
            self.sizes[url] += event["dataLength"]

    def _finished(self, event):
        url = self.ids.get(event["requestId"])
        if url is not None:
            self.completed.add(url)

    def _response(self, response):
        request, url = response.request, response.url
        try:
            if request.frame != self.page.main_frame:
                return
            if request.resource_type == "document":
                self.private_document |= not _anonymous(request.all_headers())
            elif (request.resource_type in self.mimes and _eligible_url(url, self.origin)
                  and (url in self.responses or len(self.responses) < self.max_candidates)):
                # Two responses to the same URL can differ. Never mix their headers and bytes.
                self.responses[url] = None if url in self.responses else response
        except PlaywrightError:
            self.private_document = True

    def _eligible_bodies(self, private=False, verify_stylesheet=None):
        if self.private_document or (private and verify_stylesheet is None):
            return
        decoded_read = count = 0
        for url, response in self.responses.items():
            if count >= self.max_items:
                break
            size = self.sizes.get(url, 0)
            if (response is None or url not in self.completed or not 0 < size <= min(self.max_item, self.max_total-decoded_read)
                    or response.status != 200 or response.request.method != "GET" or response.request.redirected_from):
                continue
            try:
                if not _anonymous(response.request.all_headers()):
                    continue
                kind = response.request.resource_type
                meta = _metadata(kind, response.all_headers(), self.origin, time.time(), self.mimes)
                if meta is None:
                    continue
                if self.memory_only or private:
                    filename = urlsplit(url).path.rsplit("/", 1)[-1]
                    extension = {"stylesheet": "css", "script": "m?js", "image": "svg|png|gif|webp|avif|jpe?g|ico",
                                 "font": "woff2?"}[kind]
                    if ("access-control-allow-origin" not in meta["headers"]
                            or not re.search(rf"(?:^|[._-])[a-f0-9]{{7,64}}(?:[._-].*)?\.(?:{extension})$", filename, re.I)):
                        continue
                    if private and kind != "stylesheet":
                        continue
                decoded_read += size
                body = response.body()
                if len(body) != size or not _matches(body, meta["headers"]["content-type"]):
                    continue
                if private and not verify_stylesheet(body.decode("utf-8-sig")):
                    continue
                count += 1
                yield _key(url), dict(meta, size=size, digest=hashlib.sha256(body).hexdigest()), body
            except PlaywrightError:
                continue

    def save(self, directory, *, private, verify_stylesheet=None):
        if self.memory_only:
            raise ValueError("Initial display resources can only be used in memory")
        entries = {}
        try:
            directory.mkdir(parents=True, exist_ok=True)
            for key, metadata, body in self._eligible_bodies(private, verify_stylesheet):
                (directory / key).write_bytes(body)
                entries[key] = metadata
            staging = directory / "manifest.tmp"
            staging.write_text(json.dumps({"version":1, "origin":self.origin, "assets":entries}), encoding="utf8")
            staging.replace(directory / MANIFEST)
        except OSError:
            pass  # This optional local copy must not invalidate otherwise complete findings.

    def startup_resources(self):
        if not self.memory_only:
            raise ValueError("Only an opted-in memory collection can supply initial resources")
        return {key: (metadata, body) for key, metadata, body in self._eligible_bodies()}


class PassiveCache:
    def __init__(self, directory, origin, *, startup_resources=None):
        self.directory = Path(directory) if directory else None
        self.origin, self.entries = origin, {}
        self.display_resources = startup_resources if startup_resources is not None else {}
        if self.directory is None:
            return
        try:
            with (self.directory / MANIFEST).open("rb") as stream:
                data = stream.read(512 * 1024 + 1)
            manifest = json.loads(data) if len(data) <= 512 * 1024 else {}
            if manifest["version"] == 1 and manifest["origin"] == origin and isinstance(manifest["assets"], dict):
                if len(manifest["assets"]) <= MAX_ITEMS:
                    self.entries = manifest["assets"]
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def lookup(self, url, kind, *, initial_display=False):
        mimes = DISPLAY_MIMES if initial_display else MIMES
        if kind not in mimes or not _eligible_url(url, self.origin):
            return None
        key = _key(url)
        try:
            if initial_display:
                row, body = self.display_resources[key]
            else:
                row = self.entries.get(key)
            if (not row or row["kind"] != kind or not math.isfinite(row["expires"]) or row["expires"] <= time.time()
                    or not 0 < row["size"] <= (MAX_DISPLAY_ITEM if initial_display else MAX_ITEM)):
                return None
            headers = row["headers"]
            mime = headers["content-type"]
            if (mime not in mimes[kind] or headers.get("cache-control") != "no-store"
                    or headers.get("x-content-type-options") != "nosniff" or headers.keys() - {
                        "content-type", "cache-control", "x-content-type-options", "access-control-allow-origin",
                        "cross-origin-resource-policy"} or headers.get("access-control-allow-origin") not in {None,"*",self.origin}
                    or headers.get("cross-origin-resource-policy") not in {None,"cross-origin","same-origin","same-site"}):
                return None
            if not initial_display:
                with (self.directory / key).open("rb") as stream:
                    body = stream.read(row["size"] + 1)
            if len(body) == row["size"] and hashlib.sha256(body).hexdigest() == row["digest"] and _matches(body,mime):
                return body, headers
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
        return None

    def for_request(self, request, *, initial_display=False):
        """Match the anonymous request to a same-kind local response in the eligible collection."""
        entries = self.display_resources if initial_display else self.entries
        mimes = DISPLAY_MIMES if initial_display else MIMES
        if not entries or request.method != "GET" or request.resource_type not in mimes:
            return None
        try:
            if _anonymous(request.all_headers()):
                return self.lookup(request.url, request.resource_type, initial_display=initial_display)
        except PlaywrightError:
            pass
        return None
