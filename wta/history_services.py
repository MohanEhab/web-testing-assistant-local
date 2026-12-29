"""The versioning and timing services: plan and code versions, their differences, restores, and the timing panel.

Every plan and code bundle is stored as numbered versions (`ArtifactVersion`); the store gives out the numbers inside
one write transaction, so two writers never share a number. A version is never changed: an edit, a revision, a repair
or a restore adds a new one. Restoring an old version copies its content into a new version with origin "restore",
so a run approval, which names a code version and its content hash, never carries over to the restored copy; the code
must be checked and approved again.

These functions are re-exported from `wta/services.py` and reach the core services only through `_core()`, because
importing `wta.services` here at module level would be an import cycle.
"""

from __future__ import annotations

import difflib
import importlib
from typing import Optional

from wta.codeshape import render_code_text, render_plan_text
from wta.models import ArtifactVersion, CasePlan, CodeBundle, ModelCall, TimingSummary, VersionDiff
from wta.protocols import InvalidInput, NotFound

__all__ = ["diff_versions", "get_version", "list_versions", "restore_version", "timing_summary"]

# A test run in one of these states has finished; only finished runs count towards the average run time.
FINISHED_RUN_STATUSES = ("done", "failed", "timed_out")


def _core():
    """The core services module, looked up when a function runs."""
    return importlib.import_module("wta.services")


def _quota():
    """The model layer's quota rules, which say whether a call was really sent."""
    # Lazy: importing wta.llm.quota runs the whole wta.llm package, which wta.services loads only when first needed.
    return importlib.import_module("wta.llm.quota")


def _check_version_number(version: object) -> None:
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise InvalidInput(f"version numbers are whole numbers from 1 (got {version!r})")


def _stored_version(subject_id: str, version: Optional[int]) -> ArtifactVersion:
    """One stored version, or the latest when version is None; NotFound when there is no such version.

    The caller has already checked the version number, so each public function checks it once.
    """
    found = _core().get_store().get_version(subject_id, version)
    if found is not None:
        return found
    if version is None:
        raise NotFound(f"no versions of {subject_id}")
    if _core().get_store().get_version(subject_id) is None:
        raise NotFound(f"no versions of {subject_id}")
    raise NotFound(f"{subject_id} has no version {version}")


def _rendered(version: ArtifactVersion) -> str:
    """The text a person reads for one version: the plan text or the code files, as codeshape renders them."""
    if version.kind == "plan":
        return render_plan_text(CasePlan.model_validate(version.content))
    return render_code_text(CodeBundle.model_validate(version.content))


def list_versions(subject_id) -> list[ArtifactVersion]:
    """Every version of one plan or code bundle, oldest first. NotFound for an unknown subject."""
    versions = _core().get_store().list_versions(subject_id)
    if not versions:
        raise NotFound(f"no versions of {subject_id}")
    return versions


def get_version(subject_id, version: Optional[int] = None) -> ArtifactVersion:
    """One version, or the latest when version is None. NotFound for an unknown subject or version."""
    if version is not None:
        _check_version_number(version)
    return _stored_version(subject_id, version)


def diff_versions(subject_id, from_version, to_version) -> VersionDiff:
    """The unified difference between the rendered text of two versions, with added and removed line counts.

    The two header lines name the versions. `added` and `removed` count the body's "+" and "-" lines only, so a
    content line that itself starts with "++" or "--" is still counted once.
    """
    _check_version_number(from_version)
    _check_version_number(to_version)
    old = _stored_version(subject_id, from_version)
    new = _stored_version(subject_id, to_version)
    lines = list(difflib.unified_diff(
        _rendered(old).splitlines(),
        _rendered(new).splitlines(),
        fromfile=f"{subject_id} v{from_version}",
        tofile=f"{subject_id} v{to_version}",
        lineterm="",
    ))
    body = lines[2:]
    return VersionDiff(
        subject_id=subject_id,
        from_version=from_version,
        to_version=to_version,
        unified="\n".join(lines) + "\n" if lines else "",
        added=sum(1 for line in body if line.startswith("+")),
        removed=sum(1 for line in body if line.startswith("-")),
    )


def restore_version(subject_id, version, note="") -> ArtifactVersion:
    """Store an old version's content as a new version (origin restore). Records an event.

    The new version keeps the old content, content hash and inspection, and names the version it came from in
    `restored_from`. A version whose content hash equals the latest version's is refused with InvalidInput, because
    restoring it would add a copy that changes nothing: that is the latest version itself, and any older version with
    the same content, such as the one the latest was restored from.
    """
    _check_version_number(version)
    if not isinstance(note, str):
        raise InvalidInput("the note must be text")
    old = _stored_version(subject_id, version)
    latest = _stored_version(subject_id, None)
    if old.content_hash == latest.content_hash:
        if old.version == latest.version:
            raise InvalidInput(f"version {version} of {subject_id} is already the latest version, so restoring it "
                               "would change nothing")
        raise InvalidInput(f"version {version} of {subject_id} has the same content as the latest version "
                           f"({latest.version}), so restoring it would change nothing")
    store = _core().get_store()
    restored = store.add_version(
        subject_id,
        old.kind,
        old.inspection_id,
        "restore",
        old.content,
        old.content_hash,
        note=note.strip() or f"Restored from version {version}.",
        restored_from=version,
        expected_parent=latest.version,
    )
    store.add_event(
        "version_restored",
        restored.inspection_id,
        {"subject_id": subject_id, "kind": restored.kind, "version": restored.version, "restored_from": version},
    )
    return restored


def _mean(values: list[float]) -> Optional[int]:
    return int(round(sum(values) / len(values))) if values else None


def _fresh(calls: list[ModelCall]) -> list[ModelCall]:
    was_sent = _quota().was_sent
    return [call for call in calls if was_sent(call)]


def timing_summary(inspection_id) -> TimingSummary:
    """Model calls, tokens and times for one inspection and for every inspection of the same page.

    A fresh call was really sent to the provider (the quota's `was_sent` rule); a reused call is a cached copy or a
    demo replay. The averages and the token counts cover fresh calls only, so reused answers never look free and
    fast. `estimated_calls` counts the fresh calls whose token counts are the app's estimate, not the provider's.
    """
    inspection = _core().get_inspection(inspection_id)
    store = _core().get_store()
    calls = store.list_calls(inspection_id)
    fresh = _fresh(calls)
    page_fresh = [call
                  for other_id in store.inspection_ids_for_url(inspection.url)
                  for call in _fresh(store.list_calls(other_id))]
    run_times = [run.browser_ms for run in store.list_runs(inspection_id=inspection_id)
                 if run.status in FINISHED_RUN_STATUSES and run.browser_ms is not None]
    return TimingSummary(
        inspection_id=inspection_id,
        page_url=inspection.url,
        fresh_calls=len(fresh),
        reused_calls=sum(1 for call in calls if call.cached or call.demo_replay),
        estimated_calls=sum(1 for call in fresh if call.token_source == "estimate"),
        model_ms_avg_session=_mean([call.latency_ms for call in fresh]),
        model_ms_avg_page=_mean([call.latency_ms for call in page_fresh]),
        prompt_tokens=sum(call.prompt_tokens or 0 for call in fresh),
        completion_tokens=sum(call.completion_tokens or 0 for call in fresh),
        thinking_tokens=sum(call.thinking_tokens or 0 for call in fresh),
        inspection_browser_ms=int(round(inspection.browser_ms)) if inspection.browser_ms is not None else None,
        test_run_ms_avg=_mean(run_times),
    )
