"""Explicit, read-only Gemini Developer API project snapshots. No Gemini API key.

Metric descriptors: https://docs.cloud.google.com/monitoring/api/metrics_gcp_d_h
REST data: https://docs.cloud.google.com/monitoring/api/ref_v3/rest/v3/projects.timeSeries/list
Pacific reset: https://ai.google.dev/gemini-api/docs/rate-limits
"""
import json
import re
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

_SCOPE = "https://www.googleapis.com/auth/monitoring.read"
_RESOURCE = "generativelanguage.googleapis.com/Location"
_METRIC = "generativelanguage.googleapis.com/quota/generate_content_free_tier_requests/"
_DAILY = "GenerateRequestsPerDayPerProjectPerModel-FreeTier"
_AUTH = "Cloud Monitoring requires local Application Default Credentials with Monitoring read access."
_MISSING = "A complete, recent free-tier daily count is unavailable. Check the project and model or try again later."
_TRANSPORT = "Cloud Monitoring did not return a complete response. Check access and try again later."
_MAX_PAGES = 8
_MAX_BYTES = 1_048_576


class MonitoringUnavailable(Exception):
    """Only fixed guidance suitable for display. Never return Google or credential errors."""


def is_valid_project(project: str) -> bool:
    return isinstance(project, str) and re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", project) is not None


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise MonitoringUnavailable(_TRANSPORT)
    return min(4.0, remaining)


def _authorize(session, endpoint, deadline):
    # Optional transitive dependency. Local user and service-account ADC may
    # refresh at Google's token endpoint. No metadata, custom hosts or redirects.
    import google.auth
    from google.auth.transport.requests import Request

    request = Request(session=session)

    def local_adc(url, method="GET", body=None, headers=None, timeout=None, **kwargs):
        if url != "https://oauth2.googleapis.com/token" or method.upper() != "POST":
            raise MonitoringUnavailable(_AUTH)
        return request(url=url, method=method, body=body, headers=headers,
                       timeout=_remaining(deadline), allow_redirects=False)

    credentials, _ = google.auth.default(scopes=[_SCOPE], request=local_adc)
    headers = {"Accept-Encoding": "identity"}
    credentials.before_request(local_adc, "GET", endpoint, headers)
    if not any(key.lower() == "authorization" and re.fullmatch(r"Bearer \S+", token, re.I)
               for key, token in headers.items()):
        raise MonitoringUnavailable(_AUTH)
    return headers


def _pages(session, endpoint, headers, params, deadline):
    seen = set()
    for _ in range(_MAX_PAGES):
        with session.get(endpoint, headers=headers, params=params, timeout=_remaining(deadline),
                         stream=True, allow_redirects=False) as response:
            if response.status_code in (401, 403):
                raise MonitoringUnavailable(_AUTH)
            if response.status_code != 200:
                raise MonitoringUnavailable(_TRANSPORT)
            raw = bytearray()
            for chunk in response.iter_content(chunk_size=65536):
                _remaining(deadline)
                if len(raw) + len(chunk) > _MAX_BYTES:
                    raise MonitoringUnavailable(_TRANSPORT)
                raw.extend(chunk)
        page = json.loads(raw)
        if page.get("executionErrors") or page.get("error") or page.get("unreachable"):
            raise MonitoringUnavailable(_TRANSPORT)
        rows = page.get("timeSeries", [])
        if not isinstance(rows, list):
            raise MonitoringUnavailable(_TRANSPORT)
        yield from rows
        token = page.get("nextPageToken", "")
        if token == "":
            return
        if not isinstance(token, str) or len(token) > 2048 or token in seen:
            raise MonitoringUnavailable(_TRANSPORT)
        seen.add(token)
        params["pageToken"] = token
    raise MonitoringUnavailable(_TRANSPORT)


def _utc(text):
    if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?Z", text):
        raise MonitoringUnavailable(_MISSING)
    return datetime.fromisoformat(text[:-1] + "+00:00")


def _read_points(rows, project, model, kind, start, end):
    """Validate the actual returned series, including project inside an expanded metrics scope."""
    usage = kind == "usage"
    for row in rows:
        resource = row["resource"]
        metric = row["metric"]
        labels = metric["labels"]
        method = labels.get("method") if usage else None
        expected = {"model": model, "limit_name": _DAILY}
        if usage:
            if not isinstance(method, str) or not method.strip():
                raise MonitoringUnavailable(_MISSING)
            expected["method"] = method
        container = resource["labels"]["resource_container"]
        if (resource["type"] != _RESOURCE or container not in (project, f"projects/{project}")
                or resource["labels"] != {"resource_container": container, "location": "global"}
                or metric["type"] != _METRIC + kind or labels != expected
                or row["metricKind"] != ("DELTA" if usage else "GAUGE")
                or row["valueType"] != "INT64" or not row["points"]):
            raise MonitoringUnavailable(_MISSING)
        for point in row["points"]:
            interval = point["interval"]
            last = _utc(interval["endTime"])
            first = _utc(interval.get("startTime", interval["endTime"]))
            number = point["value"]["int64Value"]
            if (not start < last <= end or first < start or (first >= last if usage else first != last)
                    or not isinstance(number, str) or not re.fullmatch(r"[0-9]{1,19}", number)
                    or int(number) > 2**63 - 1):
                raise MonitoringUnavailable(_MISSING)
            yield method, first, last, int(number)


def _snapshot(points, start, cutoff):
    # Usage is a DELTA per method. Sum each reported interval exactly once.
    # A missing series is not a zero observation. Never prorate a boundary.
    ends = {}
    total = 0
    for method, first, last, amount in sorted(points("usage")):
        # Accept touching boundaries and Cloud Monitoring's 1 ms separation.
        # Sparse or out-of-sync methods cannot establish a complete daily sum.
        gap = first - ends.get(method, start)
        if gap not in (timedelta(0), timedelta(milliseconds=1)):
            raise MonitoringUnavailable(_MISSING)
        ends[method] = last
        total += amount
    if len(set(ends.values())) != 1 or cutoff - max(ends.values()) > timedelta(minutes=2):
        raise MonitoringUnavailable(_MISSING)
    as_of = max(ends.values())
    gauges = {}
    for _, _, last, amount in points("limit"):
        if last in gauges:
            raise MonitoringUnavailable(_MISSING)
        gauges[last] = amount
    sampled = max((t for t in gauges if t <= as_of), default=None)
    if sampled is None or as_of - sampled > timedelta(minutes=2):
        raise MonitoringUnavailable(_MISSING)
    return total, gauges[sampled], as_of


def read_daily(project: str, model: str, now: datetime) -> tuple[int, int, datetime]:
    """Return reported free-tier requests, daily limit and UTC observation time on explicit refresh."""
    if (not is_valid_project(project) or not isinstance(model, str)
            or not re.fullmatch(r"gemini-[a-z0-9][a-z0-9.-]{0,97}", model)
            or not isinstance(now, datetime) or now.utcoffset() != timedelta(0)):
        raise MonitoringUnavailable("Choose a valid Google Cloud project ID and Gemini model with a UTC clock.")
    error = _AUTH
    try:
        import requests

        pacific = now.astimezone(ZoneInfo("America/Los_Angeles"))
        start = pacific.replace(hour=0, minute=0, second=0, microsecond=0, fold=0).astimezone(timezone.utc)
        # Google documents up to 150 s of ingestion lag. Use a closed minute.
        cutoff = now.astimezone(timezone.utc).replace(second=0, microsecond=0) - timedelta(minutes=3)
        if cutoff <= start:
            raise MonitoringUnavailable(_MISSING)
        endpoint = f"https://monitoring.googleapis.com/v3/projects/{project}/timeSeries"
        deadline = time.monotonic() + 15
        with requests.Session() as session:
            session.trust_env = False
            headers = _authorize(session, endpoint, deadline)
            error = _TRANSPORT

            def points(kind):
                params = {
                    "filter": (f'project = "{project}" AND metric.type = "{_METRIC}{kind}" AND '
                               f'resource.type = "{_RESOURCE}" AND resource.labels.location = "global" AND '
                               f'metric.labels.model = "{model}" AND metric.labels.limit_name = "{_DAILY}"'),
                    "interval.startTime": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "interval.endTime": cutoff.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "view": "FULL", "pageSize": 2048,
                }
                rows = _pages(session, endpoint, headers, params, deadline)
                return _read_points(rows, project, model, kind, start, cutoff)

            return _snapshot(points, start, cutoff)
    except MonitoringUnavailable:
        raise
    except Exception:
        # ADC, network and malformed responses can include paths, tokens or server text.
        pass
    raise MonitoringUnavailable(error)
