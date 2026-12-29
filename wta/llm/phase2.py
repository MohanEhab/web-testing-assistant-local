"""The shared path of the Phase 2 model calls: a test plan, a plan revision and generated test code.

`structured_call()` sends one built request (`StructuredRequest`) along exactly the path a suggest call
takes in `ModelService._decide` (wta/llm/service.py), and reuses that module's helpers:
1. check the request can be sent at all (a finished inspection, selected elements, allowed origins);
2. in replay-only mode, return a stored answer or an error, never calling the provider;
3. unless `fresh`, return a stored answer for the same request hash as a reused call (rule 5.7);
4. refuse without sending when the ceiling or a known free allowance would be passed (rule 5.5);
5. call the provider; on a failure that may be replayed, show a stored answer instead (6.9);
6. read the answer with the caller's `parse` function and keep it as the call's `payload` (JSON);
7. save the call and append its evidence line (rule 5.10).

What a suggest call does after the answer (the grounding check) is the caller's job here: the plan
services ground a plan (wta/plan_grounding.py) and the run services check generated code (wta/checks/).
A reused or replayed call copies the stored call's payload as it is. Like suggest(), this never raises for a provider problem or a broken answer: every
outcome is a saved ModelCall.

Every Phase 2 prompt starts with the line `WTA task: <purpose>` (`task_line`). The offline test model
reads it (`task_of`) to choose which offline answer to build. Both live in wta/llm/task_line.py, which
does not import the model service, and stay importable from here.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ValidationError

from wta.llm import quota
from wta.llm import service as service_module
from wta.llm.answer import describe
from wta.llm.clock import as_utc, to_iso, utc_now
from wta.llm.evidence import append_evidence
from wta.llm.prompt import request_hash
from wta.llm.provider import REPLAYABLE_KINDS, ProviderError, ProviderRequest, ProviderResult
from wta.llm.recipient import check_recipient
from wta.llm.service import ModelService, failure_reason, finish_note, new_call_id, reused_token_source, token_fields, transport_fields
from wta.llm.settings import ModelClientSettings, StructuredCallSettings
from wta.llm.task_line import PHASE2_PURPOSES, TASK_PREFIX, check_purpose, task_line, task_of
from wta.models import CallPurpose, CodegenFramingReceipt, Inspection, ModelCall
from wta.protocols import CallHistory

# The task line helpers live in wta/llm/task_line.py; these names stay importable from here.
__all__ = [
    "PHASE2_PURPOSES",
    "TASK_PREFIX",
    "StructuredRequest",
    "call_settings",
    "structured_call",
    "task_line",
    "task_of",
]


@dataclass(frozen=True)
class StructuredRequest:
    """One Phase 2 request, built by wta/llm/case_plan.py or wta/llm/codegen.py and ready to send.

    `request_hash` is `prompt.request_hash(provider name, request)` and `input_tokens_estimate` the
    app's estimate of the request's input tokens; `withheld_quarantine_ids` lists the page texts the
    injection guard kept out of the prompt. `subject_id` is the plan_id or code_id the call works on
    (None before a plan exists) and `attempt` counts the tries of a call that may be repeated.
    """

    purpose: CallPurpose
    inspection: Inspection
    element_ids: list[str]
    goal: str
    subject_id: Optional[str]
    attempt: int
    request: ProviderRequest
    input_tokens_estimate: int
    request_hash: str
    withheld_quarantine_ids: list[str]
    build_error: Optional[str] = None
    framing_receipt: Optional[CodegenFramingReceipt] = None
    original_goal: Optional[str] = None
    cache_only: bool = False
    replay_error: Optional[str] = None  # Local receipt only. Never part of a model request.


def call_settings(settings: ModelClientSettings, purpose: CallPurpose) -> StructuredCallSettings:
    """The thinking level and output ceiling for one kind of Phase 2 call. A plan revision is a plan call."""
    check_purpose(purpose)
    return settings.codegen if purpose == "codegen" else settings.case_plan


def structured_call(
    built: StructuredRequest,
    parse: Callable[[str], BaseModel],
    *,
    history: CallHistory,
    fresh: bool = False,
    service: Optional[ModelService] = None,
    now: Optional[datetime] = None,
) -> ModelCall:
    """Send one Phase 2 request (or reuse, refuse or replay it) and save the outcome, whatever it is.

    `parse` turns the model's text into the answer model (for example CasePlanAnswer); any exception from
    it, or a result that is not a Pydantic model, becomes the call's `error`, with the raw text kept.
    `service` and `now` are for tests: by default the configured model service answers (as for suggest()).
    """
    check_purpose(built.purpose)
    model_service = service if service is not None else service_module._default_service()
    check_recipient(model_service.provider.name, built.request.model)
    with service_module._call_lock:
        moment = as_utc(now) if now is not None else utc_now()
        call = _decide(model_service, built, parse, history=history, fresh=fresh, now=moment)
        if built.purpose == "case_plan" and call.payload is not None:
            call.original_goal = built.original_goal
        history.save_call(call)
        if model_service.evidence_log is not None:
            append_evidence(call, model_service.evidence_log, model_service.settings)
        return call


def _decide(
    service: ModelService,
    built: StructuredRequest,
    parse: Callable[[str], BaseModel],
    *,
    history: CallHistory,
    fresh: bool,
    now: datetime,
) -> ModelCall:
    """The outcome of one request, in the order of ModelService._decide."""
    base = {
        "call_id": new_call_id(now),
        "inspection_id": built.inspection.inspection_id,
        "element_ids": list(built.element_ids),
        "goal": built.goal,
        "provider": service.provider.name,
        "model": built.request.model,
        "provider_attempts": 0,
        "created_at": to_iso(now),
        "request_hash": "",
        "purpose": built.purpose,
        "subject_id": built.subject_id,
        "attempt": built.attempt,
        "framing_receipt": built.framing_receipt,
    }

    if built.build_error:
        return ModelCall(**base, error=built.build_error, withheld_quarantine_ids=built.withheld_quarantine_ids)
    problem = service._cannot_send(built.inspection, list(built.element_ids),
                                   allow_empty=built.purpose == "codegen")
    if problem is not None:
        return ModelCall(**base, error=problem)
    base.update(
        request_hash=request_hash(service.provider.name, built.request),
        input_tokens_counted=built.input_tokens_estimate,
        withheld_quarantine_ids=list(built.withheld_quarantine_ids),
    )

    if service.settings.demo_mode == "replay_only":
        reason = "demo mode is replay_only"
        stored = _stored_answer(history, base)
        if stored is not None:
            return _from_stored(base, stored, demo_replay=True, reason=reason)
        return ModelCall(**base, error=f"model not available: {reason}, and no stored answer matches this request")

    if not fresh or built.cache_only:
        stored = _stored_answer(history, base)
        if stored is not None:
            reused = _from_stored(base, stored, demo_replay=False)
            if built.cache_only and built.replay_error:
                reused.demo_replay, reused.error = True, built.replay_error
            return reused
        if built.cache_only:
            return ModelCall(**base, error="No matching saved review. No model request was sent.")

    refusal = quota.refusal_reason(
        estimate=built.input_tokens_estimate,
        settings=service.settings,
        provider=service.provider.name,
        recent_calls=quota.calls_for_quota(history, now, service.settings),
        now=now,
    )
    if refusal is not None:
        return ModelCall(**base, refusal_reason=refusal)

    planning = built.purpose in ("case_plan", "case_plan_revision")
    try:
        request = service.planning_request(built.request) if planning else built.request
        result = service.provider.generate(request)
    except ProviderError as error:
        base.update(transport_fields(error))
        if error.kind == "permission":
            # Keep the retry denial as metadata. A denied request cannot emit an earlier answer.
            return ModelCall(**{**base, "goal": ""}, latency_ms=error.latency_ms, error=failure_reason(error))
        stored = _stored_answer(history, base) if error.kind in REPLAYABLE_KINDS else None
        reason = failure_reason(error, manual_retry=planning and stored is None)
        if stored is not None:
            return _from_stored(base, stored, demo_replay=True, reason=reason)
        return ModelCall(**base, latency_ms=error.latency_ms, error=f"model not available: {reason}")

    base.update(transport_fields(result))
    return _from_result(base, result, built, parse)


def _stored_answer(history: CallHistory, base: dict) -> Optional[ModelCall]:
    """The newest stored call for this request that has a usable Phase 2 answer, or None."""
    stored = history.find_call_by_hash(base["request_hash"])
    if (stored is None or stored.provider != base["provider"] or stored.model != base["model"]
            or stored.purpose != base["purpose"] or stored.payload is None):
        return None
    return stored


def _from_result(
    base: dict,
    result: ProviderResult,
    built: StructuredRequest,
    parse: Callable[[str], BaseModel],
) -> ModelCall:
    """A fresh call: counts exactly as returned, then the answer read into the payload.

    The tokens are spent once the provider has answered, so whatever goes wrong while reading the answer
    becomes the call's `error` and the call is still saved, counted and logged: a ValidationError is
    described field by field and a ValueError with a message keeps its own words. The saved payload
    must be a JSON object, including when the parser returns a model with a custom serializer.
    """
    tokens = token_fields(result, built.input_tokens_estimate, base["provider"])
    payload = None
    error = None
    try:
        answer = parse(result.text)
        if not isinstance(answer, BaseModel):
            raise ValueError(
                f"the answer could not be read (the parse function returned {type(answer).__name__}, not an answer model)"
            )
        data = answer.model_dump(mode="json")
        if not isinstance(data, dict):
            raise ValueError(
                f"the answer could not be read (the answer model produced {type(data).__name__}, expected a JSON object)"
            )
        payload = data
    except ValidationError as problem:
        error = describe(problem)
    except ValueError as problem:
        error = str(problem) if str(problem).strip() else f"the answer could not be read ({type(problem).__name__})"
    except Exception as problem:
        detail = f"{type(problem).__name__}: {problem}" if str(problem) else type(problem).__name__
        error = f"the answer could not be read ({detail})"
    if error is not None:
        error += finish_note(result, built.request.max_output_tokens)
    return ModelCall(
        **base,
        **tokens,
        model_version=result.model_version,
        latency_ms=result.latency_ms,
        payload=payload,
        raw_text=result.text,
        error=error,
    )


def _from_stored(base: dict, stored: ModelCall, *, demo_replay: bool, reason: Optional[str] = None) -> ModelCall:
    """Reuse the original answer and its receipt, including a missing historical receipt."""
    return ModelCall(
        **{**base, "framing_receipt": stored.framing_receipt},
        model_version=stored.model_version,
        prompt_tokens=stored.prompt_tokens,
        completion_tokens=stored.completion_tokens,
        thinking_tokens=stored.thinking_tokens,
        total_tokens=stored.total_tokens,
        token_source=reused_token_source(stored),
        latency_ms=stored.latency_ms,
        cached=True,
        demo_replay=demo_replay,
        payload=stored.payload,
        raw_text=stored.raw_text,
        error=f"model not available ({reason}); showing a reused result" if demo_replay else None,
    )
