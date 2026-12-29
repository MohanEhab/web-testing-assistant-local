"""Generated test code and test runs: write the code for an approved plan, check it, let the tester edit
and approve it, run it in a browser and take the tester's feedback on each case
(protocols.RunServices).

Every function is re-exported from `wta/services.py`, so the web pages and the JSON API call them in
one place. This module reaches the core services only through `_core()`, because `wta.services`
imports this module at its end. The test runner is reached only through the `_run_tests` hook, which
the tests replace with a fake. Unknown ids raise `NotFound` and bad state or input raises
`InvalidInput`; every change records an event.


"""

from __future__ import annotations

import ast
import importlib
import logging
import os
import secrets
import sqlite3
import threading
from collections.abc import Callable
from datetime import datetime, timezone
from functools import partial
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import ModuleType
from typing import Literal, Optional

from pydantic import ValidationError

from wta import config
from wta.vendor.prompt_evidence_guard.policy import PolicyDecision, decide_action
from wta.checks.intent import check_intent
from wta.checks.prerun import check_bundle
from wta.codeshape import content_hash, render_code_text
from wta.form_feedback import selected_feedback
from wta.models import (
    ArtifactVersion,
    CaseFeedback,
    CodeBundle,
    CodeFile,
    CodegenAnswer,
    ModelCall,
    call_payload,
    CodeCheck,
    CheckIssue,
    CasePlan,
    CodegenResult,
    ProgressLine,
    RunApproval,
    TestResult,
    TestRun,
    TestRunJob,
    TestRunOutcome,
)


from wta.plan_grounding import start_state_note
from wta.protocols import CallHistory, InvalidInput, NotFound
from wta.recipient import CHANGED, reviewed_recipient

log = logging.getLogger(__name__)
_RETRY_RULES = frozenset({
    "syntax", "forbidden_import", "forbidden_call", "not_allowed_method", "not_allowed_kwarg",
    "unobserved_locator", "not_unique", "raw_locator_in_spec", "shape", "weakened", "secret", "unused_member",
})
_threads: dict[str, threading.Thread] = {}
_code_lock = threading.Lock()


def _core() -> ModuleType:
    """The core services (wta/services.py), imported when first needed to avoid an import cycle."""
    return importlib.import_module("wta.services")


def _run_tests(
    job: TestRunJob, bundle: CodeBundle, on_progress: Callable[[ProgressLine], None]
) -> TestRunOutcome:
    """Run the approved specs in a browser (wta/runner/test_runner.py), imported only when a run starts.
    The tests replace this hook with a fake."""
    return importlib.import_module("wta.runner.test_runner").run_tests(
        job, bundle, on_progress
    )


class _CorrectionHistory:
    """Skip exact answers rejected by checks in this generation, including on fallback."""

    def __init__(self, history: CallHistory, rejected: list[ModelCall]):
        self._history = history
        self._rejected = rejected

    def find_call_by_hash(self, request_hash: str) -> ModelCall | None:
        candidate = self._history.find_call_by_hash(request_hash)
        if candidate and any(call.request_hash == request_hash and call.payload == candidate.payload
                             for call in self._rejected):
            return None
        return candidate

    def __getattr__(self, name: str):
        # Preserve the real store's quota window, receipt persistence and optional capabilities.
        return getattr(self._history, name)


def _failed_generation(versions: list[ArtifactVersion], plan_version: int) -> list[ModelCall]:
    """A repeated click must not replay an entire earlier generation that failed checks."""
    if not versions:
        return []
    latest = versions[-1]
    if latest.origin != "model" or latest.content["plan_version"] != plan_version:
        return []
    store = _core().get_store()
    for event in store.list_events(latest.inspection_id):
        if (event.kind == "code_generated" and event.detail.get("code_id") == latest.subject_id
                and event.detail.get("version") == latest.version):
            ids = event.detail.get("call_ids", [])
            # A failed generation always exhausts its three checks. Re-evaluate
            # older, pre-upgrade drafts before deciding to exclude any answer.
            if len(ids) == 3 and not _check(CodeBundle.model_validate(latest.content), latest.version).ok:
                return [item for cid in ids if (item := store.get_call(cid)) is not None]
            break
    return []


def generate_code(plan_id: str, fresh: bool = False, *, expected_version: int | None = None) -> CodegenResult:
    """Ask the model for page objects and specs that implement the approved plan version, check them, and
    retry up to twice with the problems found. Stores the last bundle; `needs_tester` when it still fails."""
    from wta.llm.settings import effective_settings

    settings = effective_settings()
    recipient = (settings.provider_identity, settings.model)
    with reviewed_recipient(*recipient):
        return _generate_reviewed_code(plan_id, fresh, expected_version, recipient)


def _generate_reviewed_code(plan_id: str, fresh: bool, expected_version: int | None,
                            recipient: tuple[str, str]) -> CodegenResult:
    from wta.llm.settings import effective_settings

    core = _core()
    with _code_lock:
        approval = core.plan_approval(plan_id)
        if approval is None:
            raise InvalidInput("Approve the current plan before generating code.")
        if expected_version is not None and approval.version != expected_version:
            raise InvalidInput("Review the latest approved plan version before generating code.")
        plan = core.get_plan(plan_id, approval.version)
        if _uses_legacy_feature_message(plan):
            raise InvalidInput(_LEGACY_MESSAGE)
        inspection = core.get_inspection(plan.inspection_id)
        versions = list_code(plan_id)
        parent = versions[-1].version if versions else 0
        code_id = versions[-1].subject_id if versions else _id("code")
        if not versions:
            while core.get_store().get_version(code_id) is not None:
                code_id = _id("code")
    calls = []
    rejected: list[ModelCall] = []
    previous = None

    def current_decision():
        current = effective_settings()
        if (current.provider_identity, current.model) != recipient:
            return PolicyDecision(False, "recipient_changed")
        grants = frozenset({"model_submit"}) if os.environ.get("WTA_CODEGEN_DISCLOSURE", "on") == "on" else frozenset()
        return decide_action("reviewed_plan", "model_submit", allowed_actions=grants,
                             consent=core.plan_approval(plan_id) == approval)

    def retry_permitted(logical_attempt: int, transport_attempt: int) -> bool:
        try:
            decision = current_decision()
            allowed, reason = decision.allowed, decision.reason
        except Exception:
            allowed, reason = False, "approval_unavailable"
        core.get_store().add_event("codegen_disclosure", plan.inspection_id, {
            "plan_version": approval.version, "attempt": logical_attempt,
            "transport_attempt": transport_attempt, "decision": reason,
        })
        return allowed

    for attempt in range(3):
        decision = current_decision()
        core.get_store().add_event("codegen_disclosure", plan.inspection_id,
                                   {"plan_version": approval.version, "attempt": attempt + 1, "decision": decision.reason})
        if not decision.allowed:
            if decision.reason == "recipient_changed":
                raise InvalidInput(CHANGED)
            if decision.reason == "consent_required":
                raise InvalidInput("The plan changed before this model request. Review and approve it again.")
            raise InvalidInput("Code generation disclosure is disabled by the workstation policy.")
        if attempt == 0:
            rejected = _failed_generation(versions, approval.version)
        call = core._llm().generate_code_files(
            inspection,
            plan,
            code_id=code_id,
            previous_report=previous,
            retry_permitted=partial(retry_permitted, attempt + 1),
            attempt=attempt,
            history=_CorrectionHistory(core.get_store(), rejected + calls),
            fresh=fresh,
        )
        calls.append(call)
        answer = call_payload(call, CodegenAnswer)
        if answer is None:
            core.get_store().add_event(
                "codegen_failed",
                plan.inspection_id,
                {"plan_id": plan_id, "call_id": call.call_id},
            )
            return CodegenResult(
                code_id=None, version=None, calls=calls, check=None, needs_tester=False
            )
        bundle = CodeBundle(
            code_id=code_id,
            plan_id=plan_id,
            plan_version=approval.version,
            inspection_id=plan.inspection_id,
            files=importlib.import_module("wta.llm.codegen").resolve_code_files(
                inspection, plan, answer
            ),
        )
        check = _check(bundle, parent + 1)
        if check.ok:
            break
        # Only host-defined categories cross the model boundary on a retry.
        # Detailed source paths, case names and messages remain in the local report.
        rules = {i.rule if i.rule in _RETRY_RULES else "code_check" for i in check.prerun.issues}
        rules.update(f"intent_{i.problem}" for i in check.intent.issues)
        previous = "\n".join(sorted(rules))
    with _code_lock:
        if core.plan_approval(plan_id) != approval:
            raise InvalidInput(
                "The plan changed while code was generated. Review and approve it again."
            )
        current = list_code(plan_id)
        if current and (current[-1].subject_id != code_id or current[-1].version != parent):
            raise InvalidInput(
                "The code changed concurrently. Review the latest code."
            )
        # A cache hit still has an auditable receipt, but is not a new artifact.
        # Compare the whole bundle, including the approved plan and inspection.
        if current and all(call.cached for call in calls):
            latest = current[-1]
            if latest.content_hash == check.content_hash and latest.content == bundle.model_dump(mode="json"):
                core.get_store().add_event("code_generation_reused", inspection.inspection_id, {
                    "code_id": code_id, "version": parent, "approval_id": approval.approval_id,
                    "call_ids": [item.call_id for item in calls],
                    "local_only": all(item.provider_attempts == 0 and not item.demo_replay for item in calls),
                })
                return CodegenResult(
                    code_id=code_id, version=parent, calls=calls,
                    check=check.model_copy(update={"version": parent}), needs_tester=not check.ok,
                )
            if latest.origin != "model" and latest.content["plan_version"] == approval.version:
                raise InvalidInput(
                    "The cached files differ from your current code. Your changes are safe. "
                    f"Return to the plan and choose Review code, version {parent}."
                )
        saved = _save(
            bundle,
            parent,
            "model",
            "code_generated",
            call_id=calls[-1].call_id,
            event_details={"call_ids": [call.call_id for call in calls]},
        )
    return CodegenResult(
        code_id=code_id,
        version=saved.version,
        calls=calls,
        check=check,
        needs_tester=not check.ok,
    )


def build_local_code(plan_id: str, version: int, previous_code_version: int) -> ArtifactVersion:
    """Render the reviewed plan locally, with no model request, approval or browser launch."""
    from wta.llm import codegen, offline_codegen

    core = _core()
    with _code_lock:
        approval = core.plan_approval(plan_id)
        if not approval or approval.version != version:
            raise InvalidInput("Review and approve the latest plan before building local files.")
        plan = core.get_plan(plan_id, version)
        if _uses_legacy_feature_message(plan):
            raise InvalidInput(_LEGACY_MESSAGE)
        inspection = core.get_inspection(plan.inspection_id)
        versions = list_code(plan_id)
        latest = versions[-1] if versions else None
        if (latest.version if latest else 0) != previous_code_version:
            raise InvalidInput("The code changed. Review the most recent files before creating a new version.")
        code_id = latest.subject_id if latest else _id("code")
        try:
            data = codegen._request_data(inspection, plan)[0]
            answer = CodegenAnswer.model_validate(offline_codegen._render(data))
            bundle = CodeBundle(code_id=code_id, plan_id=plan_id, plan_version=version,
                                inspection_id=plan.inspection_id,
                                files=codegen.resolve_code_files(inspection, plan, answer))
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise InvalidInput("Local templates could not represent this plan. No files were saved. "
                               "Review the steps or use model generation.") from exc
        check = _check(bundle, previous_code_version + 1)
        if not check.ok:
            raise InvalidInput("The local files failed the code or intent checks. No files were saved. "
                               "Review the plan or use model generation.")
        if core.plan_approval(plan_id) != approval:
            raise InvalidInput("The plan changed. Review the current version before building files.")
        if (latest and latest.content == bundle.model_dump(mode="json") and any(
                event.kind == "code_built_locally" and event.detail.get("code_id") == code_id
                and event.detail.get("version") == latest.version
                for event in core.get_store().list_events(inspection.inspection_id))):
            return latest
        return _save(bundle, previous_code_version, "tester_edit", "code_built_locally",
                     note="Built from the approved plan using local templates. No model request.",
                     event_details={"approval_id": approval.approval_id, "plan_version": version})


def get_code(code_id: str, version: Optional[int] = None) -> CodeBundle:
    """One version of the generated code (the latest when `version` is None)."""
    return CodeBundle.model_validate(_version(code_id, version).content)


def list_code(plan_id: str) -> list[ArtifactVersion]:
    """Every stored version of the code written for this plan."""
    core = _core()
    core.get_plan(plan_id)
    store = core.get_store()
    for plan_version in store.list_versions(plan_id):
        for item in store.list_subjects(plan_version.inspection_id, "code"):
            if item.content["plan_id"] == plan_id:
                return store.list_versions(item.subject_id)
    return []


def edit_code(code_id: str, path: str, text: str, *, expected_version: int | None = None) -> CodeCheck:
    """Store the tester's new text for one file as a new code version, then check that version."""
    with _code_lock:
        saved = _version(code_id)
        if expected_version is not None and saved.version != expected_version:
            raise InvalidInput("Review the latest code version before saving your edit.")
        bundle = CodeBundle.model_validate(saved.content)
        for index, file in enumerate(bundle.files):
            if file.path == path:
                try:
                    bundle.files[index] = CodeFile(path=path, role=file.role, text=text)
                except ValidationError as error:
                    raise InvalidInput(str(error)) from error
                if bundle.files[index] == file:
                    return _check(bundle, saved.version)
                break
        else:
            raise InvalidInput("Edit a file already in this bundle.")
        version = _save(bundle, saved.version, "tester_edit", "code_edited", note=path)
    return _check(bundle, version.version)


def check_code(code_id: str, version: Optional[int] = None) -> CodeCheck:
    """The pre-run check and the intent check of one code version. Nothing is stored."""
    saved = _version(code_id, version)
    return _check(CodeBundle.model_validate(saved.content), saved.version)


def page_origin(url: str) -> str:
    """Reach the privacy helper lazily, as services owns lazy model imports."""
    return importlib.import_module("wta.llm.privacy").page_origin(url)


def _id(prefix: str) -> str:
    return (
        f"{prefix}_{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}_{secrets.token_hex(4 if prefix == 'code' else 2)}"
    )


def _version(code_id: str, version: Optional[int] = None) -> ArtifactVersion:
    saved = _core().get_version(code_id, version)
    if saved.kind != "code":
        raise NotFound(f"{code_id} does not identify code.")
    return saved


_LEGACY_MESSAGE = ("This business plan contains substring message checks. Edit each page_text expectation to "
                   "page_text_exact and approve the updated version, or author the feature again.")


def _uses_legacy_feature_message(plan: CasePlan) -> bool:
    if not any(result.kind == "page_text" for case in plan.cases if case.status == "active"
               for result in case.expected_results):
        return False
    original = _core().get_version(plan.plan_id, 1)
    return "feature_source" in original.content


def _check(bundle: CodeBundle, version: int) -> CodeCheck:
    from wta.email_plan_review import submission_scope_notes

    core = _core()
    plan = core.get_plan(bundle.plan_id, bundle.plan_version)
    inspection = core.get_inspection(bundle.inspection_id)
    prerun, intent = check_bundle(bundle, inspection, plan), check_intent(plan, bundle)
    if note := start_state_note(inspection, plan):
        prerun.issues.append(CheckIssue(rule="start_state", path="", line=0, message=note))
        prerun.ok = False
    if _uses_legacy_feature_message(plan):
        prerun.issues.append(CheckIssue(rule="legacy_business_message", path="", line=0, message=_LEGACY_MESSAGE))
        prerun.ok = False
    for note in submission_scope_notes(plan, inspection):
        prerun.issues.append(CheckIssue(rule="submission_scope", path="", line=0, message=note))
        prerun.ok = False
    return CodeCheck(
        code_id=bundle.code_id,
        version=version,
        content_hash=content_hash(render_code_text(bundle)),
        prerun=prerun,
        intent=intent,
        ok=prerun.ok and intent.ok,
    )


def _save(bundle, parent, origin, event, *, event_details=None, **kwargs):
    store = _core().get_store()
    version = store.add_version(
        bundle.code_id,
        "code",
        bundle.inspection_id,
        origin,
        bundle.model_dump(mode="json"),
        content_hash(render_code_text(bundle)),
        expected_parent=parent,
        **kwargs,
    )
    store.add_event(
        event,
        bundle.inspection_id,
        {
            "code_id": bundle.code_id,
            "version": version.version,
            **(event_details or {}),
        },
    )
    return version


def approve_run(
    code_id: str,
    version: int,
    target_origin: str,
    spec_paths: list[str],
    case_ids: Optional[list[str]] = None,
    headed: bool = True,
    *,
    feedback_case_ids: Optional[list[str]] = None,
) -> RunApproval:
    """Record the tester's approval to run these specs of one exact code version against one origin.
    InvalidInput when the version is not the latest, the check fails, the origin is not the inspected
    page's, or a case is unknown or struck."""
    saved = _version(code_id)
    if saved.version != version:
        raise InvalidInput("Review the latest code before approving a run.")
    bundle = CodeBundle.model_validate(saved.content)
    check = _check(bundle, version)
    if not check.ok:
        raise InvalidInput("Resolve the code check problems before approving a run.")
    core = _core()
    if target_origin != page_origin(core.get_inspection(bundle.inspection_id).url):
        raise InvalidInput("Run only against the inspected page origin.")
    plan = core.get_plan(bundle.plan_id, bundle.plan_version)
    active = [c.case_id for c in plan.cases if c.status == "active"]
    chosen = active if case_ids is None else case_ids
    if not chosen or len(set(chosen)) != len(chosen) or not set(chosen) <= set(active):
        raise InvalidInput("Select distinct active cases from the approved plan.")
    if (
        not spec_paths
        or len(set(spec_paths)) != len(spec_paths)
        or not set(spec_paths)
        <= {file.path for file in bundle.files if file.role == "spec"}
    ):
        raise InvalidInput("Select distinct spec paths from this code version.")
    _node_ids(bundle, spec_paths, chosen)
    selected_feedback(plan, chosen, feedback_case_ids or [])
    approval = RunApproval(
        approval_id=_id("approval"),
        code_id=code_id,
        code_version=version,
        content_hash=check.content_hash,
        decision="approved",
        target_origin=target_origin,
        spec_paths=spec_paths,
        case_ids=chosen,
        feedback_case_ids=feedback_case_ids or [],
        headed=headed,
        decided_at=core.now_iso(),
    )
    _record_decision(approval, bundle.inspection_id)
    return approval


def _node_ids(bundle, spec_paths, case_ids):
    nodes = []
    found = set()
    for file in bundle.files:
        if file.path not in spec_paths:
            continue
        for node in ast.parse(file.text).body:
            if not isinstance(node, ast.FunctionDef):
                continue
            case = node.name.split("_")[1] if node.name.startswith("test_") else None
            if case in case_ids:
                nodes.append(f"{file.path}::{node.name}")
                found.add(case)
    if found != set(case_ids):
        raise InvalidInput("The selected specs must contain every selected case.")
    return nodes


def _record_decision(approval, inspection_id):
    store = _core().get_store()
    store.add_run_approval(approval)
    store.add_event(
        f"run_{approval.decision}",
        inspection_id,
        {
            "approval_id": approval.approval_id,
            "code_id": approval.code_id,
            "version": approval.code_version,
        },
    )


def refuse_run(code_id: str, version: int, reason: str) -> RunApproval:
    """Record that the tester refused to run this code version, with the reason. Nothing is started."""
    saved = _version(code_id, version)
    approval = RunApproval(
        approval_id=_id("approval"),
        code_id=code_id,
        code_version=version,
        content_hash=saved.content_hash,
        decision="refused",
        reason=reason,
        decided_at=_core().now_iso(),
    )
    _record_decision(approval, saved.inspection_id)
    return approval


def start_run(approval_id: str) -> str:
    """Start the approved run in a background thread and return its run_id at once."""
    core = _core()
    store = core.get_store()
    approval = store.get_run_approval(approval_id)
    if approval is None:
        raise NotFound(f"No run approval with ID {approval_id}.")
    if approval.decision != "approved":
        raise InvalidInput("This run was not approved.")
    if any(
        run.approval_id == approval_id
        for run in store.list_runs(code_id=approval.code_id)
    ):
        raise InvalidInput(
            "This approval was already used. Approve the rerun separately."
        )
    if _version(approval.code_id).version != approval.code_version:
        raise InvalidInput("Review and approve the latest code before starting a run.")
    bundle = get_code(approval.code_id, approval.code_version)
    check = _check(bundle, approval.code_version)
    if check.content_hash != approval.content_hash:
        raise InvalidInput("The code no longer matches the approval.")
    if not check.ok:
        raise InvalidInput("The approved code no longer passes its checks.")
    if approval.target_origin != page_origin(
        core.get_inspection(bundle.inspection_id).url
    ):
        raise InvalidInput("The approved origin is not the inspection origin.")
    nodes = _node_ids(bundle, approval.spec_paths, approval.case_ids)
    form_feedback = {}
    plan = core.get_plan(bundle.plan_id, bundle.plan_version)
    checks = selected_feedback(plan, approval.case_ids, approval.feedback_case_ids)
    if checks:
        from wta.runner.test_runner import case_id_from

        form_feedback = {node: checks[cid] for node in nodes if (cid := case_id_from(node)) in checks}
        if len(form_feedback) != len(checks):
            raise InvalidInput("Each form feedback check must match exactly one test.")
    run = TestRun(
        run_id=_id("run"),
        approval_id=approval_id,
        code_id=bundle.code_id,
        code_version=approval.code_version,
        plan_id=bundle.plan_id,
        plan_version=bundle.plan_version,
        inspection_id=bundle.inspection_id,
        target_origin=approval.target_origin,
        headed=approval.headed,
        case_ids=approval.case_ids,
        status="queued",
        created_at=core.now_iso(),
    )
    job = TestRunJob(
        run_id=run.run_id,
        run_dir=str(config.run_dir(run.run_id)),
        base_url=run.target_origin,
        approved_origin=run.target_origin,
        node_ids=nodes,
        form_feedback=form_feedback,
        headed=run.headed,
        timeout_s=min(600, 60 + 45 * len(nodes)),
    )
    try:
        store.insert_run(run)
    except sqlite3.IntegrityError as error:
        raise InvalidInput(
            "This approval was already used. Approve the rerun separately."
        ) from error
    store.add_event(
        "run_queued",
        run.inspection_id,
        {"run_id": run.run_id, "approval_id": approval_id},
    )
    thread = threading.Thread(
        target=_background, args=(run, job, bundle, store), daemon=True
    )
    _threads[run.run_id] = thread
    thread.start()
    return run.run_id


def _background(run, job, bundle, store):
    """Share the inspection browser slot and store a terminal outcome even when the runner raises."""
    from wta.email_plan_review import submission_scope_notes

    core = _core()

    def progress(line):
        try:
            store.add_run_progress(run.run_id, line)
        except Exception:
            log.exception("Could not store run progress for %s", run.run_id)

    try:
        if not core._browser_slot.acquire(blocking=False):
            progress(
                ProgressLine(
                    step="queued",
                    message="Waiting for the previous browser to close",
                    at=core.now_iso(),
                )
            )
            core._browser_slot.acquire()
        try:
            # A queued job must pass the same scope check at dispatch, before any browser work.
            notes = submission_scope_notes(core.get_plan(bundle.plan_id, bundle.plan_version),
                                           core.get_inspection(bundle.inspection_id))
            if notes:
                result = TestRunOutcome(status="failed", results=[], browser_ms=0,
                                        error="Review the test plan before running. " + " ".join(notes))
            else:
                run.status, run.started_at = "running", core.now_iso()
                store.update_run(run)
                store.add_event("run_started", run.inspection_id, {"run_id": run.run_id})
                result = _run_tests(job, bundle, progress)
            results = [
                r.model_copy(update={"run_id": run.run_id}) for r in result.results
            ]
            store.add_results(results)
            run.status, run.browser_ms, run.error = (
                result.status,
                result.browser_ms,
                result.error,
            )
            run.passed = sum(r.outcome == "passed" for r in results)
            run.failed = sum(r.outcome == "failed" for r in results)
            run.errors = sum(r.outcome == "error" for r in results)
        finally:
            core._browser_slot.release()
    except Exception as error:
        log.exception("The test runner raised for %s", run.run_id)
        run.status = "failed"
        run.error = (
            f"the browser runner stopped with an error: {type(error).__name__}: {error}"
        )
    try:
        run.finished_at = core.now_iso()
        log_file = config.run_dir(run.run_id) / "worker.log"
        if log_file.is_file():
            run.log_path = f"runs/{run.run_id}/worker.log"
        store.update_run(run)
        store.add_event(
            "run_finished",
            run.inspection_id,
            {"run_id": run.run_id, "status": run.status},
        )
    except Exception:
        log.exception("Could not store the run result for %s", run.run_id)


def get_run_approval(approval_id: str) -> RunApproval:
    """One recorded run approval or refusal; NotFound for an unknown ID."""
    approval = _core().get_store().get_run_approval(approval_id)
    if approval is None:
        raise NotFound(f"No run approval with ID {approval_id}.")
    return approval


def get_run(run_id: str) -> TestRun:
    """One test run."""
    run = _core().get_store().get_run(run_id)
    if run is None:
        raise NotFound(f"No run with ID {run_id}.")
    return run


def list_runs(
    code_id: Optional[str] = None, inspection_id: Optional[str] = None
) -> list[TestRun]:
    """Test runs, newest first; only those of one code or one inspection when it is given."""
    return _core().get_store().list_runs(code_id=code_id, inspection_id=inspection_id)


def list_results(run_id: str) -> list[TestResult]:
    """The result of each test in a run."""
    get_run(run_id)
    return _core().get_store().list_results(run_id)


def run_progress(run_id: str) -> list[ProgressLine]:
    """The run's progress lines so far, oldest first."""
    get_run(run_id)
    return _core().get_store().list_run_progress(run_id)


def run_file(run_id: str, relative: str) -> Path:
    """The absolute path of a recorded screenshot, trace or run log. NotFound otherwise."""
    run = get_run(run_id)
    path = PurePosixPath(relative.replace("\\", "/"))
    if (
        not path.parts
        or PureWindowsPath(relative).anchor
        or path.is_absolute()
        or ".." in path.parts
    ):
        raise NotFound("No such run file.")
    if path.parts[0] != "runs":
        path = PurePosixPath("runs", run_id) / path
    recorded = path.as_posix()
    suffix = path.suffix
    if path.parts[:2] != ("runs", run_id):
        raise NotFound("No such run file.")
    if suffix == ".log":
        allowed = recorded == run.log_path
    elif suffix == ".png":
        allowed = any(recorded in result.screenshot_paths for result in list_results(run_id))
    elif suffix == ".zip":
        allowed = any(recorded == result.trace_path for result in list_results(run_id))
    else:
        allowed = False
    if not allowed:
        raise NotFound("No such run file.")
    resolved = config.resolve_data_path(recorded)
    # The recorded path must not resolve through a link to a different file,
    # even another file within the same data folder.
    folder = config.data_dir().resolve() / "runs" / run_id
    if (
        resolved is None
        or not resolved.is_relative_to(folder)
        or resolved != folder.joinpath(*path.parts[2:])
        or not resolved.is_file()
    ):
        raise NotFound("No such run file.")
    return resolved


def give_feedback(
    run_id: str, case_id: str, verdict: Literal["accept", "revise"], note: str = ""
) -> CaseFeedback:
    """Store the tester's verdict on one case after a run: accept it, or revise it with a note."""
    run = get_run(run_id)
    if run.status in ("queued", "running") or case_id not in run.case_ids:
        raise InvalidInput("Give feedback on a case of a finished run.")
    if verdict not in ("accept", "revise") or (
        verdict == "revise" and not note.strip()
    ):
        raise InvalidInput("Choose accept, or revise with a note.")
    core = _core()
    feedback = CaseFeedback(
        feedback_id=_id("feedback"),
        run_id=run_id,
        case_id=case_id,
        verdict=verdict,
        note=note,
        created_at=core.now_iso(),
    )
    store = core.get_store()
    store.add_feedback(feedback)
    store.add_event(
        "case_feedback",
        run.inspection_id,
        {"run_id": run_id, "case_id": case_id, "verdict": verdict},
    )
    return feedback


def list_feedback(run_id: str) -> list[CaseFeedback]:
    """The tester's verdicts on the cases of one run."""
    get_run(run_id)
    return _core().get_store().list_feedback(run_id)


def recover_interrupted_runs() -> list[str]:
    """Mark runs left queued or running by a stopped app as failed, and return their run_ids. The app's
    start-up calls this."""
    core = _core()
    store = core.get_store()
    marked = []
    for run_id in store.open_run_ids():
        thread = _threads.get(run_id)
        if thread is not None and thread.is_alive():
            continue
        run = get_run(run_id)
        run.status = "failed"
        run.error = "the app stopped while this run was in progress"
        run.finished_at = core.now_iso()
        store.update_run(run)
        store.add_event("run_recovered", run.inspection_id, {"run_id": run_id})
        marked.append(run_id)
    return marked


def wait_for_run(run_id: str, timeout_s: float) -> bool:
    """Wait for a run's background thread, as `wait_for_inspection` does; True when it finished in time.
    A helper for tests and scripts."""
    thread = _threads.get(run_id)
    if thread is None:
        return True
    thread.join(timeout_s)
    return not thread.is_alive()
