"""Provider project observations, separate from the local quota enforcement ledger."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import threading
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, ValidationError

from wta import config
from wta.models import UsageSummary
from wta.protocols import InvalidInput

PACIFIC = ZoneInfo("America/Los_Angeles")
PROJECT_ENV = "WTA_GEMINI_MONITORING_PROJECT"
SESSION_ENV = "WTA_USAGE_SESSION"
_INSTANCE = uuid.uuid4().hex
_LOCK = threading.Lock()
PERIODS = {"rpm": "Requests per minute", "tpm": "Input tokens per minute", "rpd": "Requests per day"}


class Counter(BaseModel):
    used: int = Field(ge=0, le=10**15, strict=True)
    limit: int = Field(ge=0, le=10**15, strict=True)
    rounded: bool = False
    rounded_limit: bool = False


class Observation(BaseModel):
    model: str
    project: str
    source: Literal["AI Studio entry", "Cloud Monitoring"]
    observed: datetime
    period: Literal["today", "peaks"]
    values: dict[Literal["rpm", "tpm", "rpd"], Counter]
    session: str = ""


def _binding() -> str:
    """An opaque local form identifier. Never read, copy or fingerprint the API key."""
    launch = os.environ.get(SESSION_ENV, "")
    return hashlib.sha256(f"{_INSTANCE}\0{launch}\0{config.data_dir()}".encode()).hexdigest()


def _number(raw: str, *, peaks: bool) -> tuple[int, bool]:
    value = raw.strip().upper()
    if not re.fullmatch(r"(?:[0-9]{1,16}|[0-9]{1,3}(?:,[0-9]{3}){1,5})(?:\.[0-9]{1,3})?[KM]?", value):
        raise InvalidInput("Enter a non-negative count. Blank and zero have different meanings.")
    suffix = value[-1] if value[-1] in "KM" else ""
    if not peaks and (suffix or "." in value):
        raise InvalidInput("Use whole numbers for today. A rounded value like 1K cannot give an exact count.")
    number = Decimal(value.removesuffix(suffix).replace(",", "")) * {"": 1, "K": 1000, "M": 1000000}[suffix]
    if number > 10**15 or number != int(number):
        raise InvalidInput("The value must represent a whole count up to 1,000,000,000,000,000.")
    return int(number), bool(suffix)


def _path(model: str, project: str, period: str) -> Path:
    scope = hashlib.sha256(f"gemini\0{model}\0{project}".encode()).hexdigest()
    return config.data_dir() / "project-usage" / f"{scope}-{period}.json"


def _load(model: str, project: str, period: str, now: datetime) -> tuple[dict | None, bool]:
    try:
        record = Observation.model_validate_json(_path(model, project, period).read_bytes())
    except FileNotFoundError:
        return None, False
    except (OSError, ValidationError):
        return None, True
    # Only an explicitly named CLI monitoring project can be carried across
    # launches. Old entries without a project or session cannot be attributed.
    if record.session != ("" if project else _binding()):
        return None, False
    if ((record.model, record.project, record.period) != (model, project, period)
            or not record.observed.tzinfo or record.observed > now or not record.values
            or (record.source == "Cloud Monitoring" and (not project or period != "today"))
            or (period == "today" and (set(record.values) != {"rpd"}
                or record.values["rpd"].rounded or record.values["rpd"].rounded_limit))):
        return None, True
    observed_day = record.observed.astimezone(PACIFIC).date()
    if period == "today" and observed_day != now.astimezone(PACIFIC).date():
        return None, False
    rows = []
    for key, label in PERIODS.items():
        if key in record.values:
            count = record.values[key]
            rows.append(dict(label=label, **count.model_dump(), remaining=max(0, count.limit - count.used)))
    return dict(source=record.source, observed=record.observed.isoformat(), rows=rows), False


def _project() -> str:
    if os.environ.get(SESSION_ENV):
        # The desktop launcher accepts one model credential for this launch.
        # A monitoring project configured for another account is unrelated.
        return ""
    project = os.environ.get(PROJECT_ENV, "").strip()
    if project:
        from wta.gemini_monitoring import is_valid_project
        if not is_valid_project(project):
            raise InvalidInput("Use a Google Cloud project ID in the monitoring setting.")
    return project


def project_usage(usage: UsageSummary, *, now: datetime | None = None, for_form: bool = False) -> dict:
    """Never contact a provider on page load. Expire daily figures at the provider's midnight."""
    now = now or datetime.now(timezone.utc)
    result = dict(provider=usage.provider, model=usage.model, today=None, peaks=None, error=False, invalid_project=False,
                  provider_window=usage.rate_limit_snapshot)
    if usage.provider != "gemini":
        return result
    day = now.astimezone(PACIFIC).date()
    reset = datetime.combine(day + timedelta(days=1), datetime.min.time(), PACIFIC)
    try:
        project = _project()
    except InvalidInput:
        result.update(project="", day=day.isoformat(), reset=reset.astimezone(timezone.utc).isoformat(),
                      invalid_project=True)
        return result
    result.update(project=project, day=day.isoformat(), reset=reset.astimezone(timezone.utc).isoformat())
    if for_form:
        result["binding"] = _binding()
    for period in ("today", "peaks"):
        result[period], damaged = _load(usage.model, project, period, now)
        result["error"] |= damaged
    return result


def _write(path: Path, record: Observation) -> None:
    """An interrupted refresh must leave the previous complete reading available."""
    path.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        temp = Path(out.name)
    try:
        temp.write_text(record.model_dump_json(), encoding="utf8")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _revision(path: Path) -> tuple[int, int, int] | None:
    try:
        state = path.stat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise InvalidInput("The stored reading could not be checked.") from exc
    return state.st_ino, state.st_mtime_ns, state.st_size


def save_project_usage(usage: UsageSummary, form: dict[str, list[str]], *, now: datetime | None = None) -> None:
    """Bind a dashboard observation to the model, project and day actually reviewed."""
    supplied_time = now
    now = now or datetime.now(timezone.utc)
    project = _project()
    binding = _binding()
    day = now.astimezone(PACIFIC).date()
    if ("binding" in form or os.environ.get(SESSION_ENV)) and form.get("binding") != [binding]:
        raise InvalidInput("The app session or workspace changed. Reload Usage and limits first.")
    if (usage.provider != "gemini" or form.get("model") != [usage.model]
            or form.get("project", [""]) != [project] or form.get("day") != [day.isoformat()]):
        raise InvalidInput("The model, project or Pacific day changed. Reload Usage and limits first.")
    if any(len(v) != 1 for v in form.values()):
        raise InvalidInput("Submit each field once.")
    action = form.get("action", [""])[0]
    if action not in ("peaks", "today", "refresh", "clear-peaks", "clear-today"):
        raise InvalidInput("Choose which dashboard reading to update.")
    period = "peaks" if action.endswith("peaks") else "today"
    path = _path(usage.model, project, period)
    revision = _revision(path)
    observed, values = now, {}
    if action == "refresh":
        if not project:
            raise InvalidInput("No Google Cloud monitoring project has been configured.")
        from wta.gemini_monitoring import MonitoringUnavailable, read_daily
        try:
            used, limit, observed = read_daily(project, usage.model, now)
            if not observed.tzinfo or observed > now or observed.astimezone(PACIFIC).date() != day:
                raise InvalidInput("No current-day reading was available.")
            values["rpd"] = Counter(used=used, limit=limit)
        except MonitoringUnavailable as exc:
            raise InvalidInput(str(exc)) from exc
        except ValidationError as exc:
            raise InvalidInput("The project counters could not be verified.") from exc
    elif not action.startswith("clear-"):
        for key in PERIODS if period == "peaks" else ("rpd",):
            raw = [form.get(f"{key}_{part}", [""])[0].strip() for part in ("used", "limit")]
            if not any(raw):
                continue
            if not all(raw):
                raise InvalidInput("Enter both usage and limit for each selected row.")
            used, rounded = _number(raw[0], peaks=period == "peaks")
            limit, rounded_limit = _number(raw[1], peaks=period == "peaks")
            values[key] = Counter(used=used, limit=limit, rounded=rounded, rounded_limit=rounded_limit)
        if not values:
            raise InvalidInput("Enter at least one usage and limit pair from the dashboard.")
    try:
        with _LOCK:
            current = supplied_time or datetime.now(timezone.utc)
            if (day != current.astimezone(PACIFIC).date() or project != _project() or binding != _binding()
                    or revision != _revision(path)):
                raise InvalidInput("The saved reading, project or day changed. Reload the page and try again.")
            if action.startswith("clear-"):
                path.unlink(missing_ok=True)
                return
            if action == "refresh":
                previous, _ = _load(usage.model, project, period, current)
                if previous and (observed <= datetime.fromisoformat(previous["observed"])
                                 or values["rpd"].used < previous["rows"][0]["used"]):
                    raise InvalidInput("The provider returned an older or lower count. The saved reading was kept.")
            _write(path, Observation(model=usage.model, project=project, period=period, session="" if project else binding,
                                     source="Cloud Monitoring" if action == "refresh" else "AI Studio entry",
                                     observed=observed, values=values))
    except OSError as exc:
        raise InvalidInput("The reading could not be saved. Check the local data folder.") from exc
