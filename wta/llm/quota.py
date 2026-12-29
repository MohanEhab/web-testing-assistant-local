"""Local model budgets and timing. Account-wide usage is outside the workstation's history."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from wta.llm.clock import as_utc, parse_iso, to_iso
from wta.llm.settings import ModelClientSettings
from wta.models import ModelCall, SessionUsage, UsageSummary
from wta.protocols import CallHistory

MINUTE = timedelta(seconds=60)

# The refusal when the request's estimate is over max_input_tokens.
CEILING_REASON = "too many elements for one call: tick fewer elements or narrow the scope"

# How wta/services.py begins the error of a call the model layer crashed on instead of returning it.
MODEL_LAYER_FAILED = "the model layer failed"


def quota_day_bounds(now: datetime, settings: ModelClientSettings) -> tuple[datetime, datetime]:
    """The configured reporting day; consecutive Pacific midnights can be 23 or 25 hours apart."""
    now = as_utc(now)
    if settings.daily_reset_policy == "midnight_pacific":
        zone = ZoneInfo("America/Los_Angeles")
        day = now.astimezone(zone).date()
        return (as_utc(datetime.combine(day, time.min, zone)),
                as_utc(datetime.combine(day + timedelta(days=1), time.min, zone)))
    reset_today = now.replace(hour=settings.reset_hour, minute=settings.reset_minute, second=0, microsecond=0)
    start = reset_today if now >= reset_today else reset_today - timedelta(days=1)
    return start, start + timedelta(days=1)


def quota_day_start(now: datetime, settings: ModelClientSettings) -> datetime:
    return quota_day_bounds(now, settings)[0]


def was_sent(call: ModelCall) -> bool:
    """True when the request reached the provider: not reused, not refused, and timed.

    A call stopped before sending (no key, page origin not allowed, replay-only mode) has no latency.
    """
    sent = call.provider_attempts > 0 if call.provider_attempts is not None else call.latency_ms is not None
    if call.provider == "offline":
        sent = call.latency_ms is not None  # The offline meter counts simulated local calls.
    return not call.cached and not call.demo_replay and call.refusal_reason is None and sent


def _attempt_times(call: ModelCall) -> list[datetime]:
    """Use dispatch times when available and the recorded logical call time for older adapters."""
    count = call.provider_attempts
    if count is None or call.provider == "offline":
        count = int(was_sent(call))
    times = [parse_iso(t) for t in call.provider_attempt_times[:count]]
    return [parse_iso(call.created_at)] * (count - len(times)) + times


def stopped_before_sending(call: ModelCall) -> bool:
    """True when the app turned the call back before any request was built or sent.

    That is a refusal over a free allowance or the ceiling, or a check that failed before the prompt was
    built (page origin not allowed, unfinished inspection, nothing selected): an error and no request
    hash. A call the model layer crashed on also has no hash, but nobody knows whether it was sent, so
    it is not counted here. wta/ui/view.py call_status shows the same calls as "Not sent".
    """
    if call.refusal_reason is not None:
        return True
    return (
        not call.cached
        and bool(call.error)
        and not call.request_hash
        and not call.error.startswith(MODEL_LAYER_FAILED)
    )


def tokens_used(call: ModelCall) -> int:
    """All tokens a sent call used: the provider's total, or the sum of the parts it reported."""
    if call.total_tokens is not None:
        return call.total_tokens
    return sum(count or 0 for count in (call.prompt_tokens, call.completion_tokens, call.thinking_tokens))


def calls_for_quota(history: CallHistory, now: datetime, settings: ModelClientSettings) -> list[ModelCall]:
    """Every stored call that can matter for today's and this minute's allowances."""
    since = min(quota_day_start(now, settings), as_utc(now) - MINUTE)
    reader = getattr(history, "calls_active_since", history.calls_since)
    return reader(to_iso(since))


@dataclass
class _Window:
    requests: int = 0
    inferred: int = 0
    input: int = 0
    output: int = 0
    thinking: int = 0
    total: int = 0
    estimated_tokens: int = 0
    estimated_total_calls: int = 0
    unknown_total_calls: int = 0
    estimated_input_calls: int = 0
    unknown_input_calls: int = 0
    missing_output_calls: int = 0
    missing_thinking_calls: int = 0

    def add(self, call: ModelCall, *, last_attempt: bool) -> None:
        self.requests += 1
        self.inferred += int(call.provider_attempts is None and call.provider != "offline")
        # Only the final response has token metadata. A fallback row carries the
        # cached answer's token counts; these never describe the failed attempt.
        if not last_attempt or call.cached or call.demo_replay:
            self.unknown_total_calls += 1
            self.unknown_input_calls += 1
            self.missing_output_calls += 1
            self.missing_thinking_calls += 1
            return
        self.input += call.prompt_tokens or 0
        self.output += call.completion_tokens or 0
        self.thinking += call.thinking_tokens or 0
        self.total += tokens_used(call)
        self.unknown_input_calls += int(call.prompt_tokens is None)
        self.missing_output_calls += int(call.completion_tokens is None)
        self.missing_thinking_calls += int(call.thinking_tokens is None)
        incomplete = call.total_tokens is None and None in (
            call.prompt_tokens, call.completion_tokens, call.thinking_tokens)
        self.unknown_total_calls += int(incomplete)
        if call.token_source == "estimate" or call.provider == "offline":
            self.estimated_tokens += tokens_used(call)
            self.estimated_total_calls += int(any(x is not None for x in (
                call.prompt_tokens, call.completion_tokens, call.thinking_tokens, call.total_tokens)))
            self.estimated_input_calls += int(call.prompt_tokens is not None)


def _windows(calls: list[ModelCall], now: datetime, day_start: datetime) -> tuple[_Window, _Window, list[datetime]]:
    day, minute = _Window(), _Window()
    minute_dispatches = []
    for call in calls:
        times = _attempt_times(call)
        for index, dispatch in enumerate(times):
            if dispatch > now:
                continue
            last_attempt = index == len(times) - 1
            if dispatch >= day_start:
                day.add(call, last_attempt=last_attempt)
            if dispatch > now - MINUTE:
                minute.add(call, last_attempt=last_attempt)
                minute_dispatches.append(dispatch)
    return day, minute, minute_dispatches


def refusal_reason(
    *,
    estimate: int,
    settings: ModelClientSettings,
    recent_calls: list[ModelCall],
    now: datetime,
    provider: Optional[str] = None,
) -> Optional[str]:
    """Why this request must not be sent, naming the allowance, or None when it may be sent.

    `estimate` is the request's input-token estimate (characters / 4); its output is not known yet,
    so the token allowances are checked with the input estimate only.
    """
    if estimate > settings.max_input_tokens:
        # The wording for a goal-only call (every in-scope element) and
        # for a ticked selection alike; the estimate itself is kept in ModelCall.input_tokens_counted.
        return CEILING_REASON

    now = as_utc(now)
    day_start, next_reset = quota_day_bounds(now, settings)
    identity = provider or settings.provider_identity
    scoped = [c for c in recent_calls if c.provider == identity and c.model == settings.model]
    day, minute, dispatches = _windows(scoped, now, day_start)
    resets = f"resets at {next_reset:%H:%M} UTC"
    limits = settings.limits
    reached = "free allowance reached" if settings.provider == "gemini" else "local budget reached"

    if limits.requests_per_day is not None and day.requests + 1 > limits.requests_per_day:
        return f"{reached}: {day.requests} of {limits.requests_per_day} requests today; {resets}"

    tokens_today = day.total
    if limits.tokens_per_day is not None and tokens_today + estimate > limits.tokens_per_day:
        return (
            f"{reached}: {tokens_today} of {limits.tokens_per_day} tokens today, and this "
            f"request needs about {estimate} more; {resets}"
        )

    wait = max(1, math.ceil((min(dispatches) + MINUTE - now).total_seconds())) if dispatches else 0
    if limits.requests_per_minute is not None and minute.requests + 1 > limits.requests_per_minute:
        return (
            f"{reached}: {minute.requests} of {limits.requests_per_minute} requests in "
            f"the last 60 seconds; try again in {wait} seconds"
        )

    tokens_last_minute = minute.input
    if limits.tokens_per_minute is not None and tokens_last_minute + estimate > limits.tokens_per_minute:
        return (
            f"{reached}: {tokens_last_minute} of {limits.tokens_per_minute} input tokens in the "
            f"last 60 seconds, and this request needs about {estimate} more; try again in {wait} seconds"
        )
    return None


def _average(values: list[float]) -> Optional[float]:
    return sum(values) / len(values) if values else None


def _session_activity(calls, day_start, now) -> tuple[SessionUsage | None, datetime | None]:
    """The launcher's clock narrows the displayed activity and last provider report only."""
    if not os.environ.get("WTA_USAGE_SESSION"):
        return None, day_start
    try:
        started = datetime.fromisoformat(os.environ.get("WTA_USAGE_STARTED_AT", ""))
        if not started.tzinfo or started > now:
            return None, None
        since = max(day_start, as_utc(started))
    except (ValueError, OverflowError):
        return None, None
    current, _, _ = _windows(calls, now, since)
    return SessionUsage(
        since=to_iso(since), requests=current.requests, tokens_counted=current.total,
        inferred_requests=current.inferred, estimated_totals=current.estimated_total_calls,
        missing_totals=current.unknown_total_calls,
    ), since


def usage_summary(
    history: CallHistory,
    *,
    settings: ModelClientSettings,
    browser_ms_values: list[float],
    now: datetime,
    provider: Optional[str] = None,
) -> UsageSummary:
    """Calls and tokens since the last reset, the time to the next one, and model time beside browser time.

    `browser_ms_values` are the browser times of recent inspections, oldest first (BACKEND passes them).
    Model time counts fresh calls only; a reused answer took no model time.
    """
    now = as_utc(now)
    day_start, next_reset = quota_day_bounds(now, settings)
    identity = provider or settings.provider_identity
    scoped = [c for c in calls_for_quota(history, now, settings) if c.provider == identity and c.model == settings.model]
    day, minute, _ = _windows(scoped, now, day_start)
    session, report_start = _session_activity(scoped, day_start, now) if identity != "offline" else (None, None)
    today = [call for call in scoped if day_start <= parse_iso(call.created_at) <= now]
    today.sort(key=lambda call: parse_iso(call.created_at))

    fresh = [call for call in today if was_sent(call)]
    model_ms = [call.latency_ms for call in fresh if call.latency_ms is not None]
    browser_ms = [value for value in browser_ms_values if value is not None]
    # Use the same provider, cutoff and fresh/replay rules as the main allowance.
    phase2 = {}
    for purpose in ("case_plan", "case_plan_revision", "codegen"):
        calls = [call for call in today if call.purpose == purpose]
        phase2[purpose] = {"fresh": sum(was_sent(call) for call in calls),
                           "reused": sum(call.cached or call.demo_replay for call in calls)}

    return UsageSummary(
        provider=identity,
        as_of=to_iso(now),
        session=session,
        model=settings.model,
        quota_day_start=to_iso(day_start),
        next_reset_at=to_iso(next_reset),
        seconds_to_reset=int((next_reset - now).total_seconds()),
        fresh_calls_today=len(fresh),
        reused_calls_today=sum(1 for call in today if call.cached or call.demo_replay),
        phase2_calls_today=phase2,
        refused_calls_today=sum(1 for call in today if stopped_before_sending(call)),
        requests_today=day.requests, requests_last_minute=minute.requests,
        inferred_request_counts_today=day.inferred, inferred_request_counts_last_minute=minute.inferred,
        input_tokens_today=day.input, input_tokens_last_minute=minute.input,
        output_tokens_today=day.output, thinking_tokens_today=day.thinking, total_tokens_today=day.total,
        estimated_tokens_today=day.estimated_tokens, estimated_total_calls_today=day.estimated_total_calls,
        unknown_total_calls_today=day.unknown_total_calls, unknown_input_calls_today=day.unknown_input_calls,
        missing_output_calls_today=day.missing_output_calls, missing_thinking_calls_today=day.missing_thinking_calls,
        estimated_input_calls_today=day.estimated_input_calls,
        unknown_input_calls_last_minute=minute.unknown_input_calls, estimated_input_calls_last_minute=minute.estimated_input_calls,
        rate_limit_snapshot=max((c.rate_limit_snapshot for c in scoped if c.rate_limit_snapshot and report_start
                                 and report_start <= parse_iso(c.rate_limit_snapshot.observed_at) <= now),
                                key=lambda s: parse_iso(s.observed_at), default=None),
        limits=settings.limits,
        model_ms_avg=_average(model_ms),
        model_ms_last=model_ms[-1] if model_ms else None,
        browser_ms_avg=_average(browser_ms),
        browser_ms_last=browser_ms[-1] if browser_ms else None,
    )
