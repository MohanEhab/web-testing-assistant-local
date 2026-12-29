"""Propose, version and approve collaborative test plans grounded in an inspection."""

from __future__ import annotations

import importlib
import json
import re
import secrets
import threading
from datetime import datetime, timezone
from types import ModuleType
from typing import Literal, Optional

from wta.codeshape import blocked_submit_field, content_hash, count_bindings, marker_question_case, render_plan_text
from wta.clarification_review import scope_unknown_answers
from wta.goal_actions import action_elements
from wta.goal_outcomes import TITLE_EDIT, display_literal_spans, title_literals
from wta.models import (
    ArtifactVersion,
    CasePlan,
    CasePlanAnswer,
    CasePlanRevisionAnswer,
    ExpectedResult,
    Inspection,
    ModelCall,
    PlanApproval,
    PlanGrounding,
    PlanResult,
    TestCase,
    call_payload,
    plan_question_applies,
)
from wta.plan_grounding import (
    approval_blockers, case_notes, cite_requested_visibility, ground_plan, mask_struck_starts, preserves_draft, reground_case,
    reviewable_proposal, start_state_note, strengthen_explicit_messages, text_citation_sources,
)
from wta.protocols import InvalidInput, NotFound
from wta.recipient import reviewed_recipient

# Keep short read/modify/write operations together. A model request never holds this lock.
_plan_lock = threading.Lock()


def _core() -> ModuleType:
    """Import core services only when needed to avoid the services re-export cycle."""
    return importlib.import_module("wta.services")


def _id(prefix: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{prefix}_{stamp}_{secrets.token_hex(2)}"


def _version(plan_id: str, version: Optional[int] = None) -> ArtifactVersion:
    saved = _core().get_version(plan_id, version)
    if saved.kind != "plan":
        raise NotFound(f"{plan_id} does not identify a plan")
    return saved


def _load_plan(saved: ArtifactVersion) -> CasePlan:
    plan = CasePlan.model_validate(saved.content)
    store = _core().get_store()
    original = saved if saved.version == 1 else store.get_version(saved.subject_id, 1)
    if original and original.call_id and original.inspection_id == plan.inspection_id:
        call = store.get_call(original.call_id)
        if call and call.purpose == "case_plan" and call.inspection_id == plan.inspection_id and call.element_ids:
            plan._proposal_element_ids = tuple(call.element_ids)
    return plan


def _current(plan_id: str, expected_version: int | None = None) -> tuple[CasePlan, int]:
    saved = _version(plan_id)
    if expected_version is not None and saved.version != expected_version:
        raise InvalidInput("Review the latest plan version before saving your decision.")
    return _load_plan(saved), saved.version


def _save(plan: CasePlan, origin: str, event: str, *, parent: int, call_id=None, note="", **details) -> ArtifactVersion:
    store = _core().get_store()
    version = store.add_version(
        plan.plan_id,
        "plan",
        plan.inspection_id,
        origin,
        plan.model_dump(mode="json"),
        content_hash(render_plan_text(plan)),
        call_id=call_id,
        note=note,
        expected_parent=parent,
    )
    store.add_event(event, plan.inspection_id, {"plan_id": plan.plan_id, "version": version.version, **details})
    return version


def _ground(plan: CasePlan, inspection: Inspection, selected_ids: list[str]) -> PlanGrounding:
    grounding = ground_plan(plan, inspection, selected_ids, from_model=True)
    for case in plan.cases:
        case.grounding_notes = case_notes(grounding, case.case_id)
    return grounding


def _record_failed_proposal(call: ModelCall) -> None:
    _core().get_store().add_event(
        "plan_call_failed", call.inspection_id, {"call_id": call.call_id, "reason": call.refusal_reason or call.error}
    )


def _unusable(call: ModelCall) -> PlanResult:
    _record_failed_proposal(call)
    return PlanResult(call=call, plan_id=None, version=None, grounding=None)


def _prepare_draft(call, answer, inspection, selected):
    """Apply identical local checks to the first draft and any reviewer correction."""
    from wta.native_email_scope import complete_native_email_examples
    from wta.email_plan_review import complete_submission_examples

    plan = CasePlan(plan_id="", inspection_id=inspection.inspection_id, goal=call.goal,
                    cases=answer.cases, clarifying_questions=answer.clarifying_questions)
    plan._proposal_element_ids = tuple(call.element_ids)
    strengthened = strengthen_explicit_messages(plan)
    visibility = cite_requested_visibility(plan, inspection, selected)
    grounding = _ground(plan, inspection, selected)
    added = 0
    if grounding.valid:
        added = complete_native_email_examples(plan, inspection, selected) or complete_submission_examples(plan, inspection)
        if added:
            grounding = _ground(plan, inspection, selected)
    return plan, grounding, strengthened, visibility, added


def propose_plan(inspection_id: str, fresh: bool = False, *, followup: tuple[str, int] | None = None) -> PlanResult:
    """Generate cases for the session's selected elements and save a grounded first version."""
    core = _core()
    inspection = core.get_inspection(inspection_id)
    session = core.get_session(inspection_id)
    if inspection.status != "done":
        raise InvalidInput("Finish the inspection before proposing test cases.")
    if note := start_state_note(inspection):
        raise InvalidInput(note)
    if not session.selected_element_ids:
        raise InvalidInput("Select at least one element for the plan.")
    if not session.goal.strip():
        raise InvalidInput("Enter a testing goal for the plan.")
    store = core.get_store()
    lineage = {}
    if followup is not None:
        source_id, source_version = followup
        draft, _ = _current(source_id, source_version)
        original = _version(source_id, 1)
        source = store.get_call(original.call_id) if original.call_id else None
        if (not fresh or original.inspection_id != inspection_id or draft.inspection_id != inspection_id
                or not source or source.inspection_id != inspection_id or not plan_question_applies(source, session)
                or not approval_blockers(draft, inspection)):
            raise InvalidInput("Review the current draft, goal and controls before requesting a follow-up.")
        lineage = {"from_plan": source_id, "from_version": source_version}
    planner = core._llm().propose_case_plan
    model_session = scope_unknown_answers(session, store.get_call)
    call = planner(inspection, model_session, history=store, fresh=fresh)
    answer = call_payload(call, CasePlanAnswer)
    retried = answer is None
    if answer is None and call.error and call.raw_text and not call.cached:
        # A malformed provider reply can be transient. Reuse the original request once, with no reply text
        # or diagnostics fed back into the model. Quota and availability refusals have no reply to repair.
        _record_failed_proposal(call)
        if core.get_session(inspection_id) != session:
            raise InvalidInput("The goal, selected controls or answers changed. Propose from the current inspection.")
        call = planner(inspection, model_session, history=store, fresh=True)
        answer = call_payload(call, CasePlanAnswer)
    if answer is None:
        return _unusable(call)
    selected = session.selected_element_ids
    plan, grounding, strengthened, visibility_citations, added = _prepare_draft(call, answer, inspection, selected)
    review_note = ""
    # One follow-up budget shared with malformed answers. Do not ask a model to
    # settle open questions or approve an assumption on the tester's behalf.
    if (not retried and call.provider != "offline" and not added
            and reviewable_proposal(plan, inspection, grounding)):
        if core.get_session(inspection_id) != session:
            raise InvalidInput("The goal, selected controls or answers changed. Propose from the current inspection.")
        with reviewed_recipient(call.provider, call.model):
            review = planner(inspection, model_session, history=store, fresh=not call.cached, review=plan,
                             replay_error=call.error if call.demo_replay else None)
        candidate = call_payload(review, CasePlanAnswer)
        accepted = False
        if candidate is not None:
            corrected = _prepare_draft(review, candidate, inspection, selected)
            if (preserves_draft(plan, corrected[0]) and corrected[1].valid
                    and not approval_blockers(corrected[0], inspection)):
                accepted = True
                plan, grounding, strengthened, visibility_citations, added = corrected
        store.add_event("proposal_review", inspection_id, {
            "draft_call_id": call.call_id, "review_call_id": review.call_id, "accepted": accepted,
        })
        if accepted:
            call = review
            review_note = "The model reviewer corrected the draft. Check the revised expectations before approval."
        else:
            review_note = "No safe correction was available. The original draft is saved. Review the items below."
    with _plan_lock:
        if core.get_session(inspection_id) != session:
            raise InvalidInput("The goal, selected controls or answers changed. Propose from the current inspection.")
        if followup is not None:
            _current(*followup)  # Do not attribute a response to a draft edited while the model was working.
        if not answer.cases and answer.clarifying_questions:
            for saved in store.list_subjects(inspection_id, "plan"):
                if (saved.content.get("cases") or saved.content.get("goal") != call.goal
                        or saved.content.get("clarifying_questions") != answer.clarifying_questions):
                    continue
                source = store.get_call(saved.call_id) if saved.call_id else None
                if source and source.request_hash == call.request_hash and source.element_ids == call.element_ids:
                    previous = _load_plan(saved)
                    return PlanResult(call=call, plan_id=saved.subject_id, version=saved.version,
                                      grounding=_ground(previous, inspection, session.selected_element_ids))
        plan_id = _id("plan")
        while core.get_store().get_version(plan_id) is not None:
            plan_id = _id("plan")
        plan.plan_id = plan_id
        if call.cached and not fresh and plan.cases:
            for saved in reversed(store.list_subjects(inspection_id, "plan")):
                if saved.version != 1 or saved.origin != "model" or not saved.call_id:
                    continue
                original = store.get_call(saved.call_id)
                if (original and original.request_hash == call.request_hash
                        and original.element_ids == call.element_ids
                        and saved.content == plan.model_copy(update={"plan_id": saved.subject_id}).model_dump(mode="json")):
                    return PlanResult(call=call, plan_id=saved.subject_id, version=1, grounding=grounding)
        note = (f"The app added {added} standard email examples to the model's draft for your review." if added else "")
        version = _save(plan, "model", "plan_proposed", parent=0, call_id=call.call_id,
                        note=review_note or note, strengthened_exact_messages=strengthened, added_email_examples=added,
                        visibility_citations=visibility_citations, **lineage)
    return PlanResult(call=call, plan_id=plan_id, version=version.version, grounding=grounding)


def create_native_email_plan(inspection_id: str, call_id: str, reviewed_goal: str) -> ArtifactVersion:
    """Save a reviewed field-only choice as an editable draft without another model call."""
    from wta.native_email_scope import native_email_choice, native_email_draft

    core = _core()
    store = core.get_store()
    with _plan_lock:
        inspection = core.get_inspection(inspection_id)
        session = core.get_session(inspection_id)
        if reviewed_goal == session.goal and len(session.selected_element_ids) == 1:
            for event in core.list_events(inspection_id):
                if event.kind == "plan_proposed" and event.detail.get("source_call_id") == call_id:
                    existing = _version(event.detail["plan_id"])
                    previous = CasePlan.model_validate(existing.content)
                    ids = {s.element_id for c in previous.cases for s in c.steps if s.element_id}
                    if existing.version == 1 and previous.goal == reviewed_goal and ids == set(session.selected_element_ids):
                        return existing
                    raise InvalidInput("The saved field-only draft was changed. Review the current inspection.")
        scoped = scope_unknown_answers(session, store.get_call)
        choice = native_email_choice(inspection, scoped, store.get_call(call_id))
        if inspection.status != "done" or not choice or not choice.samples or choice.goal != reviewed_goal:
            raise InvalidInput("Return to the inspection and review the current email field and examples.")
        plan = native_email_draft(_id("plan"), inspection, choice)
        _ground(plan, inspection, [choice.element_id])
        blockers = approval_blockers(plan, inspection)
        if blockers:
            raise InvalidInput(" ".join(blockers))
        # A suggestion on the inspection page can also start a field-only plan.
        # Link only a unique, unchanged model draft bound to this exact source call.
        sources = [item for item in store.list_subjects(inspection_id, "plan")
                   if item.version == 1 and item.origin == "model" and item.call_id == call_id]
        lineage = {"from_plan": sources[0].subject_id, "from_version": 1} if len(sources) == 1 else {}
        core.update_session(inspection_id, goal=choice.goal, selected_element_ids=[choice.element_id],
                            goal_unclear=False, expected_session=session)
        return _save(plan, "tester_edit", "plan_proposed", parent=0, source_call_id=call_id, **lineage,
                     note="Created locally from your field-only choice. No sign-in or submission is tested.")


def get_plan(plan_id: str, version: Optional[int] = None) -> CasePlan:
    """Read a historical or current plan version."""
    return _load_plan(_version(plan_id, version))


def list_plans(inspection_id: str) -> list[ArtifactVersion]:
    """List the latest versions for plans associated with the inspection."""
    core = _core()
    core.get_inspection(inspection_id)
    return core.get_store().list_subjects(inspection_id, "plan")


def _case(plan: CasePlan, case_id: str) -> TestCase:
    for case in plan.cases:
        if case.case_id == case_id:
            return case
    raise NotFound(f"Plan {plan.plan_id} has no case {case_id}.")


def _replace_case(plan: CasePlan, case: TestCase) -> None:
    for index, old in enumerate(plan.cases):
        if old.case_id == case.case_id:
            plan.cases[index] = case
            return
    plan.cases.append(case)


def _unique_assumptions(case: TestCase) -> dict[str, ExpectedResult | None]:
    """Index each assumption by its complete claim and question. Duplicates have no unique match."""
    matches: dict[str, ExpectedResult | None] = {}
    for result in case.expected_results:
        if result.basis == "assumption":
            key = result.model_dump_json(exclude={"answer"})
            matches[key] = None if key in matches else result
    return matches


def _restore_decisions(case: TestCase, previous: TestCase | None) -> None:
    """Keep only the tester's saved decision for the same assumption about the same actions and intent."""
    for result in case.expected_results:
        result.answer = None
    if previous is None or case.steps != previous.steps or case.intent != previous.intent:
        return
    saved = _unique_assumptions(previous)
    for key, result in _unique_assumptions(case).items():
        prior = saved.get(key)
        if result is not None and prior is not None:
            result.answer = prior.answer


def edit_case(plan_id: str, case: TestCase, *, expected_version: int | None = None) -> ArtifactVersion:
    """Replace or append the tester's case and recheck it against all observed elements."""
    with _plan_lock:
        plan, parent = _current(plan_id, expected_version)
        previous = next((old for old in plan.cases if old.case_id == case.case_id), None)
        case = case.model_copy(deep=True)
        _restore_decisions(case, previous)
        edited = reground_case(case, _core().get_inspection(plan.inspection_id), goal=plan.goal, previous=previous)
        if edited == previous:
            return _version(plan_id, parent)
        _replace_case(plan, edited)
        return _save(plan, "tester_edit", "case_edited", parent=parent, case_id=case.case_id)


def strike_case(plan_id: str, case_id: str, reason: str, *,
                expected_version: int | None = None) -> ArtifactVersion:
    """Keep the removed case and the tester's reason in a new plan version."""
    if not reason.strip():
        raise InvalidInput("Give a reason for striking this case.")
    with _plan_lock:
        plan, parent = _current(plan_id, expected_version)
        case = _case(plan, case_id)
        if case.status == "struck" and case.struck_reason == reason.strip():
            return _version(plan_id, parent)
        case.status, case.struck_reason, case.grounding_notes = "struck", reason.strip(), []
        return _save(plan, "tester_edit", "case_struck", parent=parent, case_id=case_id, note=reason.strip())


def answer_plan_question(
    plan_id: str, case_id: str, result_index: int, answer: Literal["confirmed", "rejected"], *,
    expected_version: int | None = None,
) -> ArtifactVersion:
    """Answer the question for an assumed result while retaining any model-selection issues."""
    with _plan_lock:
        plan, parent = _current(plan_id, expected_version)
        case = _case(plan, case_id)
        if not 0 <= result_index < len(case.expected_results):
            raise InvalidInput(f"Case {case_id} has no expected result at index {result_index}.")
        result = case.expected_results[result_index]
        if result.basis != "assumption" or answer not in ("confirmed", "rejected"):
            raise InvalidInput("Confirm or reject an assumed expected result.")
        if result.answer == answer:
            return _version(plan_id, parent)
        inspection = _core().get_inspection(plan.inspection_id)
        result.answer = answer
        answered = reground_case(case, inspection, goal=plan.goal, previous=case)
        _replace_case(plan, answered)
        if (answer == "confirmed" and result.kind == "count" and result.expected == "0"
                and result.element_id in count_bindings(plan, inspection)
                and marker_question_case(plan) == case_id):
            # This exact question is answered by the reviewed marker. Keep all other
            # questions and the original model response untouched.
            plan.clarifying_questions = []
        return _save(
            plan,
            "tester_edit",
            "plan_question_answered",
            parent=parent,
            case_id=case_id,
            result_index=result_index,
            answer=answer,
        )


def approve_plan(plan_id: str, version: int) -> PlanApproval:
    """Approve a specific current version after checking all its active cases."""
    with _plan_lock:
        saved = _version(plan_id)
        if saved.version != version:
            raise InvalidInput(f"Review the latest plan version ({saved.version}) before approving.")
        core = _core()
        plan = _load_plan(saved)
        blockers = approval_blockers(plan, core.get_inspection(plan.inspection_id))
        if blockers:
            raise InvalidInput(" ".join(blockers))
        approval = PlanApproval(
            approval_id=_id("approval"),
            plan_id=plan_id,
            version=version,
            content_hash=saved.content_hash,
            approved_at=core.now_iso(),
            basis="tester",
        )
        core.get_store().add_plan_approval(approval)
        core.get_store().add_event(
            "plan_approved",
            saved.inspection_id,
            {"plan_id": plan_id, "version": version, "approval_id": approval.approval_id},
        )
        return approval


_ONE_EXACT_MESSAGE = re.compile(r'expect[ \t]+exactly[ \t]+"[^"\r\n]+"[.!]?', re.I)
_MESSAGE_CORRECTION = re.compile(r'the expected message was wrong\.[ \t]+(' + _ONE_EXACT_MESSAGE.pattern + r')', re.I)
_CORRECTION = re.compile(r'correction[.:][ \t]+replace my earlier message\.[ \t]+(.+)', re.I)


def _effective_feedback(lines: list[str]) -> str:
    """Resolve one explicit same-case correction without altering the tester's saved notes."""
    if len(lines) == 2 and _ONE_EXACT_MESSAGE.fullmatch(lines[0].strip()):
        correction = _CORRECTION.fullmatch(lines[1].strip())
        if correction and _ONE_EXACT_MESSAGE.fullmatch(correction[1]):
            return correction[1]
    return "\n".join(lines)


def _pending_notes(store, run_id, case_ids):
    pending = {}
    for feedback in store.list_feedback(run_id):
        if feedback.verdict == "accept":
            pending.pop(feedback.case_id, None)
        elif feedback.case_id in case_ids:
            # A retry can save the same instruction twice. Keep both receipts in history.
            notes = pending.setdefault(feedback.case_id, [])
            if not notes or notes[-1] != feedback.note:
                notes.append(feedback.note)
    return {cid: _effective_feedback(lines) for cid, lines in pending.items()}


_EXACT_FEEDBACK = re.compile(
    r'(?:approved [^:\n".!?]+ change:\s*)?expect\s+(?:exactly\s+)?"([^"\n]+)"'
    r'(?:\s+after\s+([^"\n.!?]+))?[.!]?'
    r'(?:\s+keep\s+[^"\n.!?]+\s+unchanged[.!]?)?', re.I,
)
_FULL_MESSAGE_FEEDBACK = re.compile(
    r'(?:check|verify|expect)[ \t]+(?:the[ \t]+)?(?:full|complete|exact)[ \t]+(?:error[ \t]+)?message'
    r'(?::[ \t]*|[ \t]+)"([^"\r\n]+)"(?:[ \t]+after[ \t]+(?:(?:clicking|pressing)[ \t]+)?([^"\r\n.!?]+))?[.!]?',
    re.I,
)


def _revised_message_citation(goal: str, old: ExpectedResult, new: str) -> tuple[str, str] | None:
    """Replace the one citable occurrence of the displayed message."""
    literal, replacement = f'"{old.expected}"', f'"{new}"'
    sources = text_citation_sources(goal, old.expected)
    if goal.count(literal) == 1:
        if len(sources) == 1 and literal in sources[0]:
            return goal.replace(literal, replacement, 1), sources[0].replace(literal, replacement, 1)
        return None
    if old.kind != "page_text_exact" or any(literal not in sentence for sentence in sources):
        return None
    matches = [(sentence, start, end) for sentence in sources
               for start, end in display_literal_spans(sentence, old.expected)]
    if len(matches) != 1:
        return None
    sentence, start, end = matches[0]
    if goal.count(sentence) != 1:
        return None
    offset = goal.index(sentence)
    return (goal[:offset + start] + replacement + goal[offset + end:],
            sentence[:start] + replacement + sentence[end:])


def _message_case_label(label: str, old: str, new: str, fallback: str, limit: int) -> str:
    label = label.replace(old, new) if old and old in label else fallback
    return label if len(label) <= limit else label[:limit - 1].rstrip() + "…"


def _revise_title(plan: CasePlan, case: TestCase, new: str) -> bool:
    """Replace just the cited title. Identical input literals and navigation stay untouched."""
    previous = _case(plan, case.case_id)
    titles = [(i, r) for i, r in enumerate(previous.expected_results) if r.kind == "title"]
    if len(titles) != 1 or not new.strip():
        return False
    slot, old = titles[0]
    if old.source != "requirement" or old.basis != "observed" or old.expected == new:
        return False
    sources = [(sentence, match) for sentence in text_citation_sources(plan.goal, old.expected)
               for match in title_literals(sentence) if match[1] == old.expected]
    if len(sources) != 1:
        return False
    sentence, match = sources[0]
    if plan.goal.count(sentence) != 1 or any(
        r.kind == "title" and r.expected == old.expected for other in plan.cases
        if other.status == "active" and other.case_id != case.case_id for r in other.expected_results
    ):
        return False
    expected = previous.model_copy(deep=True)
    expected.expected_results[slot].expected = new
    if _behavior(case) != _behavior(expected) or case.status != previous.status:
        raise InvalidInput("The proposed edit changes more than the requested browser title. Review the case.")
    replacement = sentence[:match.start(1)] + new + sentence[match.end(1):]
    plan.goal = plan.goal.replace(sentence, replacement, 1)
    # A URL and title can cite one complete sentence. Keep both citations current.
    for i, result in enumerate(expected.expected_results):
        if i == slot or result.evidence == sentence:
            result.evidence = replacement
    case.expected_results = expected.expected_results
    case.name = previous.name
    case.intent = previous.intent.replace(sentence, replacement)
    return True


def _revise_exact_requirement(plan: CasePlan, case: TestCase, note: str, inspection: Inspection) -> bool:
    """Version a uniquely scoped, explicitly quoted replacement, never adopt a model-authored goal."""
    note = note.strip()
    if title := TITLE_EDIT.fullmatch(note):
        return _revise_title(plan, case, title[1])
    # Accept only a complete correction followed by one exact directive. Never search
    # arbitrary feedback for quoted text or change the tester's saved note.
    if correction := _MESSAGE_CORRECTION.fullmatch(note):
        note = correction[1]
    full = _FULL_MESSAGE_FEEDBACK.fullmatch(note)
    directive = full or _EXACT_FEEDBACK.fullmatch(note)
    if not directive:
        return False
    previous = _case(plan, case.case_id)
    new = directive[1]
    if full:
        # A fuller message may extend one existing substring check. The quoted message must
        # come from this case's tester feedback, never from the proposed evidence or summary.
        choices = [r for r in previous.expected_results if r.kind in ("page_text", "page_text_exact")
                   and new.startswith(r.expected + " ")]
    elif (len(previous.expected_results) == 1 and previous.expected_results[0].kind == "page_text"
          and re.match(r'^expect\s+"', note, re.I)):
        # A plain replacement keeps the original match mode. The checks below
        # require an unchanged action and one uniquely cited tester requirement.
        choices = previous.expected_results
    else:
        choices = [r for r in previous.expected_results if r.kind == "page_text_exact"]
    if len(choices) != 1:
        return False
    old = choices[0]
    if old.expected == new or old.basis != "observed" or old.source != "requirement":
        return False
    if directive[2]:
        steps = previous.steps[-1:] if full else previous.steps
        acted = {step.element_id for step in steps if step.action == "click"}
        if not any(e.element_id in acted and (e.accessible_name or "").casefold() == directive[2].strip().casefold()
                   for e in inspection.elements):
            return False
    # A different active check may still depend on the original requirement.
    literal = f'"{old.expected}"'
    index = previous.expected_results.index(old)
    if any(
        literal in result.evidence or result.expected == old.expected
        for other in plan.cases if other.status == "active"
        for slot, result in enumerate(other.expected_results) if other.case_id != case.case_id or slot != index
    ):
        return False
    revised_citation = _revised_message_citation(plan.goal, old, new)
    if revised_citation is None:
        return False
    if any(display_literal_spans(sentence, new) for sentence in text_citation_sources(plan.goal, new)):
        return False  # Existing requirements continue through ordinary revision grounding.
    # Only the one requested assertion may change. Preserve the actions, target and every
    # other assertion. Reject omissions or silently added checks.
    def signatures(results):
        return [(r.kind, r.element_id, r.expected) for r in results]

    wanted = signatures(previous.expected_results)
    wanted[index] = (old.kind, old.element_id, new)
    proposed = signatures(case.expected_results)
    # The tester explicitly asked for the complete message. Accept a page substring or exact
    # proposal for that one slot, then enforce the stronger whole-message check below.
    if full and index < len(proposed) and proposed[index][0] in ("page_text", "page_text_exact"):
        proposed[index] = (old.kind, *proposed[index][1:])
    if case.steps != previous.steps or proposed != wanted or case.status != previous.status:
        raise InvalidInput(f"No plan changes were saved. The revision for {case.case_id} changes more than the "
                           "explicit expected message. Review the note or edit the case.")
    plan.goal, evidence = revised_citation
    kind = "page_text_exact" if full else old.kind
    # Recover trusted metadata from the approved case and the new literal from tester feedback.
    if kind == "page_text_exact":
        preview = " ".join(new.split())
        old_label = "" if any(step.value == old.expected for step in previous.steps) else old.expected
        case.name = _message_case_label(previous.name, old_label, new, f'Check the revised exact message "{preview}"', 100)
        case.intent = _message_case_label(previous.intent, old_label, new, f'Verify the exact message "{preview}"', 240)
    else:
        case.name = previous.name.replace(old.expected, new)
        case.intent = previous.intent.replace(old.expected, new)
    case.expected_results = [r.model_copy(deep=True) for r in previous.expected_results]
    case.expected_results[index] = old.model_copy(update={
        "expected": new, "kind": kind, "evidence": evidence,
    })
    return True


def _behavior(case):
    return ([(s.action, s.element_id, s.value) for s in case.steps],
            {(r.kind, r.element_id, r.expected) for r in case.expected_results})


def _revision_conflict(previous, proposed, inspection, notes):
    """Review the combined draft without changing decisions or resolving assumptions for the tester."""
    if approval_blockers(previous, inspection):
        return ""
    active = [c for c in proposed.cases if c.status == "active"]
    old = {c.case_id: _behavior(c) for c in previous.cases}
    for index, case in enumerate(active):
        for other in active[:index]:
            if old[case.case_id] == old[other.case_id] or _behavior(case) != _behavior(other):
                continue
            # An explicit replacement message can intentionally align two existing cases.
            affected = [c for c in (case, other) if c.case_id in notes and old[c.case_id] != _behavior(c)]
            if any(old[c.case_id][0] != _behavior(c)[0] or not _EXACT_FEEDBACK.fullmatch(notes[c.case_id])
                   for c in affected):
                return f"{case.case_id} and {other.case_id} would repeat the same steps and checks."
    from wta.email_plan_review import RepeatedFormat

    # A user can resolve a question, but it must not hide a missing check or action.
    # This disposable copy never reaches the UI, the store, or an approval.
    preview = proposed.model_copy(deep=True)
    for index, item in enumerate(preview.cases):
        pending = False
        for result in item.expected_results:
            if result.basis == "assumption" and result.answer is None:
                result.answer = "confirmed"
                pending = True
        if pending:
            # Use the same validation as answer_plan_question. A previously stored
            # "not confirmed yet" note would otherwise block the question itself.
            preview.cases[index] = reground_case(item, inspection, goal=preview.goal, previous=item)
    issues = approval_blockers(preview, inspection)
    for note in issues:
        if isinstance(note, RepeatedFormat):
            return note
    if issues:
        return "The proposed changes would remove a required check or example from this plan."
    return ""


def confirm_blocked_submission(plan_id: str, version: int) -> ArtifactVersion:
    """Record a reviewed browser-blocking requirement, without inferring it from a question."""
    from wta.submission_repair import reviewed_block_plan

    with _plan_lock:
        plan, _ = _current(plan_id, version)
        core = _core()
        session = core.get_session(plan.inspection_id)
        candidate = reviewed_block_plan(plan, core.get_inspection(plan.inspection_id), session.selected_element_ids)
        if not candidate:
            raise InvalidInput("Review the latest plan and selected controls before confirming this check.")
        return _save(candidate, "tester_edit", "submission_confirmed", parent=version,
                     note="Confirmed native browser rejection during the submit click.")


def revise_draft(plan_id: str, version: int, target: str, instructions: str) -> ArtifactVersion:
    """Apply a tester-directed change before a run. A model cannot approve or strike a case."""
    from wta.case_count import requested_case_count
    from wta.llm.case_plan import restore_revision_observations
    from wta.llm.offline_revision import mismatched_explicit_edits

    instructions = instructions.strip()
    if not instructions or len(instructions) > 2000:
        raise InvalidInput("Describe the change in 1 to 2,000 characters.")
    plan, _ = _current(plan_id, version)
    core = _core()
    inspection = core.get_inspection(plan.inspection_id)
    if note := start_state_note(inspection, plan):
        raise InvalidInput(note)
    session = core.get_session(plan.inspection_id)
    selected = session.selected_element_ids
    active = {c.case_id: c for c in plan.cases if c.status == "active"}
    if not active or (target != "all" and target not in active):
        raise InvalidInput("Choose an active case or all active cases.")
    if target == "all" and (count := requested_case_count(instructions)) and count != len(active):
        raise InvalidInput(
            f"These edits keep the {len(active)} existing active cases. "
            "To change the total, use the fresh proposal option if the saved goal already asks for "
            f"{count} cases. Otherwise choose Revise the whole plan and save the new total."
        )
    store = core.get_store()
    source = _version(plan_id, 1)
    original = store.get_call(source.call_id) if source.call_id else None
    if (not selected or (original and not plan_question_applies(original, session))
            or (not original and session.goal.strip() != source.content["goal"].strip())):
        raise InvalidInput("The goal or selected controls changed. Review the current inspection before asking for edits.")
    ids = list(active) if target == "all" else [target]
    notes = {cid: instructions for cid in ids}
    draft = plan.model_copy(deep=True)
    draft.goal += f"\n\nChange request ({target})\n{instructions}"
    # Only the active cases in scope are sent. A struck case or another case's inputs
    # must not be disclosed merely because the tester requested one small change.
    projected = draft.model_copy(update={"cases": [c for c in draft.cases if c.case_id in notes]})
    call = core._llm().revise_case_plan(inspection, projected, notes, selected_ids=selected, history=store, fresh=True)
    answer = call_payload(call, CasePlanRevisionAnswer)
    if answer is None:
        _record_failed_proposal(call)
        raise InvalidInput("The model returned no usable edit. Check Usage and limits, then retry or edit the case manually.")
    received = {c.case_id: c for c in answer.revised_cases}
    if set(received) != set(ids):
        raise InvalidInput("The model did not return the requested cases. Try one case at a time and specify the step and expected result.")
    for cid, case in received.items():
        restore_revision_observations(case, active[cid], inspection, selected, draft.goal)
        _restore_decisions(case, active[cid])
    if len(received) == 1:
        # Replace a uniquely named old requirement before grounding the edit.
        # Keeping both quoted literals can make two contradictory checks mandatory.
        correction = plan.model_copy(deep=True)
        if _revise_exact_requirement(correction, received[ids[0]], instructions, inspection):
            draft.goal = correction.goal
    if mismatched_explicit_edits(active, received, notes, action_elements(inspection.elements, selected), draft.goal):
        raise InvalidInput("The proposed changes did not match the specific edit you requested. Try a more precise instruction.")
    grounding = _ground(draft.model_copy(update={"cases": list(received.values())}), inspection, selected)
    if grounding.unknown_ids or grounding.unselected_ids or grounding.not_unique:
        raise InvalidInput("The model used a missing, unselected or ambiguous control. Specify a selected control by ID.")
    changed = []
    for cid, case in received.items():
        previous = active[cid]
        # Cosmetic rewrites and dropping a saved answer are not executable edits.
        # A genuinely corrected source can unblock a previously invalid check.
        if (_behavior(previous) == _behavior(case)
                and not (set(previous.grounding_notes) - set(case.grounding_notes))
                and not (any(r.answer == "rejected" for r in previous.expected_results)
                         and previous.expected_results != case.expected_results)
                and not (blocked_submit_field(case, draft.goal) and not blocked_submit_field(previous, plan.goal))):
            continue
        _replace_case(draft, case)
        changed.append(cid)
    if not changed:
        raise InvalidInput("The model returned the same steps and checks. Tell it which action or expected result to change.")
    if conflict := _revision_conflict(plan, draft, inspection, notes):
        raise InvalidInput(conflict)
    with _plan_lock:
        _current(plan_id, version)
        if core.get_session(plan.inspection_id) != session:
            raise InvalidInput("Your goal, controls or answers changed during the request. Review them before trying again.")
        return _save(draft, "model", "draft_revised", parent=version, call_id=call.call_id,
                     note=f"AI edit for {', '.join(changed)}. Review the changes before approval.", changed=changed)


def revise_plan(plan_id: str, run_id: str, fresh: bool = False) -> PlanResult:
    """Revise only active cases with a current revise verdict on this plan's run."""
    # Keep importing wta.services independent of the model layer until a model call.
    from wta.llm.case_plan import restore_revision_observations
    from wta.llm.offline_revision import mismatched_explicit_edits

    core = _core()
    store = core.get_store()
    plan, parent = _current(plan_id)
    run = store.get_run(run_id)
    if run is None:
        raise NotFound(f"No run with ID {run_id}.")
    if run.plan_id != plan_id:
        raise InvalidInput("Choose a run for this plan.")
    notes = _pending_notes(store, run_id, run.case_ids)
    if not notes:
        raise InvalidInput("Mark an active case from this run for revision first.")
    tested = get_plan(plan_id, run.plan_version) if run.plan_version != parent else plan
    before = {c.case_id: c for c in tested.cases if c.status == "active"}
    now = {c.case_id: c for c in plan.cases if c.status == "active"}
    changed = [cid for cid in notes if cid not in now or cid not in before or now[cid] != before[cid]
               or run.inspection_id != plan.inspection_id or run.inspection_id != tested.inspection_id]
    if changed:
        raise InvalidInput(f"Case {', '.join(changed)} changed since this run of plan version {run.plan_version}. "
                           f"Review version {parent}, run the current cases and leave feedback on that run. "
                           "The original feedback remains with the tested version.")
    inspection = core.get_inspection(plan.inspection_id)
    if note := start_state_note(inspection, plan):
        raise InvalidInput(note)
    selected = core.get_session(plan.inspection_id).selected_element_ids
    request_key = content_hash(json.dumps([run_id, plan_id, parent, selected, notes], sort_keys=True))
    if not fresh:
        for event in store.list_events(plan.inspection_id):
            if event.kind == "plan_revision_unchanged" and event.detail.get("request_key") == request_key:
                previous_call = store.get_call(event.detail["call_id"])
                if previous_call is not None:
                    return PlanResult(call=previous_call, plan_id=plan_id, version=parent, grounding=None,
                                      notice=event.detail["notice"])
    call = core._llm().revise_case_plan(inspection, mask_struck_starts(plan), notes,
                                        selected_ids=selected, history=store, fresh=fresh)
    answer = call_payload(call, CasePlanRevisionAnswer)
    if answer is None:
        return _unusable(call)
    received = {c.case_id for c in answer.revised_cases}
    revised = [c for c in answer.revised_cases if c.case_id in notes]
    for case in revised:
        previous = _case(plan, case.case_id)
        restore_revision_observations(case, previous, inspection, selected, plan.goal)
        _restore_decisions(case, previous)
    if revised:
        mismatches = mismatched_explicit_edits(now, {c.case_id: c for c in revised}, notes,
                                               action_elements(inspection.elements, selected), plan.goal)
        if mismatches:
            raise InvalidInput(f"No plan changes were saved. The proposed steps or expectations for "
                               f"{', '.join(mismatches)} differ from the explicit feedback. Review the notes or edit the case.")
    omitted = set(notes) - received
    if revised and omitted:
        raise InvalidInput(f"No plan changes were saved. The revision omitted {', '.join(sorted(omitted))}. "
                           "Review each pending note or edit its case directly.")
    previous_plan = plan.model_copy(deep=True)
    changed_requirements = [case.case_id for case in revised
                            if _revise_exact_requirement(plan, case, notes[case.case_id], inspection)]
    grounding = _ground(plan.model_copy(update={"cases": revised}), inspection, selected)
    updated = [case for case in revised if case != _case(plan, case.case_id)]
    messages = [f"Updated the explicit requirement in the goal for {cid} from your feedback."
                for cid in changed_requirements]
    if received - notes.keys():
        messages.append("Ignored unrequested cases: " + ", ".join(sorted(received - notes.keys())) + ".")
    for case in updated:
        _replace_case(plan, case)
    conflict = _revision_conflict(previous_plan, plan, inspection, notes) if updated else ""
    with _plan_lock:
        if _version(plan_id).version != parent:
            raise InvalidInput("The plan changed during revision. Review its latest version and try again.")
        if notes != _pending_notes(store, run_id, run.case_ids) or selected != core.get_session(plan.inspection_id).selected_element_ids:
            raise InvalidInput("The feedback or selected controls changed during revision. Review the latest notes and try again.")
        if not updated or conflict:
            why = "The response did not include a requested case." if received else answer.summary
            notice = ("The requested cases already match the proposed revision. No new version was saved." if revised
                      else f"No plan changes were saved. {why} Edit {', '.join(notes)}, or choose Looks right "
                           "to clear its pending notes before sending replacement feedback.")
            if conflict:
                notice = (f"No new version was saved. {conflict} Your feedback is saved. "
                          "Edit the case on the existing plan or return to feedback to clarify your request.")
            store.add_event("plan_revision_unchanged", plan.inspection_id, {
                "run_id": run_id, "plan_id": plan_id, "version": parent, "request_key": request_key,
                "call_id": call.call_id, "notice": notice})
            return PlanResult(call=call, plan_id=plan_id, version=parent, grounding=grounding, notice=notice)
        for case in updated:
            previous = _case(previous_plan, case.case_id)
            fields = [label for field, label in (("name", "name"), ("intent", "intent"), ("steps", "steps"),
                      ("expected_results", "expected results"), ("grounding_notes", "grounding")) if
                      getattr(previous, field) != getattr(case, field)]
            if "steps" in fields and "name" not in fields:
                messages.append(f"{case.case_id} kept its old title. Check that it describes the revised steps.")
            messages.append(f"Updated {case.case_id}: {', '.join(fields)}.")
        version = _save(
            plan,
            "feedback_revision",
            "plan_revised",
            parent=parent,
            call_id=call.call_id,
            note=" ".join(messages),
            run_id=run_id,
        )
    return PlanResult(call=call, plan_id=plan_id, version=version.version, grounding=grounding)


def plan_approval(plan_id: str) -> Optional[PlanApproval]:
    """An exact latest approval stays current while its plan satisfies the current grounding rules."""
    saved = _version(plan_id)
    approval = _core().get_store().latest_plan_approval(plan_id)
    if approval and approval.version == saved.version and approval.content_hash == saved.content_hash:
        plan = _load_plan(saved)
        if not approval_blockers(plan, _core().get_inspection(plan.inspection_id)):
            return approval
    return None
