"""Keep the original feature alongside its first plan version and read recorded run outcomes."""

from __future__ import annotations

from wta import services
from wta.business_scenarios import FeaturePrivacy, compile_feature
from wta.codeshape import content_hash, render_plan_text
from wta.llm.privacy import is_password_field
from wta.models import ArtifactVersion, Inspection
from wta.plan_services import _id
from wta.protocols import InvalidInput, NotFound


def save_feature(source: str, inspection: Inspection) -> str:
    draft = compile_feature(source, inspection)
    plan = draft.plan
    store = services.get_store()
    plan.plan_id = _id("plan")
    while store.get_version(plan.plan_id) is not None:
        plan.plan_id = _id("plan")
    passwords = {e.element_id for e in inspection.elements if is_password_field(e)}
    contains_password_input = any(s.action == "fill" and s.element_id in passwords
                                  for case in plan.cases for s in case.steps)
    content = {**plan.model_dump(mode="json"), "feature_source": source, "feature_title": draft.title,
               "contains_password_input": contains_password_input}
    store.add_version(plan.plan_id, "plan", inspection.inspection_id, "tester_edit", content,
                      content_hash(render_plan_text(plan)), expected_parent=0)
    store.add_event("business_scenarios_saved", inspection.inspection_id, {"plan_id": plan.plan_id, "version": 1})
    return plan.plan_id


def original_feature(plan_id: str) -> ArtifactVersion:
    saved = services.get_version(plan_id, 1)
    if saved.kind != "plan" or "feature_source" not in saved.content:
        raise NotFound("This plan has no original business feature.")
    return saved


def _export_restriction(saved: ArtifactVersion) -> str:
    if saved.content.get("contains_password_input", True):
        return "A feature that enters a password stays in the local plan."
    inspection = services.get_inspection(saved.inspection_id)
    if FeaturePrivacy(inspection).restricts_source(saved.content["feature_source"]):
        return "This feature contains private or quarantined inspection data and stays in the local plan."
    return ""


def feature_download(plan_id: str) -> str:
    saved = original_feature(plan_id)
    if reason := _export_restriction(saved):
        raise InvalidInput(reason)
    return saved.content["feature_source"]


def scenario_history(inspection_id: str) -> list[dict]:
    """Match results by plan, version and case. Keep missing results visibly pending."""
    features = []
    runs = services.list_runs(inspection_id=inspection_id)
    for latest in services.list_plans(inspection_id):
        original = latest if latest.version == 1 else services.get_version(latest.subject_id, 1)
        if "feature_source" not in original.content:
            continue
        history = []
        for run in runs:
            if run.plan_id != latest.subject_id:
                continue
            names = {c.case_id: c.name for c in services.get_plan(run.plan_id, run.plan_version).cases}
            records = services.list_results(run.run_id)
            outcomes = [(cid, names[cid], [row for row in records if row.case_id == cid]) for cid in run.case_ids]
            history.append((run, outcomes))
        features.append({"original": original, "latest": latest, "runs": history,
                         "export_restriction": _export_restriction(original)})
    return features
