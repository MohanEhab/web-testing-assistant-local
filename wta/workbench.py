"""Read one run's frozen plan, code and observations for a local tester handoff."""
from __future__ import annotations

import importlib
import re
from collections import defaultdict
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

from wta.checks.extract import AssertionRecord, SpecTest, spec_tests
from wta.checks.intent import checks_exactly, weakening
from wta.models import CasePlan, CodeBundle, RunApproval, TestCase, TestResult, TestRun
from wta.plan_grounding import _TEXT_KINDS, _quotes_goal, requirement_sentences, text_citation_sources

HISTORY_LIMIT = 20
OPEN = {"queued", "running"}


def _core():
    return importlib.import_module("wta.services")


@dataclass(frozen=True)
class TraceRow:
    requirement: str
    status: str
    quote: str = ""
    case_id: str = ""
    path: str = ""
    line: int | None = None
    kind: str = ""


@dataclass(frozen=True)
class Observation:
    run_id: str
    outcome: str
    when: str


@dataclass(frozen=True)
class CaseHistory:
    case_id: str
    observations: list[Observation]
    label: str


def _execution_status(case_id: str, test: SpecTest, record: AssertionRecord,
                      run: TestRun, by_node: dict[str, TestResult]) -> str:
    if case_id not in run.case_ids:
        return "Outside run scope"
    result = by_node.get(f"{test.path}::{test.name}")
    if result is None:
        return "No result"
    if result.outcome == "passed":
        return "Case passed"
    if result.outcome == "failed" and result.spec_path == record.path and result.failing_line == record.line:
        return "Failure at assertion"
    return "Execution unconfirmed"


def trace_requirements(plan: CasePlan, bundle: CodeBundle, run: TestRun,
                       results: list[TestResult]) -> list[TraceRow]:
    """Match goal sentences to explicit requirement quotes, then to distinct exact assertions.

    A pass is evidence for the case. Only a recorded failure at the matching source line
    identifies an individual assertion at runtime. Uncited goal sentences stay visible.
    """
    sentences = requirement_sentences(plan.goal)
    tests = defaultdict(list)
    for test in spec_tests(bundle):
        tests[test.case_id].append(test)
    by_node = {r.nodeid: r for r in results}
    links = defaultdict(list)
    for case in plan.cases:
        if case.status != "active":
            continue
        candidates = tests[case.case_id]
        test = candidates[0] if len(candidates) == 1 else None
        remaining = list(test.assertions) if test else []
        for expected in case.expected_results:
            if expected.answer == "rejected":
                continue
            record = next((a for a in remaining if checks_exactly(a, expected) and not weakening(a)), None)
            if record:
                remaining.remove(record)
            if expected.basis != "observed" or expected.source != "requirement" or not expected.evidence.strip():
                continue
            status = "Ambiguous test mapping" if len(candidates) > 1 else "Missing exact assertion"
            if test and record:
                status = _execution_status(case.case_id, test, record, run, by_node)
            url = expected.expected if expected.kind == "url" else None
            matched = [i for i, sentence in enumerate(sentences)
                       if _quotes_goal(expected.evidence, sentence, url=url, site_url=run.target_origin)]
            for i in matched:
                evidence_status = status
                if len(matched) > 1:
                    evidence_status = "Ambiguous goal citation"
                elif expected.kind in _TEXT_KINDS and sentences[i] not in text_citation_sources(plan.goal, expected.expected):
                    evidence_status = "Expected text absent from cited sentence"
                links[i].append(TraceRow(sentences[i], evidence_status, expected.evidence, case.case_id, record.path if record else "",
                                         record.line if record else None, expected.kind))
    return [row for i, sentence in enumerate(sentences)
            for row in links.get(i, [TraceRow(sentence, "No linked assertion")])]


def _case_title(result: TestResult) -> str:
    return "Case " + result.case_id if re.fullmatch(r"c[0-9]{2}", result.case_id or "") else "Test case"


def _run_reference(run: TestRun) -> str:
    if re.fullmatch(r"run_[0-9]{8}T[0-9]{6}Z_[a-f0-9]{4}", run.run_id):
        return f"Local run evidence: /runs/{run.run_id}"
    return "Local evidence: open the selected run in the assistant."


def _reviewed_origin(url: str) -> str:
    """Even an explicitly expanded ticket need not carry URL credentials, query or fragment."""
    try:
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            return "Unavailable"
        host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
        return f"{parts.scheme}://{host}" + (f":{parts.port}" if parts.port is not None else "")
    except ValueError:
        return "Unavailable"


def ticket_text(run: TestRun, result: TestResult, case: TestCase | None, labels: dict[str, str], *,
                diagnostics: bool = False) -> str:
    """Use only typed states, numbers and generated identifiers in a default shareable draft."""
    lines = [f"{_case_title(result)} — {result.outcome}", f"Plan v{run.plan_version} • Code v{run.code_version}",
             f"Duration: {result.duration_ms} ms", _run_reference(run)]
    if diagnostics:
        lines.extend([f"Title: {case.name if case else result.nodeid}", f"Target: {_reviewed_origin(run.target_origin)}",
                      f"Plan {run.plan_id} v{run.plan_version} • Code {run.code_id} v{run.code_version}",
                      f"Test: {result.nodeid}"])
    lines.extend(["", "Steps from the approved plan"])
    if case:
        for number, step in enumerate(case.steps, 1):
            target = step.element_id if re.fullmatch(r"e[0-9]{3,}", step.element_id or "") else "reviewed target"
            if diagnostics and step.action == "goto":
                target = (step.value or "").split("?", 1)[0].split("#", 1)[0]
            label = labels.get(step.element_id, "") if diagnostics else ""
            lines.append(f"{number}. {step.action} {target}" + (f" ({label})" if label else ""))
    else:
        lines.append("Not recorded")
    location = result.spec_path if diagnostics else "approved spec"
    if result.failing_line is not None:
        location += f", line {result.failing_line}"
    if diagnostics:
        lines.extend(["", f"Expected (runner): {result.display_expected}",
                      f"Actual (runner): {result.display_actual}",
                      f"Runner message: {result.message or 'Not recorded'}"])
    lines.extend(["", f"Source: {location}",
                  f"Evidence files: {len(result.screenshot_paths)} screenshot(s), "
                  f"{'trace recorded' if result.trace_path else 'no trace recorded'}"])
    if diagnostics:
        for path in [*result.screenshot_paths, *([result.trace_path] if result.trace_path else [])]:
            lines.append(f"/ui/runs/{quote(run.run_id, safe='')}/files/{quote(path)}")
    lines.append("Review the recorded assertion and attachments before assigning a cause." if result.outcome == "failed"
                 else "Review the runner message and environment before classifying this as a product defect.")
    return "\n".join(lines)


def history_label(outcomes: list[str]) -> str:
    """Mixed pass/fail is a triage signal; errors alone provide no pass/fail comparison."""
    passes, failures = outcomes.count("passed"), outcomes.count("failed")
    if passes and failures:
        return "Mixed pass and fail"
    if passes >= 2:
        return "Repeated pass"
    if failures >= 2:
        return "Repeated failure"
    return "Insufficient evidence"


def _settings(run: TestRun, approval: RunApproval) -> tuple:
    return (run.code_id, run.code_version, run.inspection_id, run.plan_id, run.plan_version, run.target_origin,
            run.headed, tuple(run.case_ids), approval.content_hash, tuple(approval.spec_paths),
            frozenset(approval.feedback_case_ids))


def _history(run: TestRun, approval: RunApproval, bundle: CodeBundle, current_results: list[TestResult]) -> list[CaseHistory]:
    core = _core()
    available = core.get_store().recent_runs_for_code(run.code_id, HISTORY_LIMIT)
    tests = defaultdict(list)
    for test in spec_tests(bundle):
        if test.path in approval.spec_paths:
            tests[test.case_id].append(f"{test.path}::{test.name}")
    settings = _settings(run, approval)
    by_case = {cid: [] for cid in run.case_ids}
    # Always show the selected run, even when it has aged out of the indexed window.
    for trial in [run, *(r for r in available if r.run_id != run.run_id)]:
        if trial.status in OPEN:
            continue
        current = trial.run_id == run.run_id
        decision = approval if current else core.get_run_approval(trial.approval_id)
        if decision.decision != "approved" or _settings(trial, decision) != settings:
            continue
        results = current_results if current else core.list_results(trial.run_id)
        outcomes = {r.nodeid: r.outcome for r in results}
        for cid, rows in by_case.items():
            nodes = tests[cid]
            outcome = outcomes.get(nodes[0], "No result") if len(nodes) == 1 else "No result"
            rows.append(Observation(trial.run_id, outcome, trial.created_at))
    return [CaseHistory(cid, rows, history_label([row.outcome for row in rows])) for cid, rows in by_case.items()]


def build_workbench(run_id: str, *, diagnostics: bool = False) -> dict:
    """Read persisted evidence only. Opening or refreshing the page never executes a test."""
    core = _core()
    run = core.get_run(run_id)
    plan = core.get_plan(run.plan_id, run.plan_version)
    bundle = core.get_code(run.code_id, run.code_version)
    approval = core.get_run_approval(run.approval_id)
    inspection = core.get_inspection(run.inspection_id)
    labels = {e.element_id: e.label_text or e.accessible_name or e.tag for e in inspection.elements
              if e.name_source != "value"}
    results = core.list_results(run_id)
    cases = {c.case_id: c for c in plan.cases}
    tickets = [(r.nodeid if diagnostics else _case_title(r), ticket_text(run, r, cases.get(r.case_id), labels,
                                                                         diagnostics=diagnostics))
               for r in results if r.outcome != "passed"]
    if not tickets and run.status in {"timed_out", "failed"}:
        text = (f"Run {run.status}\nPlan v{run.plan_version} • Code v{run.code_version}"
                f"\nNo individual failed assertion was recorded.\n{_run_reference(run)}")
        if diagnostics and run.error:
            text += f"\nRunner message: {run.error}"
        tickets.append(("Run-level failure", text))
    return {"run": run, "approval": approval, "trace": trace_requirements(plan, bundle, run, results),
            "file_numbers": {f.path: i for i, f in enumerate(bundle.files, 1)}, "diagnostics": diagnostics,
            "tickets": tickets,
            "history": _history(run, approval, bundle, results), "history_limit": HISTORY_LIMIT,
            "finished": run.status not in OPEN}
