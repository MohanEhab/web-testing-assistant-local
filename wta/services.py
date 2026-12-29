"""The functions the web pages and the JSON API call (protocols.Services).

Every function here is a module-level function with exactly the name and arguments of
`protocols.Services`. The web pages (wta/ui/) and the JSON API (wta/api/) both call these, so they
always agree. Errors the tester can fix raise `InvalidInput` (shown as 422); ids that do not exist
raise `NotFound` (shown as 404).

The other parts are reached through two small hooks, `_run_inspection` and `_llm`, which import the
browser runner and the model layer only when they are first needed. The tests replace both hooks
with fakes, so this module and its tests work without a browser, a network or an API key.

Every tester action is written to the audit trail (`Event`): inspection_started, inspection_done,
inspection_failed, scope_refined, goal_set, selection_changed, goal_unclear_set, model_called,
assumption_answered, clarification_answered, rescan_compared and export_downloaded.
"""

from __future__ import annotations

import importlib
import logging
import secrets
import threading
import tempfile
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Optional, get_args
from urllib.parse import urlsplit

from wta import __version__, config
from wta.compare import compare_inspections
from wta.export import design_export, native_export
from wta.models import (
    LIVE_MAP_SECONDS,
    BrowserInfo,
    CasePlanAnswer,
    Clarification,
    Event,
    GuardMode,
    InjectionGuardReport,
    Inspection,
    InspectionComparison,
    InspectionJob,
    InspectionSummary,
    ModelCall,
    ProgressLine,
    RemoteScreenGrant,
    Scope,
    TesterSession,
    call_payload,
    plan_question_applies,
    UsageSummary,
)
from wta.protocols import InvalidInput, NotFound
from wta.store import Store, get_store, now_iso

log = logging.getLogger(__name__)

INSPECTION_TIMEOUT_S = 90
MAX_URL_LENGTH = 2048
MAX_GOAL_LENGTH = 2000
MAX_SELECTOR_LENGTH = 500
RECENT_BROWSER_TIMES = 20
DEFAULT_PORTS = {"http": 80, "https": 443}

# Shown by get_config when the model layer cannot be loaded.
FALLBACK_MODEL_SETTINGS = {
    "provider": "gemini",
    "model": "gemini-3.5-flash-lite",
    "key_configured": False,
    "demo_mode": "off",
}

# How the error of a call the model layer crashed on begins (wta/llm/quota.py and wta/ui/view.py have the same).
MODEL_LAYER_FAILED = "the model layer failed"

# Only one inspection uses a browser at a time: a headed Chromium needs several hundred megabytes
# and the presenting machine often has only 3 to 5 GB free. A second inspection waits for the first.
_browser_slot = threading.Semaphore(1)
# The background thread of each inspection started by this process, so callers can wait for it.
_threads: dict[str, threading.Thread] = {}
# Session changes are read-modify-write, so two quick changes from the page must not interleave.
_session_lock = threading.Lock()


# ----------------------------------------------------------------- hooks the tests replace


def _run_inspection(job: InspectionJob, on_progress: Callable[[ProgressLine], None]) -> Inspection:
    """Run the isolated browser runner. Blocking; returns a done or failed inspection."""
    from wta.runner.runner import run_inspection

    return run_inspection(job, on_progress=on_progress)


def _llm():
    """The model layer module, with suggest, usage_summary and model_settings.

    importlib returns the module registered under the name, so a unit test can put a stand-in there.
    """
    return importlib.import_module("wta.llm")


# ------------------------------------------------------------------------------------ config


def get_config() -> dict:
    """Provider, model, whether a key is configured (bool), headed default, demo mode. Never a key."""
    try:
        settings = dict(_llm().model_settings())
    except Exception as error:  # the model layer is missing or broken: the pages still need an answer
        log.warning("model settings unavailable: %s", type(error).__name__)
        settings = dict(FALLBACK_MODEL_SETTINGS)
        settings["model_layer_error"] = "The model configuration could not be loaded. Check the active settings file."
    settings = _without_secrets(settings)
    settings["key_configured"] = bool(settings.get("key_configured", False))
    settings.update(
        {
            "version": __version__,
            "screenshot_form_privacy": config.screenshot_form_privacy(),
            "model_origins": settings.get("send_pages_from", []),
            "headed_default": True,
            "inspection_timeout_s": INSPECTION_TIMEOUT_S,
        }
    )
    return settings


def _without_secrets(settings: dict) -> dict:
    """Drop any entry that could hold a key, whatever the model layer returned."""
    return {
        name: value
        for name, value in settings.items()
        if name == "key_configured" or not any(word in name.lower() for word in ("key", "secret", "password"))
    }


# ------------------------------------------------------------------------------- inspections


def start_inspection(
    url: str,
    scope: Optional[Scope] = None,
    headed: bool = True,
    parent_inspection_id: Optional[str] = None,
    classifier_mode: Optional[str] = None,
    live_map: bool = False,
    allow_remote_screen: bool = False,
    refresh_map_assets: bool = False,
    live_load_site_resources: bool = False,
) -> str:
    """Validate the URL, store a running inspection, start the runner in a background thread and
    return the new inspection_id at once.

    A rescan or a refinement passes `parent_inspection_id`: it becomes a new inspection with the
    parent's pass number plus one, and the parent is never changed. A rescan without a scope keeps
    the parent's scope.

    `classifier_mode` is an optional override. A value that is not a
    mode is refused before anything is stored.
    """
    if type(allow_remote_screen) is not bool:
        raise InvalidInput("allow_remote_screen must be true or false.")
    if allow_remote_screen and _llm().model_settings().get("provider") == "openai-compatible":
        raise InvalidInput("Automatic remote screening is unavailable for this compatible endpoint. Use local screening.")
    url, approved_origin = _check_url(url)
    headed = headed or live_map
    if classifier_mode is not None and classifier_mode not in get_args(GuardMode):
        raise InvalidInput(f"the classifier mode must be one of {', '.join(get_args(GuardMode))}")
    store = get_store()

    parent = None
    if parent_inspection_id:
        parent = store.get_inspection(parent_inspection_id)
        if parent is None:
            raise NotFound(f"No inspection has the id {parent_inspection_id}.")
    if scope is None:
        scope = parent.scope if parent else Scope()
    scope = _check_scope(scope)
    inspection_pass = parent.inspection_pass + 1 if parent else 1

    inspection_id = _new_inspection_id(store)
    artifacts_dir = config.inspection_artifacts_dir(inspection_id)
    artifacts_dir.mkdir(parents=True, exist_ok=False)

    store.insert_inspection(
        Inspection(
            inspection_id=inspection_id,
            url=url,
            started_at=now_iso(),
            scope=scope,
            status="running",
            live_map_requested=live_map,
            live_load_site_resources=live_map and live_load_site_resources,
            remote_screen_grant=(RemoteScreenGrant(inspection_id=inspection_id, url=url, scope=scope)
                                 if allow_remote_screen else None),
            inspection_pass=inspection_pass,
            parent_inspection_id=parent_inspection_id or None,
            approved_origin=approved_origin,
            browser=BrowserInfo(headless=not headed),
        )
    )
    store.add_event(
        "inspection_started",
        inspection_id,
        {
            "url": url,
            "headed": headed,
            "inspection_pass": inspection_pass,
            "parent_inspection_id": parent_inspection_id or None,
        },
    )
    if parent is not None and scope != parent.scope:
        store.add_event(
            "scope_refined",
            inspection_id,
            {
                "parent_inspection_id": parent.inspection_id,
                "parent_scope": parent.scope.model_dump(),
                "scope": scope.model_dump(),
            },
        )

    job = InspectionJob(
        inspection_id=inspection_id,
        url=url,
        scope=scope,
        headed=headed,
        live_map=live_map,
        live_load_site_resources=live_map and live_load_site_resources,
        live_asset_cache_dir=str(config.inspection_artifacts_dir(parent.inspection_id) / "live-assets")
        if live_map and parent and parent.approved_origin == approved_origin else "",
        approved_origin=approved_origin,
        artifacts_dir=str(artifacts_dir),
        timeout_s=(INSPECTION_TIMEOUT_S + (LIVE_MAP_SECONDS if live_map else 0)
                   + (INSPECTION_TIMEOUT_S if live_map and live_load_site_resources else 0)),
        parent_inspection_id=parent_inspection_id or None,
        inspection_pass=inspection_pass,
        classifier_mode=classifier_mode,
    )
    thread = threading.Thread(
        target=_run_in_background, args=(job, store, refresh_map_assets), name=f"inspection-{inspection_id}", daemon=True
    )
    _threads[inspection_id] = thread
    thread.start()
    return inspection_id


def wait_for_inspection(inspection_id: str, timeout_s: float = INSPECTION_TIMEOUT_S + 30) -> bool:
    """Wait until the background thread of an inspection started by this process has finished.

    Returns True when it has finished (or was not started by this process), False on timeout. Used by
    the tests and by scripts; the web pages poll the progress instead.
    """
    thread = _threads.get(inspection_id)
    if thread is None:
        return True
    thread.join(timeout_s)
    return not thread.is_alive()


def recover_interrupted_inspections() -> list[str]:
    """Mark inspections that a stopped app left running as failed. Called when the app starts.

    Without this, an inspection whose server was stopped half way would show "running" for ever.
    Returns the ids it marked.
    """
    store = get_store()
    marked = []
    for inspection_id in store.running_inspection_ids():
        thread = _threads.get(inspection_id)
        if thread is not None and thread.is_alive():
            continue
        stored = store.get_inspection(inspection_id)
        if stored is None:
            continue
        error = "the app stopped before this inspection finished; start it again"
        _store_result(store, stored.model_copy(update={"status": "failed", "error": error, "finished_at": now_iso()}))
        marked.append(inspection_id)
    return marked


def get_progress(inspection_id: str) -> list[ProgressLine]:
    """Progress lines so far, oldest first. NotFound for an unknown id."""
    store = get_store()
    _require_inspection(store, inspection_id)
    return store.list_progress(inspection_id)


def finish_live_map(inspection_id: str) -> None:
    """Release a mapped browser when its tester finishes from the progress page."""
    inspection = get_inspection(inspection_id)
    if not inspection.live_map_requested:
        raise InvalidInput("This inspection has no live map.")
    if inspection.status == "running":
        (config.inspection_artifacts_dir(inspection.inspection_id) / "finish-live-map").touch()


def list_inspections() -> list[InspectionSummary]:
    """Newest first."""
    return get_store().list_inspections()


def get_inspection(inspection_id: str) -> Inspection:
    """NotFound for an unknown id."""
    return _require_inspection(get_store(), inspection_id)


def screenshot_file(inspection_id: str) -> Path:
    """Absolute path of the full-page screenshot. NotFound if there is none."""
    inspection = get_inspection(inspection_id)
    path = config.resolve_data_path(inspection.screenshot_path or "")
    if path is None or not path.is_file():
        raise NotFound(f"Inspection {inspection_id} has no screenshot.")
    return path


# ------------------------------------------------------------------------------ tester session


def get_session(inspection_id: str) -> TesterSession:
    """The tester's goal, selection and assumption answers; an empty session if none yet."""
    store = get_store()
    _require_inspection(store, inspection_id)
    return _read_session(store, inspection_id)


def _read_session(store: Store, inspection_id: str) -> TesterSession:
    session = store.get_session(inspection_id) or TesterSession(inspection_id=inspection_id)
    # Older answers predate explicit goal scoping. Their original suggestion retains the goal.
    for item in session.clarifications:
        if item.goal is None:
            source = store.get_call(item.call_id)
            if source and source.purpose == "suggest":
                item.goal = source.goal
    return session


def update_session(
    inspection_id: str,
    goal: Optional[str] = None,
    selected_element_ids: Optional[list[str]] = None,
    goal_unclear: Optional[bool] = None,
    *, expected_session: TesterSession | None = None,
) -> TesterSession:
    """Change only the fields given. Unknown element ids raise InvalidInput.

    `goal_unclear` is the tester's "my goal is not clear yet" tick. Records
    goal_set, selection_changed and goal_unclear_set events, only when the value really changes.
    """
    store = get_store()
    inspection = _require_inspection(store, inspection_id)
    if goal is not None:
        goal = _check_goal(goal)
    if selected_element_ids is not None:
        selected_element_ids = _check_element_ids(inspection, selected_element_ids)

    with _session_lock:
        session = _read_session(store, inspection_id)
        if expected_session is not None and session != expected_session:
            raise InvalidInput("The inspection changed. Review the goal, selection and examples before changing scope.")
        changes: dict = {}
        if goal is not None and goal != session.goal:
            changes["goal"] = goal
        if selected_element_ids is not None and selected_element_ids != session.selected_element_ids:
            changes["selected_element_ids"] = selected_element_ids
        if goal_unclear is not None and bool(goal_unclear) != session.goal_unclear:
            changes["goal_unclear"] = bool(goal_unclear)
        if not changes:
            return session
        old_selection = session.selected_element_ids
        session = session.model_copy(update={**changes, "updated_at": now_iso()})
        store.save_session(session)

    if "goal" in changes:
        store.add_event("goal_set", inspection_id, {"goal": session.goal})
    if "selected_element_ids" in changes:
        store.add_event(
            "selection_changed",
            inspection_id,
            {
                "selected_element_ids": session.selected_element_ids,
                "added": [i for i in session.selected_element_ids if i not in old_selection],
                "removed": [i for i in old_selection if i not in session.selected_element_ids],
            },
        )
    if "goal_unclear" in changes:
        store.add_event("goal_unclear_set", inspection_id, {"goal_unclear": session.goal_unclear})
    return session


def answer_clarification(inspection_id: str, call_id: str, index: int, answer: str) -> TesterSession:
    """Store the tester's typed answer to one of the model's clarifying questions.

    An unknown call or question number, or an empty answer, raises InvalidInput. A second answer to the
    same question replaces the first and moves to the end, so the list stays oldest first. Records a
    clarification_answered event. The next model call sends the answers as the tester's requirements.
    """
    store = get_store()
    _require_inspection(store, inspection_id)
    answer = (answer or "").strip()
    if not answer:
        raise InvalidInput("type an answer to the question first")
    if len(answer) > MAX_GOAL_LENGTH:
        raise InvalidInput(f"the answer is longer than {MAX_GOAL_LENGTH} characters")
    call = store.get_call(call_id)
    if call is None:
        raise InvalidInput(f"no model call with id {call_id}")
    if call.inspection_id != inspection_id:
        raise InvalidInput(f"model call {call_id} belongs to another inspection")
    response = call_payload(call, CasePlanAnswer) if call.purpose == "case_plan" else call.response
    questions = response.clarifying_questions if response else []
    if not 0 <= index < len(questions):
        raise InvalidInput(f"model call {call_id} has no question number {index}")

    with _session_lock:
        session = _read_session(store, inspection_id)
        goal = call.goal
        if call.purpose == "case_plan":
            goal = session.goal.strip()
            if not plan_question_applies(call, session):
                raise InvalidInput("The goal or selection changed. Propose a plan for the current inspection.")
        previous = next((c for c in reversed(session.clarifications)
                         if c.goal == goal and c.question == questions[index]), None)
        if previous and previous.call_id == call_id and previous.index == index and previous.answer == answer:
            return session
        clarification = Clarification(call_id=call_id, index=index, question=questions[index], answer=answer,
                                      answered_at=now_iso(), goal=goal)
        kept = [c for c in session.clarifications if (c.call_id, c.index) != (call_id, index)]
        session = session.model_copy(update={"clarifications": [*kept, clarification], "updated_at": now_iso()})
        store.save_session(session)

    store.add_event(
        "clarification_answered",
        inspection_id,
        {"call_id": call_id, "index": index, "question": clarification.question, "answer": answer},
    )
    return session


def answer_assumption(
    inspection_id: str,
    call_id: str,
    index: int,
    answer: Literal["confirmed", "rejected"],
) -> TesterSession:
    """Store the tester's one-click answer to one model assumption. Records an event."""
    store = get_store()
    _require_inspection(store, inspection_id)
    if answer not in ("confirmed", "rejected"):
        raise InvalidInput("an assumption can only be confirmed or rejected")
    call = store.get_call(call_id)
    if call is None:
        raise NotFound(f"No model call has the id {call_id}.")
    if call.inspection_id != inspection_id:
        raise InvalidInput(f"model call {call_id} belongs to another inspection")
    assumptions = call.response.assumptions if call.response else []
    if not 0 <= index < len(assumptions):
        raise InvalidInput(f"model call {call_id} has no assumption number {index}")

    with _session_lock:
        session = store.get_session(inspection_id) or TesterSession(inspection_id=inspection_id)
        answers = dict(session.assumption_answers)
        # The same answer shown on another card (a reused or repeated call) gets the tester's answer too.
        for same_id in [call_id] + _same_answer_call_ids(store, call):
            answers[f"{same_id}#{index}"] = answer
        session = session.model_copy(update={"assumption_answers": answers, "updated_at": now_iso()})
        store.save_session(session)

    store.add_event(
        "assumption_answered",
        inspection_id,
        {"call_id": call_id, "index": index, "answer": answer, "assumption": assumptions[index].text},
    )
    return session


# --------------------------------------------------------------------------------- model calls


def suggest(
    inspection_id: str,
    element_ids: list[str],
    goal: str,
    fresh: bool = False,
) -> ModelCall:
    """Ask the model about the selected elements. Always returns a ModelCall: a refused, failed or
    replayed call carries refusal_reason or error instead of raising. Records an event.

    An empty `element_ids` list is a goal-only call: every element the inspection
    holds is sent, which is the scope of that pass. The model layer counts the prompt first and refuses
    without sending when it is over the input-token ceiling.

    The tester's "my goal is not clear yet" tick and answered clarifying questions come from the stored
    session and go to the model layer with the call.

    Requests the tester can fix (unknown elements, an unfinished inspection, a page with no elements)
    raise InvalidInput before anything reaches the model layer.
    """
    store = get_store()
    inspection = _require_inspection(store, inspection_id)
    if inspection.status != "done":
        raise InvalidInput(f"inspection {inspection_id} is {inspection.status}; only a finished inspection can be sent")
    element_ids = _check_element_ids(inspection, element_ids)
    goal_only = not element_ids
    if goal_only:
        element_ids = [element.element_id for element in inspection.elements]
        if not element_ids:
            raise InvalidInput(f"inspection {inspection_id} found no elements to send")
    goal = _check_goal(goal)

    session = _read_session(store, inspection_id)
    from wta.clarification_review import scope_unknown_answers
    from wta.llm.prompt import answered_clarifications
    requested_scope = session.model_copy(update={"goal": goal, "selected_element_ids": element_ids})
    applicable = answered_clarifications(scope_unknown_answers(requested_scope, store.get_call).clarifications, goal)
    # Sent only when the tester used them, so a call without them looks exactly as before 10b.
    extra: dict = {}
    if session.goal_unclear:
        extra["goal_unclear"] = True
    if applicable:
        extra["clarifications"] = applicable

    try:
        call = _llm().suggest(inspection, element_ids, goal, history=store, fresh=fresh, **extra)
    except Exception as error:  # the model layer should never raise; if it does, the tester still gets an answer
        log.exception("the model layer raised instead of returning a call")
        call = _model_layer_failure(inspection_id, element_ids, goal, error)
        store.save_call(call)
    _carry_assumption_answers(store, call)

    # Each line of the trail says what happened (rehearsal 2, F2): no flag that reads "no", no answer
    # count for a request that never went out, and a reason only when there is one.
    result = _call_result(call)
    detail: dict = {
        "call_id": call.call_id,
        "result": result,
        "element_ids": element_ids,
        "goal_only": goal_only,
        "goal": goal,
        "goal_unclear": session.goal_unclear,
    }
    if result in ("fresh call", "failed") and call.request_hash:
        detail["clarifications_sent"] = len(applicable)
    if fresh:
        detail["asked_for_a_fresh_call"] = True
    if call.refusal_reason or call.error:
        detail["reason"] = call.refusal_reason or call.error
    store.add_event("model_called", inspection_id, detail)
    return call


def _same_answer_call_ids(store: Store, call: ModelCall) -> list[str]:
    """The other calls of the call's inspection that show the same answer to the same request, newest first.

    A reused answer is stored as a new call with a new id, so the tester's answers to its
    assumptions, keyed by call id, are shared between the calls this returns.
    """
    if call.response is None or not call.request_hash:
        return []
    return [
        other.call_id
        for other in store.list_calls(call.inspection_id)
        if other.call_id != call.call_id
        and other.request_hash == call.request_hash
        and other.response == call.response
    ]


def _carry_assumption_answers(store: Store, call: ModelCall) -> None:
    """Give a new call the answers the tester already gave to the same assumptions on an earlier card."""
    if call.response is None or not call.response.assumptions:
        return
    same_ids = _same_answer_call_ids(store, call)
    if not same_ids:
        return
    with _session_lock:
        session = store.get_session(call.inspection_id)
        if session is None:
            return
        answers = dict(session.assumption_answers)
        for index in range(len(call.response.assumptions)):
            earlier = [answers[f"{same_id}#{index}"] for same_id in same_ids if f"{same_id}#{index}" in answers]
            if earlier:
                answers.setdefault(f"{call.call_id}#{index}", earlier[0])
        if answers != session.assumption_answers:
            store.save_session(session.model_copy(update={"assumption_answers": answers, "updated_at": now_iso()}))


def _call_result(call: ModelCall) -> str:
    """What happened to a model call, in words for the event trail.

    The kinds and their order are the ones the pages show (wta/ui/view.py call_status): "not sent" is a
    call turned back before its request was built (an error and no request hash), the calls
    wta/llm/quota.py stopped_before_sending counts with the refusals.
    """
    if call.refusal_reason is not None:
        return "refused before sending"
    if call.demo_replay:
        return "model not available, reused answer shown"
    if call.cached:
        return "reused answer"
    if call.error and "not available" in call.error.lower():
        return "model not available"
    if call.error and not call.request_hash and not call.error.startswith(MODEL_LAYER_FAILED):
        return "not sent"
    if call.error:
        return "failed"
    return "fresh call"


def list_model_calls(inspection_id: Optional[str] = None) -> list[ModelCall]:
    """Newest first; all calls when inspection_id is None."""
    store = get_store()
    if inspection_id is not None:
        _require_inspection(store, inspection_id)
    return store.list_calls(inspection_id)


def usage_summary() -> UsageSummary:
    """The free-quota and timing meter. Browser times of recent inspections go in oldest first."""
    store = get_store()
    return _llm().usage_summary(store, browser_ms_values=store.recent_browser_ms(RECENT_BROWSER_TIMES))


# ------------------------------------------------------------------------- compare and export


def compare(base_inspection_id: str, other_inspection_id: str) -> InspectionComparison:
    """The rescan preview. Records an event."""
    store = get_store()
    base = _require_inspection(store, base_inspection_id)
    other = _require_inspection(store, other_inspection_id)
    for inspection in (base, other):
        if inspection.status != "done":
            raise InvalidInput(
                f"inspection {inspection.inspection_id} is {inspection.status}; only finished inspections can be compared"
            )
    comparison = compare_inspections(base, other)
    store.add_event(
        "rescan_compared",
        other_inspection_id,
        {
            "base_inspection_id": base_inspection_id,
            "other_inspection_id": other_inspection_id,
            "added": len(comparison.added),
            "removed": len(comparison.removed),
            "changed": len(comparison.changed),
            "unchanged": comparison.unchanged_count,
        },
    )
    return comparison


def list_events(inspection_id: Optional[str] = None) -> list[Event]:
    """The audit trail of tester actions, newest first."""
    store = get_store()
    if inspection_id is not None:
        _require_inspection(store, inspection_id)
    return store.list_events(inspection_id)


def export_inspection(inspection_id: str, shape: Literal["native", "design"] = "native") -> dict:
    """native: the Inspection as JSON. design: the design's page-record shape."""
    if shape not in ("native", "design"):
        raise InvalidInput("the export shape must be native or design")
    store = get_store()
    inspection = _require_inspection(store, inspection_id)
    if shape == "native":
        data = native_export(inspection)
    else:
        parent = None
        if inspection.parent_inspection_id:
            parent = store.get_inspection(inspection.parent_inspection_id)
        data = design_export(inspection, parent)
    store.add_event("export_downloaded", inspection_id, {"shape": shape})
    return data


# ---------------------------------------------------------------------- the background thread


def _run_in_background(job: InspectionJob, store: Store, refresh_map_assets: bool = False) -> None:
    """Run one inspection and store its progress and result. Never raises: it runs in a thread."""

    def on_progress(line: ProgressLine) -> None:
        try:
            store.add_progress(job.inspection_id, line)
        except Exception:
            log.exception("could not store a progress line of %s", job.inspection_id)

    result: Optional[Inspection] = None
    crash: Optional[str] = None
    try:
        if not _browser_slot.acquire(blocking=False):
            on_progress(
                ProgressLine(step="queued", message="Waiting for the previous inspection to close its browser", at=now_iso())
            )
            _browser_slot.acquire()
        try:
            missing_passive_assets = (refresh_map_assets and job.live_asset_cache_dir
                                      and not (Path(job.live_asset_cache_dir) / "manifest.json").is_file())
            if job.live_map and not job.live_load_site_resources and missing_passive_assets:
                on_progress(ProgressLine(step="preparing", message="Reloading the inspected page to collect its public display assets.", at=now_iso()))
                with tempfile.TemporaryDirectory(dir=job.artifacts_dir) as folder:
                    preparation = job.model_copy(update={"live_map": False, "live_asset_cache_dir": "",
                        "live_load_site_resources": False,
                        "headed": False, "classifier_mode": "off", "artifacts_dir": folder,
                        "timeout_s": INSPECTION_TIMEOUT_S})
                    captured = _run_inspection(preparation, lambda line: None)
                    if captured.status != "done":
                        raise InvalidInput(captured.error or "Could not reload the page for the live map.")
                    prepared_job = job.model_copy(update={"live_asset_cache_dir": str(Path(folder) / "live-assets")})
                    result = _run_inspection(prepared_job, on_progress)
            else:
                result = _run_inspection(job, on_progress)
        finally:
            _browser_slot.release()
    except Exception as error:
        log.exception("the runner raised for %s", job.inspection_id)
        crash = f"the browser runner stopped with an error: {type(error).__name__}: {error}"

    try:
        stored = store.get_inspection(job.inspection_id)
        if stored is None:  # cannot happen: start_inspection stored it before starting this thread
            return
        finished = _finished_inspection(job, stored, result, crash)
        if finished.status == "done":
            finished = _screen_page_text(store, finished, on_progress)
        _store_result(store, finished)
    except Exception:
        log.exception("could not store the result of %s", job.inspection_id)


def _screen_page_text(store: Store, finished: Inspection, on_progress: Callable[[ProgressLine], None]) -> Inspection:
    """Run the model screen, the injection guard's second layer, over a finished inspection.

    The remote screen checks the saved permission before reading candidate text. It adds flagged items to
    the quarantine list before storage. It never stops an inspection from finishing: if the model layer
    raises, the inspection is kept as the browser found it and the guard report says the screen did
    not run.
    """
    on_progress(ProgressLine(step="screening", message="Checking remote screening settings and permission", at=now_iso()))
    try:
        return _llm().screen(finished, history=store)
    except Exception as error:  # the model layer should never raise; the inspection must still finish
        log.exception("the model screen raised for %s", finished.inspection_id)
        note = f"The model screen did not run: it stopped with an error ({type(error).__name__})."
        report = (finished.injection_guard or InjectionGuardReport()).model_copy(
            update={"screen_status": "not_run", "screen_note": note}
        )
        return finished.model_copy(update={"injection_guard": report})


def _finished_inspection(
    job: InspectionJob, stored: Inspection, result: Optional[Inspection], crash: Optional[str]
) -> Inspection:
    """The inspection to store at the end: the runner's result with the job's identity kept.

    The id, pass number, parent, approved origin and start time always come from the stored running
    inspection, so a runner mistake can never attach a result to the wrong record.
    """
    if result is None:
        return stored.model_copy(
            update={"status": "failed", "error": crash or "the browser runner returned nothing", "finished_at": now_iso()}
        )
    update: dict = {
        "inspection_id": job.inspection_id,
        "url": stored.url,
        "started_at": stored.started_at,
        "remote_screen_grant": stored.remote_screen_grant,
        "live_map_requested": job.live_map,
        "live_load_site_resources": job.live_load_site_resources,
        "inspection_pass": job.inspection_pass,
        "parent_inspection_id": job.parent_inspection_id,
        "approved_origin": job.approved_origin,
        "element_count": len(result.elements),
        "finished_at": result.finished_at or now_iso(),
    }
    if result.status == "running":
        update["status"] = "failed"
        update["error"] = "the browser runner returned an unfinished inspection"
    return result.model_copy(update=update)


def _store_result(store: Store, finished: Inspection) -> None:
    """Finish the stored inspection, close its progress with done or failed, and record the event."""
    store.finish_inspection(finished)
    lines = store.list_progress(finished.inspection_id)
    if not lines or lines[-1].step not in ("done", "failed"):
        if finished.status == "done":
            message = f"Inspection finished: {finished.element_count} elements found"
        else:
            message = f"Inspection failed: {finished.error}"
        store.add_progress(finished.inspection_id, ProgressLine(step=finished.status, message=message, at=now_iso()))
    if finished.status == "done":
        store.add_event(
            "inspection_done",
            finished.inspection_id,
            {"element_count": finished.element_count, "browser_ms": finished.browser_ms,
             "site_version": finished.site_version},
        )
    else:
        store.add_event("inspection_failed", finished.inspection_id, {"error": finished.error})


# ------------------------------------------------------------------------------------ checks


def _require_inspection(store: Store, inspection_id: str) -> Inspection:
    inspection = store.get_inspection(inspection_id)
    if inspection is None:
        raise NotFound(f"No inspection has the id {inspection_id}.")
    return inspection


def _check_url(url: str) -> tuple[str, str]:
    """Check an address the tester typed. Returns (the address, its origin).

    Only http and https are accepted, with a host name and no user name or password (a password in
    an address would end up in the database, the logs and the model prompt). The origin is the
    standard web origin: lower-case scheme and host, and the port only when it is not the default.
    """
    text = (url or "").strip()
    if not text:
        raise InvalidInput("enter the address of the page to inspect")
    if len(text) > MAX_URL_LENGTH:
        raise InvalidInput(f"the address is longer than {MAX_URL_LENGTH} characters")
    if any(char.isspace() or ord(char) < 32 for char in text):
        raise InvalidInput("the address must not contain spaces or control characters")
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        raise InvalidInput(f"not a valid address: {text}") from None
    scheme = parts.scheme.lower()
    if scheme not in DEFAULT_PORTS:
        raise InvalidInput("only http and https addresses can be inspected")
    if not parts.hostname:
        raise InvalidInput("the address has no host name")
    if parts.username is not None or parts.password is not None:
        raise InvalidInput("addresses with a user name or password are not accepted")

    host = parts.hostname.lower()
    if ":" in host:  # an IPv6 address keeps its brackets in an origin
        host = f"[{host}]"
    origin = f"{scheme}://{host}"
    if port is not None and port != DEFAULT_PORTS[scheme]:
        origin += f":{port}"
    return text, origin


def _check_scope(scope: Scope) -> Scope:
    """Tidy a scope: blank values become None and type names become lower case."""
    root_selector = (scope.root_selector or "").strip() or None
    if root_selector and len(root_selector) > MAX_SELECTOR_LENGTH:
        raise InvalidInput(f"the container selector is longer than {MAX_SELECTOR_LENGTH} characters")
    include_types = None
    if scope.include_types is not None:
        include_types = [name.strip().lower() for name in scope.include_types if name and name.strip()] or None
    return Scope(root_selector=root_selector, include_types=include_types, include_hidden=scope.include_hidden)


def _check_goal(goal: str) -> str:
    goal = (goal or "").strip()
    if len(goal) > MAX_GOAL_LENGTH:
        raise InvalidInput(f"the testing goal is longer than {MAX_GOAL_LENGTH} characters")
    return goal


def _check_element_ids(inspection: Inspection, element_ids: list[str]) -> list[str]:
    """Element ids without repeats, in the order given. Ids the inspection never observed are refused."""
    unique_ids = list(dict.fromkeys(element_ids))
    known = {element.element_id for element in inspection.elements}
    unknown = [element_id for element_id in unique_ids if element_id not in known]
    if unknown:
        raise InvalidInput(f"inspection {inspection.inspection_id} has no element {', '.join(unknown)}")
    return unique_ids


def _new_inspection_id(store: Store) -> str:
    """"insp_" + UTC timestamp + "_" + 4 random hex characters, not used before."""
    while True:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        inspection_id = f"insp_{stamp}_{secrets.token_hex(2)}"
        if store.get_inspection(inspection_id) is None and not config.inspection_artifacts_dir(inspection_id).exists():
            return inspection_id


def _model_layer_failure(inspection_id: str, element_ids: list[str], goal: str, error: Exception) -> ModelCall:
    """A call record for the rare case where the model layer raised instead of returning a call."""
    settings = get_config()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return ModelCall(
        call_id=f"call_{stamp}_{secrets.token_hex(3)}",
        inspection_id=inspection_id,
        element_ids=element_ids,
        goal=goal,
        provider=str(settings.get("provider", "")),
        model=str(settings.get("model", "")),
        token_source="estimate",
        created_at=now_iso(),
        request_hash="",
        error=f"{MODEL_LAYER_FAILED}: {type(error).__name__}: {error}",
    )


# ------------------------------------------------------------------------- Phase 2 services
# The version history, test plan, test run and maintenance services live in their own modules
# and are re-exported here, so the web pages and the JSON API reach every service in one place. These
# imports stay at the very end: those modules reach this one only through importlib when a function
# runs, so importing them here cannot form a cycle.
from wta.history_services import list_versions  # noqa: E402, F401
from wta.history_services import get_version  # noqa: E402, F401
from wta.history_services import diff_versions  # noqa: E402, F401
from wta.history_services import restore_version  # noqa: E402, F401
from wta.history_services import timing_summary  # noqa: E402, F401
from wta.plan_services import propose_plan  # noqa: E402, F401
from wta.plan_services import revise_draft, confirm_blocked_submission  # noqa: E402, F401
from wta.plan_services import create_native_email_plan  # noqa: E402, F401
from wta.plan_services import get_plan  # noqa: E402, F401
from wta.plan_services import list_plans  # noqa: E402, F401
from wta.plan_services import edit_case  # noqa: E402, F401
from wta.plan_services import strike_case  # noqa: E402, F401
from wta.plan_services import answer_plan_question  # noqa: E402, F401
from wta.plan_services import approve_plan  # noqa: E402, F401
from wta.plan_services import revise_plan  # noqa: E402, F401
from wta.plan_services import plan_approval  # noqa: E402, F401
from wta.run_services import generate_code  # noqa: E402, F401
from wta.run_services import build_local_code  # noqa: E402, F401
from wta.run_services import get_code  # noqa: E402, F401
from wta.run_services import list_code  # noqa: E402, F401
from wta.run_services import edit_code  # noqa: E402, F401
from wta.run_services import check_code  # noqa: E402, F401
from wta.run_services import approve_run  # noqa: E402, F401
from wta.run_services import refuse_run  # noqa: E402, F401
from wta.run_services import start_run  # noqa: E402, F401
from wta.run_services import get_run_approval  # noqa: E402, F401
from wta.run_services import get_run  # noqa: E402, F401
from wta.run_services import list_runs  # noqa: E402, F401
from wta.run_services import list_results  # noqa: E402, F401
from wta.run_services import run_progress  # noqa: E402, F401
from wta.run_services import run_file  # noqa: E402, F401
from wta.run_services import give_feedback  # noqa: E402, F401
from wta.run_services import list_feedback  # noqa: E402, F401
from wta.run_services import recover_interrupted_runs  # noqa: E402, F401
from wta.run_services import wait_for_run  # noqa: E402, F401
from wta.maintenance_services import rescan_for_code  # noqa: E402, F401
from wta.maintenance_services import make_drift_report  # noqa: E402, F401
from wta.maintenance_services import get_drift_report  # noqa: E402, F401
from wta.maintenance_services import list_repair_proposals  # noqa: E402, F401
from wta.maintenance_services import list_repair_decisions  # noqa: E402, F401
from wta.maintenance_services import eligible_repair_candidates  # noqa: E402, F401
from wta.maintenance_services import propose_repair  # noqa: E402, F401
from wta.maintenance_services import decide_repair  # noqa: E402, F401
from wta.maintenance_services import mark_unrepairable  # noqa: E402, F401
from wta.maintenance_services import apply_repairs  # noqa: E402, F401
from wta.workbench import build_workbench  # noqa: E402, F401
