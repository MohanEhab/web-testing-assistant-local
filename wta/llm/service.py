"""The model layer's front door: suggest(), usage_summary() and model_settings().

`ModelService` does the work with a provider and an evidence path handed to it, so the tests can use
a fake provider and a temporary log. The package functions build one from config/model-client.json,
the real Gemini provider and the real evidence path on every call, so a changed setting applies at once.

With WTA_OFFLINE_MODEL=1 the package functions use the offline test model instead
(wta/llm/offline.py): provider "offline", model "offline test model". It never writes the real
evidence file; it logs only to WTA_MODEL_LOG when that names another file, and otherwise not at all.

The order of one suggest() call:
1. check the request can be sent at all (a finished inspection, known and selected elements);
2. check every page origin it would send is allowed (rule 5.2);
3. build the prompt, its token estimate and its request hash (rules 5.3 to 5.5, 5.7);
4. in replay-only mode, return a stored answer or an error, never calling the provider (6.9);
5. unless `fresh`, return a stored answer for the same request hash as a reused call (5.7);
6. refuse without sending when the ceiling or a known free allowance would be passed (5.5);
7. call the provider; on a failure, replay a stored answer if one exists (6.9);
8. read the JSON answer and run the grounding check (5.4, 5.8);
9. save the call and append its evidence line (5.10).

suggest() never raises for a provider problem: every outcome is a saved ModelCall.
"""

from __future__ import annotations

import math
import random
import re
import secrets
import threading
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Optional

from wta.llm import quota
from wta.llm import screening
from wta.llm.answer import AnswerError, omitted_page_check, parse_answer, stated_message
from wta.llm.clock import as_utc, to_iso, utc_now
from wta.llm.evidence import append_evidence, evidence_path, is_real_log
from wta.llm.grounding import check_grounding
from wta.llm.privacy import blocked_origin_message, display_origins, origin_allowed
from wta.llm.prompt import BuiltPrompt, answered_clarifications, build_prompt
from wta.llm.provider import REPLAYABLE_KINDS, Provider, ProviderError, ProviderRequest, ProviderResult
from wta.llm.recipient import check_recipient
from wta.llm.settings import APP_DIR, COMPATIBLE_PROVIDER, OFFLINE_PROVIDER, ModelClientSettings, compatible_key, effective_settings, key_configured
from wta.models import Clarification, InjectionGuardReport, Inspection, ModelCall, QuarantinedText, UsageSummary
from wta.protocols import CallHistory

# Plain words for each kind of provider failure, used in "model not available (...)".
FAILURE_LABELS = {
    "network": "network error",
    "timeout": "no answer in time",
    "rate_limit": "rate limit reached",
    "server": "server error",
    "auth": "API key problem",
    "permission": "retry withheld",
    "bad_request": "request rejected",
}

# One model call at a time in this process, so two clicks cannot both pass the allowance check.
_call_lock = threading.Lock()


def new_call_id(now: datetime) -> str:
    """"call_" + UTC timestamp + "_" + 8 random hex characters, like the inspection ids."""
    return f"call_{as_utc(now).strftime('%Y%m%dT%H%M%S')}Z_{secrets.token_hex(4)}"


def failure_reason(error: ProviderError, *, manual_retry: bool = False) -> str:
    reason = f"{FAILURE_LABELS.get(error.kind, error.kind)}: {error.message}"
    if manual_retry and error.kind == "timeout":
        return (reason.rstrip(".") + ". This timeout was not retried automatically. Check usage before "
                "trying again manually. Both requests may count toward your quota.")
    return reason


def token_fields(result: ProviderResult, input_estimate: int, provider_name: str) -> dict:
    """A fresh call's token counts exactly as the provider returned them, or the app's estimate (and
    token_source "estimate") when it returned none at all. Offline counts are also estimates."""
    counts = (result.prompt_tokens, result.completion_tokens, result.thinking_tokens, result.total_tokens)
    if all(count is None for count in counts):
        estimated_output = math.ceil(len(result.text) / 4)
        return {
            "prompt_tokens": input_estimate,
            "completion_tokens": estimated_output,
            "thinking_tokens": None,
            "total_tokens": input_estimate + estimated_output,
            "token_source": "estimate",
        }
    return {
        "prompt_tokens": result.prompt_tokens,
        "completion_tokens": result.completion_tokens,
        "thinking_tokens": result.thinking_tokens,
        "total_tokens": result.total_tokens,
        "token_source": "estimate" if provider_name == OFFLINE_PROVIDER else "provider",
    }


def reused_token_source(stored: ModelCall) -> str:
    """Correct the label on a new reuse of a legacy offline result, without rewriting its history."""
    return "estimate" if stored.provider == OFFLINE_PROVIDER else stored.token_source


def transport_fields(outcome: ProviderResult | ProviderError) -> dict:
    """Metadata for this operation, including a failed send that falls back to a stored answer."""
    return {
        "provider_attempts": outcome.provider_attempts,
        "provider_attempt_times": list(outcome.provider_attempt_times),
        "rate_limit_snapshot": outcome.rate_limit_snapshot,
    }


def finish_note(result: ProviderResult, max_output_tokens: int) -> str:
    """Why an unreadable answer may have ended early, or ""."""
    if result.finish_reason == "MAX_TOKENS":
        return f"; the answer was cut off at max_output_tokens ({max_output_tokens})"
    if result.finish_reason and result.finish_reason != "STOP":
        return f"; the model stopped with finish reason {result.finish_reason}"
    return ""


_NO_SCREEN_PERMISSION = "permission for this inspection, destination and capture scope could not be verified"


def _screen_permitted(history: CallHistory, inspection: Inspection, provider: str) -> bool:
    # Historical call-history adapters have no local permission record. Do not trust a capture's self-report.
    reader = getattr(history, "get_remote_screen_grant", None)
    try:
        grant = reader(inspection.inspection_id) if reader else None
        return screening.grant_matches(grant, inspection, provider)
    except Exception:
        # A malformed or unavailable receipt cannot authorize a send, including after earlier successful batches.
        return False


def _not_run_note(reason: str) -> str:
    """The guard note when the screen sent nothing; a reason written as whole sentences follows a full stop."""
    if reason.endswith("."):
        return f"The model screen did not run. {reason}"
    return f"The model screen did not run: {reason}."


def _stored_suggestion(history: CallHistory, base: dict) -> Optional[ModelCall]:
    """The stored suggestion this request may reuse or replay, or None.

    The store's find_call_by_hash also returns Phase 2 calls, which keep their answer as a payload and
    have no suggestion. Their prompts start with a `WTA task:` line, so their hashes do not meet a
    suggestion's; if one ever did, the request is treated as new instead of reusing it."""
    stored = history.find_call_by_hash(base["request_hash"])
    if (stored is None or stored.provider != base["provider"] or stored.model != base["model"]
            or stored.purpose != "suggest" or stored.response is None):
        return None
    return stored


class ModelService:
    """suggest(), screen() and usage_summary() with a given provider and evidence file."""

    def __init__(
        self,
        settings: ModelClientSettings,
        provider: Provider,
        *,
        evidence_log: Optional[Path],
        rng: Optional[random.Random] = None,
    ) -> None:
        """`evidence_log` None means no evidence line is written (the offline model without a test log).

        `rng` draws the model screen's check codes and canaries; tests pass a seeded one.
        """
        not_gemini = provider.name != "gemini" or provider.name != settings.provider
        compatible = settings.provider == COMPATIBLE_PROVIDER and provider.name == settings.provider_identity
        official = (APP_DIR / "evidence/model-calls.jsonl").resolve()
        if evidence_log is not None and not_gemini and (
            evidence_log.resolve() == official or (not compatible and is_real_log(evidence_log, settings))
        ):
            raise ValueError(
                f"provider {provider.name!r} may not write the real evidence file; give it a temporary log path"
            )
        self.settings = settings
        self.provider = provider
        self.evidence_log = Path(evidence_log) if evidence_log is not None else None
        self.rng = rng if rng is not None else secrets.SystemRandom()

    # ------------------------------------------------------------------------------------ suggest

    def planning_request(self, request: ProviderRequest) -> ProviderRequest:
        """Apply the optional Gemini planning deadline without changing the body or retry authority."""
        deadline = self.settings.gemini_planning_timeout_s
        if deadline is not None and self.provider.name == self.settings.provider == "gemini":
            return replace(request, timeout_s=deadline)
        return request

    def suggest(
        self,
        inspection: Inspection,
        element_ids: list[str],
        goal: str,
        *,
        history: CallHistory,
        fresh: bool = False,
        now: Optional[datetime] = None,
        goal_unclear: bool = False,
        clarifications: Optional[list[Clarification]] = None,
    ) -> ModelCall:
        """Ask the model about the selected elements and save the outcome, whatever it is.

        `goal_unclear` and `clarifications` come from the TesterSession.
        """
        with _call_lock:
            moment = as_utc(now) if now is not None else utc_now()
            call = self._decide(
                inspection,
                list(element_ids),
                goal,
                history=history,
                fresh=fresh,
                now=moment,
                goal_unclear=goal_unclear,
                clarifications=list(clarifications or []),
            )
            if (call.response and call.grounding and call.grounding.valid
                    and len(call.response.clarifying_questions) == 1 and not clarifications
                    and (message := stated_message(goal, call.response.clarifying_questions[0], inspection, element_ids))):
                call.response = call.response.model_copy(update={
                    "clarifying_questions": [],
                    "summary": f'Your goal already gives the expected message: "{message}". Review it in the test plan.',
                })
                call.grounding = check_grounding(call.response, inspection, element_ids, goal=goal)
                call.grounding.notes.append("The tester already supplied the requested message.")
            if (call.response and call.grounding and call.grounding.valid and not goal_unclear
                    and not answered_clarifications(clarifications, goal)):
                check = omitted_page_check(call.response, goal, inspection, element_ids)
                if check:
                    call.response = call.response.model_copy(update={"next_actions": [*call.response.next_actions, check]})
                    call.grounding = check_grounding(call.response, inspection, element_ids, goal=goal)
                    call.grounding.notes.append("The final page check quotes the tester's explicit requirement.")
            history.save_call(call)
            if self.evidence_log is not None:
                append_evidence(call, self.evidence_log, self.settings)
            return call

    def _decide(
        self,
        inspection: Inspection,
        element_ids: list[str],
        goal: str,
        *,
        history: CallHistory,
        fresh: bool,
        now: datetime,
        goal_unclear: bool,
        clarifications: list[Clarification],
    ) -> ModelCall:
        base = {
            "call_id": new_call_id(now),
            "inspection_id": inspection.inspection_id,
            "element_ids": element_ids,
            "goal": goal,
            "provider": self.provider.name,
            "provider_attempts": 0,
            "model": self.settings.model,
            "created_at": to_iso(now),
            "request_hash": "",
        }

        problem = self._cannot_send(inspection, element_ids)
        if problem is not None:
            return ModelCall(**base, error=problem)

        try:
            prompt = build_prompt(
                inspection,
                element_ids,
                goal,
                self.settings,
                provider_name=self.provider.name,
                goal_unclear=goal_unclear,
                clarifications=clarifications,
            )
        except ValueError as error:
            return ModelCall(**base, error=str(error))
        base.update(
            request_hash=prompt.request_hash,
            input_tokens_counted=prompt.input_tokens_estimate,
            withheld_quarantine_ids=prompt.withheld_quarantine_ids,
        )

        if self.settings.demo_mode == "replay_only":
            reason = "demo mode is replay_only"
            stored = _stored_suggestion(history, base)
            if stored is not None:
                return self._from_stored(base, stored, inspection, element_ids, demo_replay=True, reason=reason)
            return ModelCall(**base, error=f"model not available: {reason}, and no stored answer matches this request")

        if not fresh:
            stored = _stored_suggestion(history, base)
            if stored is not None:
                return self._from_stored(base, stored, inspection, element_ids, demo_replay=False)

        refusal = quota.refusal_reason(
            estimate=prompt.input_tokens_estimate,
            settings=self.settings,
            provider=self.provider.name,
            recent_calls=quota.calls_for_quota(history, now, self.settings),
            now=now,
        )
        if refusal is not None:
            return ModelCall(**base, refusal_reason=refusal)

        try:
            result = self.provider.generate(self.planning_request(prompt.request))
        except ProviderError as error:
            base.update(transport_fields(error))
            stored = _stored_suggestion(history, base) if error.kind in REPLAYABLE_KINDS else None
            reason = failure_reason(error, manual_retry=stored is None)
            if stored is not None:
                return self._from_stored(base, stored, inspection, element_ids, demo_replay=True, reason=reason)
            return ModelCall(**base, latency_ms=error.latency_ms, error=f"model not available: {reason}")

        base.update(transport_fields(result))
        return self._from_result(base, result, prompt, inspection, element_ids)

    def _cannot_send(self, inspection: Inspection, element_ids: list[str], *,
                     allow_empty: bool = False) -> Optional[str]:
        """Why nothing may be sent for this request, or None."""
        if inspection.status != "done":
            return f"the inspection is not finished (status: {inspection.status}); wait until it is done"
        if not element_ids and not allow_empty:
            return "select at least one element before asking the model"
        wanted = set(element_ids)
        urls = [inspection.final_url or inspection.url]
        urls += [e.frame_url for e in inspection.elements if e.element_id in wanted and e.frame_url]
        for url in urls:
            if not origin_allowed(url, self.settings.send_pages_from):
                return blocked_origin_message(url)
        return None

    def _from_result(
        self,
        base: dict,
        result: ProviderResult,
        prompt: BuiltPrompt,
        inspection: Inspection,
        element_ids: list[str],
    ) -> ModelCall:
        """A fresh call: counts exactly as returned, then the answer read and checked."""
        tokens = token_fields(result, prompt.input_tokens_estimate, self.provider.name)

        response = None
        grounding = None
        error = None
        try:
            response = parse_answer(result.text)
            dropped = 0
            if prompt.asks_for_clarification and response.next_actions:
                # The goal is not clear yet: questions only, even if the model planned steps anyway.
                dropped = len(response.next_actions)
                response = response.model_copy(update={"next_actions": []})
            for action in response.next_actions:
                if action.locator == "observed" and len(action.element_ids) == 1:
                    # Resolve only references the current prompt actually offered. Leave an
                    # unresolved reference in place so the grounding check blocks the action.
                    action.locator = prompt.unique_locators.get(action.element_ids[0], action.locator)
            grounding = check_grounding(response, inspection, element_ids, goal=base["goal"])
            if dropped:
                grounding.notes.append(
                    f"next actions were dropped ({dropped}): the goal is not clear yet, so only questions are given"
                )
        except AnswerError as problem:
            error = str(problem) + finish_note(result, self.settings.max_output_tokens)

        return ModelCall(
            **base,
            **tokens,
            model_version=result.model_version,
            latency_ms=result.latency_ms,
            response=response,
            raw_text=result.text,
            grounding=grounding,
            error=error,
        )

    def _from_stored(
        self,
        base: dict,
        stored: ModelCall,
        inspection: Inspection,
        element_ids: list[str],
        *,
        demo_replay: bool,
        reason: Optional[str] = None,
    ) -> ModelCall:
        """A new call that reuses a stored answer: its tokens and latency, checked again on this page.

        Suggestions only: `stored` comes from `_stored_suggestion`. A Phase 2 call (a test plan, its
        revision or generated code) reuses its stored payload through wta/llm/phase2.py
        `structured_call()`, never through here."""
        assert stored.response is not None  # _stored_suggestion returns only suggestions with a response
        return ModelCall(
            **base,
            model_version=stored.model_version,
            prompt_tokens=stored.prompt_tokens,
            completion_tokens=stored.completion_tokens,
            thinking_tokens=stored.thinking_tokens,
            total_tokens=stored.total_tokens,
            token_source=reused_token_source(stored),
            latency_ms=stored.latency_ms,
            cached=True,
            demo_replay=demo_replay,
            response=stored.response,
            raw_text=stored.raw_text,
            grounding=check_grounding(stored.response, inspection, element_ids, goal=base["goal"]),
            error=f"model not available ({reason}); showing a reused result" if demo_replay else None,
        )

    # ------------------------------------------------------------------------------------- screen

    def screen(self, inspection: Inspection, *, history: CallHistory, now: Optional[datetime] = None) -> Inspection:
        """Run the model screen over a finished inspection and return it with what the screen withheld.

        Each request is saved as a ModelCall with purpose "screen" and counts against the same free
        allowances as a suggestion. This never raises for a provider problem: the returned inspection's
        `injection_guard.screen_status` and `screen_note` say what happened.
        """
        with _call_lock:
            report = (
                inspection.injection_guard.model_copy(deep=True)
                if inspection.injection_guard is not None
                else InjectionGuardReport()
            )
            report.screen_texts = report.flagged_by_screen = 0
            report.screen_ms = None
            report.screen_call_ids = []
            report.layers = [layer for layer in report.layers if layer != "model screen"]
            report.screen_mode = self.settings.screen.mode
            report.screen_model = self.settings.model

            reason = self._screen_cannot_run(inspection)
            if reason is None and not _screen_permitted(history, inspection, self.provider.name):
                reason = _NO_SCREEN_PERMISSION
            texts: list[screening.ScreenText] = []
            if reason is None:
                texts = screening.candidates(inspection, self.settings)
                report.screen_texts = len(texts)
                if not texts:
                    reason = f"no page text of {self.settings.screen.min_words} words or more was left to check"
            if reason is not None:
                report.screen_status = "not_run"
                report.screen_note = _not_run_note(reason)
                return inspection.model_copy(update={"injection_guard": report})

            added = self._run_screen(inspection, texts, report, history=history, now=now)
            return inspection.model_copy(
                update={"quarantined": list(inspection.quarantined) + added, "injection_guard": report}
            )

    def _screen_cannot_run(self, inspection: Inspection) -> Optional[str]:
        """Why the screen may not send anything for this inspection, or None."""
        if self.settings.screen.mode == "off":
            return 'it is switched off (screen mode "off")'
        if inspection.status != "done":
            return f"the inspection did not finish (status: {inspection.status})"
        if self.provider.name == OFFLINE_PROVIDER or self.settings.provider == OFFLINE_PROVIDER:
            return "the offline test model does not screen page text"
        if self.settings.demo_mode == "replay_only":
            return "demo mode is replay_only, so no new model call is made"
        url = inspection.final_url or inspection.url
        if not origin_allowed(url, self.settings.send_pages_from):
            return blocked_origin_message(url, then="inspect the page again")
        return None

    def _run_screen(
        self,
        inspection: Inspection,
        texts: list[screening.ScreenText],
        report: InjectionGuardReport,
        *,
        history: CallHistory,
        now: Optional[datetime],
    ) -> list[QuarantinedText]:
        """Send the screen requests in turn; fill in the report and return the new quarantine entries."""
        added: list[QuarantinedText] = []
        next_number = 1 + max(
            (int(match.group(1)) for item in inspection.quarantined if (match := re.fullmatch(r"q(\d+)", item.quarantine_id))),
            default=0,
        )

        def quarantine(item: screening.ScreenText, rule: str, reason: str) -> None:
            nonlocal next_number
            added.append(
                QuarantinedText(
                    quarantine_id=f"q{next_number:03d}",
                    element_id=item.element_id,
                    css_path=item.css_path,
                    source=item.source,
                    hidden=item.hidden,
                    text=item.text[:300],
                    matched_rules=[rule],
                    screen_reason=reason,
                )
            )
            next_number += 1

        groups = screening.batches(texts, self.settings.screen.max_chars_per_call)
        checked = 0
        retry_withheld = False

        def retry_permitted(_transport_attempt: int) -> bool:
            return _screen_permitted(history, inspection, self.provider.name)
        answered = False
        failures: list[str] = []
        unknown_ids = 0
        latencies: list[float] = []
        stop_reason: Optional[str] = None

        for number, group in enumerate(groups):
            if number >= self.settings.screen.max_calls:
                stop_reason = f"the page needed more than max_calls ({self.settings.screen.max_calls}) screen calls"
                break
            moment = as_utc(now) if now is not None else utc_now()
            built = screening.build_screen_request(group, self.settings, rng=self.rng, provider_name=self.provider.name)
            base = {
                "call_id": new_call_id(moment),
                "inspection_id": inspection.inspection_id,
                "element_ids": list(dict.fromkeys(item.element_id for item in group if item.element_id)),
                "goal": "",
                "provider": self.provider.name,
                "provider_attempts": 0,
                "model": self.settings.model,
                "created_at": to_iso(moment),
                "request_hash": built.request_hash,
                "input_tokens_counted": built.input_tokens_estimate,
                "purpose": "screen",
                "screen_texts": len(group),
            }

            refusal = quota.refusal_reason(
                estimate=built.input_tokens_estimate,
                settings=self.settings,
                provider=self.provider.name,
                recent_calls=quota.calls_for_quota(history, moment, self.settings),
                now=moment,
            )
            if refusal is not None:
                if refusal == quota.CEILING_REASON:
                    refusal = "this screen request is larger than max_input_tokens"
                self._save_screen_call(ModelCall(**base, refusal_reason=refusal), history, report)
                stop_reason = refusal
                break

            if not _screen_permitted(history, inspection, self.provider.name):
                stop_reason = _NO_SCREEN_PERMISSION
                break
            try:
                result = self.provider.generate(replace(built.request, retry_permitted=retry_permitted))
            except ProviderError as error:
                base.update(transport_fields(error))
                reason = failure_reason(error)
                if error.latency_ms is not None:
                    latencies.append(error.latency_ms)
                call = ModelCall(**base, latency_ms=error.latency_ms, error=f"model not available: {reason}")
                self._save_screen_call(call, history, report)
                retry_withheld = error.kind == "permission"
                stop_reason = reason
                break

            latencies.append(result.latency_ms)
            tokens = token_fields(result, built.input_tokens_estimate, self.provider.name)
            common = {**base, **transport_fields(result), **tokens, "model_version": result.model_version, "latency_ms": result.latency_ms}
            answered = True
            checked += len(group)
            try:
                answer = screening.parse_screen(result.text, built)
            except screening.ScreenCheckFailed as problem:
                detail = str(problem)
                error = f"the model screen failed its own check: {detail}" + finish_note(
                    result, self.settings.screen.max_output_tokens
                )
                self._save_screen_call(ModelCall(**common, raw_text=result.text, error=error), history, report)
                failures.append(
                    f"The model screen failed its own check ({detail}), so the {len(group)} page texts it was "
                    "given were withheld to be safe."
                )
                for item in group:
                    quarantine(
                        item,
                        "model screen check failed",
                        f"withheld to be safe: the model screen failed its own check ({detail})",
                    )
                continue

            self._save_screen_call(
                ModelCall(**common, raw_text=result.text, screen_flagged=len(answer.flagged)), history, report
            )
            unknown_ids += answer.unknown_ids
            report.flagged_by_screen += len(answer.flagged)
            for item, reason in answer.flagged:
                quarantine(item, f"model screen: {reason}", reason)

        notes: list[str] = []
        if stop_reason is not None:
            if checked or retry_withheld:
                notes.append(f"{len(texts) - checked} of {len(texts)} page texts were not checked: {stop_reason}.")
            else:
                notes.append(_not_run_note(stop_reason))
        notes += failures
        if unknown_ids:
            noun = "id; it was" if unknown_ids == 1 else "ids; they were"
            notes.append(f"The model named {unknown_ids} unknown text {noun} ignored.")

        if failures:
            report.screen_status = "failed_closed"
        elif checked == len(texts):
            report.screen_status = "done"
        elif checked or retry_withheld:
            report.screen_status = "incomplete"
        else:
            report.screen_status = "not_run"
        report.screen_note = " ".join(notes)
        report.screen_ms = sum(latencies) if latencies else None
        if answered and "model screen" not in report.layers:
            report.layers.append("model screen")
        return added

    def _save_screen_call(self, call: ModelCall, history: CallHistory, report: InjectionGuardReport) -> None:
        history.save_call(call)
        if self.evidence_log is not None:
            append_evidence(call, self.evidence_log, self.settings)
        report.screen_call_ids.append(call.call_id)

    # ------------------------------------------------------------------------------ usage summary

    def usage_summary(
        self,
        history: CallHistory,
        *,
        browser_ms_values: list[float],
        now: Optional[datetime] = None,
    ) -> UsageSummary:
        """The free-quota and timing meter (extra 6.7)."""
        moment = as_utc(now) if now is not None else utc_now()
        return quota.usage_summary(history, settings=self.settings, provider=self.provider.name,
                                  browser_ms_values=browser_ms_values, now=moment)


# ------------------------------------------------------------------------------ package functions


def _make_provider(settings: ModelClientSettings) -> Provider:
    """The offline test model when the settings say so, else the real provider.

    Gemini is imported here so that reading settings never loads the SDK.
    """
    if settings.provider == OFFLINE_PROVIDER:
        from wta.llm.offline import OfflineProvider

        return OfflineProvider()
    if settings.provider == COMPATIBLE_PROVIDER:
        from wta.llm.compatible import CompatibleChatProvider

        return CompatibleChatProvider(settings)
    from wta.llm.gemini import GeminiProvider

    return GeminiProvider(settings)


def _default_service() -> ModelService:
    settings = effective_settings()
    check_recipient(settings.provider_identity, settings.model)
    log: Optional[Path] = evidence_path(settings)
    if settings.provider == OFFLINE_PROVIDER and log is not None and is_real_log(log, settings):
        log = None  # the offline model never writes the real evidence file
    if settings.provider == COMPATIBLE_PROVIDER and log == (APP_DIR / "evidence/model-calls.jsonl").resolve():
        log = log.with_name("compatible-model-calls.jsonl")
    return ModelService(settings, _make_provider(settings), evidence_log=log)


def suggest(
    inspection: Inspection,
    element_ids: list[str],
    goal: str,
    *,
    history: CallHistory,
    fresh: bool = False,
    now: Optional[datetime] = None,
    goal_unclear: bool = False,
    clarifications: Optional[list[Clarification]] = None,
) -> ModelCall:
    """Ask the model about the selected elements. Always saves and returns a ModelCall.

    For a goal-only call the caller passes every in-scope element id.
    `goal_unclear` and `clarifications` (answered questions, oldest first) come from the TesterSession
    (10b item 7); they are part of the request, so they change the request hash.
    """
    return _default_service().suggest(
        inspection,
        element_ids,
        goal,
        history=history,
        fresh=fresh,
        now=now,
        goal_unclear=goal_unclear,
        clarifications=clarifications,
    )


def screen(inspection: Inspection, *, history: CallHistory, now: Optional[datetime] = None) -> Inspection:
    """Run the model screen over a finished inspection (wta/llm/screening.py); returns the updated copy."""
    return _default_service().screen(inspection, history=history, now=now)


def usage_summary(
    history: CallHistory,
    *,
    browser_ms_values: list[float],
    now: Optional[datetime] = None,
) -> UsageSummary:
    """Calls and tokens since the last daily reset, the time to the next one, model and browser time."""
    return _default_service().usage_summary(history, browser_ms_values=browser_ms_values, now=now)


def model_settings(settings: Optional[ModelClientSettings] = None) -> dict:
    """The settings the UI and /api/config may show. Never the key: only whether one is set.

    `offline` is True when the offline test model answers (WTA_OFFLINE_MODEL=1); the model is then
    shown as "offline test model".
    """
    current = settings or effective_settings()
    has_key = False
    if current.provider == COMPATIBLE_PROVIDER:
        has_key = bool(compatible_key(current))
    elif current.provider != OFFLINE_PROVIDER:
        has_key = key_configured()
    return {
        "provider": current.provider,
        "provider_identity": current.provider_identity,
        "recipient": current.recipient,
        "key_name": current.key_name,
        "local_endpoint": current.keyless_loopback,
        "model": current.model,
        "offline": current.provider == OFFLINE_PROVIDER,
        "key_configured": has_key,
        "thinking_level": current.thinking_level,
        "demo_mode": current.demo_mode,
        "screen_mode": current.screen.mode,
        "limits": current.limits.model_dump(),
        "max_input_tokens": current.max_input_tokens,
        "daily_reset_utc": current.daily_reset_utc,
        "send_pages_from": display_origins(current.send_pages_from),
    }
