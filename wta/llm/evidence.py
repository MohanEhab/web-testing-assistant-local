"""The evidence log: one JSON line per model call.

Every call, fresh, reused, replayed or refused, appends one line to `evidence/model-calls.jsonl` (the
path in `evidence_log` of config/model-client.json, or the environment variable WTA_MODEL_LOG). The line
holds the design's usage fields (model_id, input_tokens,
output_tokens and elapsed_ms as integers, refusal_reason or summary) and the call's bookkeeping. It
never holds prompt text, the goal or the key. The model's own one-line `summary` is kept, and it may
quote a word or two from the page. A suggest line has no "purpose" key, exactly as in Phase 1; a
screen line adds its counts, and a Phase 2 line (case plan, plan revision, code generation) adds the
purpose, the plan or code id (`subject_id`) and the `attempt`.

A count the provider did not return, and every count of a call refused before sending, is written as
null, never 0 (rule 5.6; the schema allows null). elapsed_ms stays an
integer as the schema requires: 0 for a call that took no provider time (refused, stopped before
sending).
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Optional

from wta.llm.settings import APP_DIR, ModelClientSettings
from wta.models import ModelCall

LOG_ENV = "WTA_MODEL_LOG"

# The Phase 2 call purposes. Their lines also name the purpose, the plan or code they are about
# (subject_id) and the repair attempt, and take the summary from the stored answer (`payload`).
PHASE2_PURPOSES = frozenset({"case_plan", "case_plan_revision", "codegen"})

_write_lock = threading.Lock()


def default_evidence_path(settings: ModelClientSettings) -> Path:
    """The real evidence file the app writes at run time."""
    path = Path(settings.evidence_log)
    return path if path.is_absolute() else APP_DIR / path


def evidence_path(settings: ModelClientSettings) -> Path:
    """Where this process writes evidence: WTA_MODEL_LOG when it is set, else the real file."""
    override = os.environ.get(LOG_ENV, "").strip()
    return Path(override) if override else default_evidence_path(settings)


def is_real_log(path: Path, settings: ModelClientSettings) -> bool:
    """True when `path` is the real evidence file that goes in the hand-in."""
    return Path(path).resolve() == default_evidence_path(settings).resolve()


def running_under_pytest() -> bool:
    return "PYTEST_CURRENT_TEST" in os.environ


def _whole(value: Optional[float]) -> int:
    return int(round(value)) if value is not None else 0


def evidence_line(call: ModelCall) -> dict:
    """The JSON line for one call. No prompt text, no goal, no key."""
    line: dict = {
        "call_id": call.call_id,
        "created_at": call.created_at,
        "provider": call.provider,
        "model_id": call.model,
        "model_version": call.model_version,
        "input_tokens": call.prompt_tokens,
        "output_tokens": call.completion_tokens,
        "thinking_tokens": call.thinking_tokens,
        "total_tokens": call.total_tokens,
        "elapsed_ms": _whole(call.latency_ms),
        "token_source": call.token_source,
        "input_tokens_counted": call.input_tokens_counted,
        "cached": call.cached,
        "demo_replay": call.demo_replay,
        "inspection_id": call.inspection_id,
        "element_ids": list(call.element_ids),
        "grounding_valid": call.grounding.valid if call.grounding is not None else None,
    }
    phase2 = call.purpose in PHASE2_PURPOSES
    if call.purpose == "screen":
        line["purpose"] = call.purpose
        line["screen_texts"] = call.screen_texts
        line["screen_flagged"] = call.screen_flagged
    elif phase2:
        line["purpose"] = call.purpose
        line["subject_id"] = call.subject_id
        line["attempt"] = call.attempt
        if call.framing_receipt is not None:
            line["framing_receipt"] = call.framing_receipt.model_dump(mode="json")
    if call.refusal_reason is not None:
        line["refusal_reason"] = call.refusal_reason
    elif call.response is not None:
        line["summary"] = call.response.summary
    elif phase2 and call.payload is not None and isinstance(call.payload.get("summary"), str):
        line["summary"] = call.payload["summary"]
    elif call.purpose == "screen" and call.error is None and call.screen_flagged is not None:
        # The model screen's answer is a list of text ids, so the line gets a counted summary instead.
        line["summary"] = f"model screen: {call.screen_texts} page texts checked, {call.screen_flagged} flagged"
    if call.error is not None:
        line["error"] = call.error
    return line


def append_evidence(call: ModelCall, path: Path, settings: ModelClientSettings) -> None:
    """Append the call's line. A test run never writes the real file, even by mistake."""
    if running_under_pytest() and is_real_log(path, settings):
        return
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(evidence_line(call), ensure_ascii=False) + "\n"
    with _write_lock, path.open("a", encoding="utf-8") as handle:
        handle.write(text)
