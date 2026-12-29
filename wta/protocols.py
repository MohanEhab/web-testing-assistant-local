"""Interfaces between the parts of the app.

Each Protocol states exactly which functions one part offers to the others, so the parts can be built
and tested apart with small fakes and then joined without changes.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal, Optional, Protocol

from wta.models import (
    ArtifactVersion,
    CaseFeedback,
    CasePlan,
    CodeBundle,
    CodeCheck,
    CodegenResult,
    DriftReport,
    Event,
    Inspection,
    InspectionComparison,
    InspectionSummary,
    ModelCall,
    PlanApproval,
    PlanResult,
    ProgressLine,
    RepairApplyResult,
    RepairCandidate,
    RepairDecision,
    RepairProposal,
    RunApproval,
    Scope,
    TestCase,
    TesterSession,
    TestResult,
    TestRun,
    TimingSummary,
    UsageSummary,
    VersionDiff,
)


class NotFound(KeyError):
    """An inspection, call or file id that does not exist. The API and the UI turn it into a 404."""


class InvalidInput(ValueError):
    """A request the tester can fix, for example a URL that is not http or https. Becomes a 422."""


class CallHistory(Protocol):
    """Model call history. The running inspection store also supplies get_remote_screen_grant for remote screening.

    A history adapter without that lookup cannot authorize disclosure.
    """

    def find_call_by_hash(self, request_hash: str) -> Optional[ModelCall]:
        """The newest stored call with this request hash that has a response, or None."""
        ...

    def calls_since(self, since_iso: str) -> list[ModelCall]:
        """Every stored call created at or after this ISO 8601 UTC time, oldest first."""
        ...

    def save_call(self, call: ModelCall) -> None:
        """Store a call (fresh, reused, replayed or refused). Never overwrites an existing call_id."""
        ...


class Services(Protocol):
    """What the web pages may call. They are implemented as the module-level
    functions of `wta/services.py`, with exactly these names and arguments. The JSON API in
    `wta/api/` calls the same functions, so the pages and the API always agree."""

    def get_config(self) -> dict:
        """Provider, model, whether a key is configured (bool), headed default, demo mode. Never a key."""
        ...

    def start_inspection(
        self,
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
        """Validate the URL (http or https only, else InvalidInput), store a running inspection,
        start the runner in a background thread and return the new inspection_id at once.
        `classifier_mode` (off, advisory or quarantine, else InvalidInput) overrides the injection
        guard's configured mode."""
        ...

    def finish_live_map(self, inspection_id: str) -> None:
        """Finish an active live map from the main application's progress page."""
        ...

    def get_progress(self, inspection_id: str) -> list[ProgressLine]:
        """Progress lines so far, oldest first. NotFound for an unknown id."""
        ...

    def list_inspections(self) -> list[InspectionSummary]:
        """Newest first."""
        ...

    def get_inspection(self, inspection_id: str) -> Inspection:
        """NotFound for an unknown id."""
        ...

    def screenshot_file(self, inspection_id: str) -> Path:
        """Absolute path of the full-page screenshot. NotFound if there is none."""
        ...

    def get_session(self, inspection_id: str) -> TesterSession:
        """The tester's goal, selection and assumption answers; an empty session if none yet."""
        ...

    def update_session(
        self,
        inspection_id: str,
        goal: Optional[str] = None,
        selected_element_ids: Optional[list[str]] = None,
        goal_unclear: Optional[bool] = None,
        *, expected_session: TesterSession | None = None,
    ) -> TesterSession:
        """Change only the fields given. Unknown element ids raise InvalidInput. Records an event."""
        ...

    def answer_clarification(
        self,
        inspection_id: str,
        call_id: str,
        index: int,
        answer: str,
    ) -> TesterSession:
        """Store the tester's typed answer to one of the model's clarifying questions.
        An unknown call or index, or an empty answer, raises InvalidInput. A second answer to the same
        question replaces the first. Records an event."""
        ...

    def answer_assumption(
        self,
        inspection_id: str,
        call_id: str,
        index: int,
        answer: Literal["confirmed", "rejected"],
    ) -> TesterSession:
        """Store the tester's one-click answer to one model assumption. Records an event."""
        ...

    def suggest(
        self,
        inspection_id: str,
        element_ids: list[str],
        goal: str,
        fresh: bool = False,
    ) -> ModelCall:
        """Ask the model about the selected elements. An empty element_ids list means every element
        in the inspection's scope, as long as the prompt stays under max_input_tokens.
        Always returns a ModelCall: a refused, failed or replayed call carries refusal_reason or error
        instead of raising. Records an event."""
        ...

    def list_model_calls(self, inspection_id: Optional[str] = None) -> list[ModelCall]:
        """Newest first; all calls when inspection_id is None."""
        ...

    def usage_summary(self) -> UsageSummary:
        """The free-quota and timing meter."""
        ...

    def compare(self, base_inspection_id: str, other_inspection_id: str) -> InspectionComparison:
        """The rescan preview. Records an event."""
        ...

    def list_events(self, inspection_id: Optional[str] = None) -> list[Event]:
        """The audit trail of tester actions, newest first."""
        ...

    def export_inspection(
        self, inspection_id: str, shape: Literal["native", "design"] = "native"
    ) -> dict:
        """native: the Inspection as JSON. design: the design's page-record shape."""
        ...




class HistoryServices(Protocol):
    """Versions of plans and code, their differences, restores and the timing summary (`wta/history_services.py`)."""

    def list_versions(self, subject_id) -> list[ArtifactVersion]:
        """Every version of one plan or code bundle, oldest first. NotFound for an unknown subject."""
        ...

    def get_version(self, subject_id, version: Optional[int] = None) -> ArtifactVersion:
        """One version, or the latest when version is None. NotFound for an unknown subject or version."""
        ...

    def diff_versions(self, subject_id, from_version, to_version) -> VersionDiff:
        """The unified difference between the rendered text of two versions, with added and removed line counts."""
        ...

    def restore_version(self, subject_id, version, note="") -> ArtifactVersion:
        """Store an old version's content as a new version (origin restore). Records an event."""
        ...

    def timing_summary(self, inspection_id) -> TimingSummary:
        """Model calls, tokens and times for one inspection and for every inspection of the same page."""
        ...


class PlanServices(Protocol):
    """Test case plans: proposing, editing, answering, approving and revising them (`wta/plan_services.py`)."""

    def propose_plan(self, inspection_id, fresh=False, *, followup: tuple[str, int] | None = None) -> PlanResult:
        """Ask the model for a plan for the inspection's goal and selection; InvalidInput if it is not ready."""
        ...

    def create_native_email_plan(self, inspection_id: str, call_id: str, reviewed_goal: str) -> ArtifactVersion:
        """Save the tester's explicit native email choice as a new unapproved plan."""
        ...

    def confirm_blocked_submission(self, plan_id: str, version: int) -> ArtifactVersion:
        """Record the tester's explicit requirement to check native blocking during submission."""
        ...

    def revise_draft(self, plan_id: str, version: int, target: str, instructions: str) -> ArtifactVersion:
        """Ask the configured planner to edit existing cases for review before a run."""
        ...

    def get_plan(self, plan_id, version: Optional[int] = None) -> CasePlan:
        """One version of a plan, or the latest when version is None. NotFound for an unknown plan or version."""
        ...

    def list_plans(self, inspection_id) -> list[ArtifactVersion]:
        """The plans of one inspection, each at its latest version."""
        ...

    def edit_case(self, plan_id, case: TestCase, *, expected_version: int | None = None) -> ArtifactVersion:
        """Replace the case with the same case_id, or append it, as a new tester_edit version. Records an event."""
        ...

    def strike_case(self, plan_id, case_id, reason, *, expected_version: int | None = None) -> ArtifactVersion:
        """Strike one case with a required reason, as a new version. Records an event."""
        ...

    def answer_plan_question(self, plan_id, case_id, result_index, answer, *, expected_version: int | None = None) -> ArtifactVersion:
        """Confirm or reject one assumption of a case, as a new version. Records an event."""
        ...

    def approve_plan(self, plan_id, version) -> PlanApproval:
        """Approve the latest version of a plan; InvalidInput when it is not ready to approve. Records an event."""
        ...

    def revise_plan(self, plan_id, run_id, fresh=False) -> PlanResult:
        """Ask the model to revise a plan from a run's "revise" feedback (origin feedback_revision)."""
        ...

    def plan_approval(self, plan_id) -> Optional[PlanApproval]:
        """The plan's approval when it is for the latest version, else None."""
        ...


class RunServices(Protocol):
    """Generated code, its checks, run approvals, test runs and the tester's feedback (`wta/run_services.py`)."""

    def build_local_code(self, plan_id: str, version: int, previous_code_version: int) -> ArtifactVersion:
        """Build and check code from an approved plan locally without sending a model request."""
        ...

    def generate_code(self, plan_id, fresh=False, *, expected_version: int | None = None) -> CodegenResult:
        """Generate Playwright code for an approved plan, with up to two retries, and check it. Records an event."""
        ...

    def get_code(self, code_id, version=None) -> CodeBundle:
        """One version of a code bundle, or the latest when version is None. NotFound if unknown."""
        ...

    def list_code(self, plan_id) -> list[ArtifactVersion]:
        """The code bundles generated for one plan, each at its latest version."""
        ...

    def edit_code(self, code_id, path, text, *, expected_version: int | None = None) -> CodeCheck:
        """Store one edited file as a new tester_edit version, then check it. Records an event."""
        ...

    def check_code(self, code_id, version=None) -> CodeCheck:
        """The pre-run check and the intent check of one code version. Stores nothing."""
        ...

    def approve_run(self, code_id, version, target_origin, spec_paths, case_ids=None, headed=True, *,
                    feedback_case_ids=None) -> RunApproval:
        """Approve running the latest, checked code version against one origin. Records an event."""
        ...

    def refuse_run(self, code_id, version, reason) -> RunApproval:
        """Record that the tester refused to run a code version. Starts nothing."""
        ...

    def start_run(self, approval_id) -> str:
        """Start an approved, unused run in a background thread and return the new run_id at once."""
        ...

    def get_run_approval(self, approval_id) -> RunApproval:
        """One recorded run approval or refusal; NotFound for an unknown id."""
        ...

    def get_run(self, run_id) -> TestRun:
        """NotFound for an unknown id."""
        ...

    def list_runs(self, code_id=None, inspection_id=None) -> list[TestRun]:
        """Newest first, optionally only one code bundle's or one inspection's runs."""
        ...

    def list_results(self, run_id) -> list[TestResult]:
        """The run's test results in the order they were stored."""
        ...

    def run_progress(self, run_id) -> list[ProgressLine]:
        """Progress lines of a run so far, oldest first. NotFound for an unknown id."""
        ...

    def run_file(self, run_id, relative) -> Path:
        """Absolute path of one file a run produced, inside the data folder. NotFound otherwise."""
        ...

    def give_feedback(self, run_id, case_id, verdict, note="") -> CaseFeedback:
        """Store the tester's verdict on one case of a finished run. Records an event."""
        ...

    def list_feedback(self, run_id) -> list[CaseFeedback]:
        """The tester's feedback on one run, oldest first."""
        ...

    def recover_interrupted_runs(self) -> list[str]:
        """Mark runs left queued or running by a stopped app as failed and return their ids."""
        ...


class MaintenanceServices(Protocol):
    """Rescans, drift reports and repairs approved by the tester (`wta/maintenance_services.py`)."""

    def rescan_for_code(self, code_id) -> str:
        """Start a new inspection of the code's page, with the code's inspection as its parent."""
        ...

    def make_drift_report(self, code_id, new_inspection_id) -> DriftReport:
        """Compare the elements the code uses with a finished rescan of the same page. Records an event."""
        ...

    def get_drift_report(self, report_id) -> DriftReport:
        """NotFound for an unknown id."""
        ...

    def list_repair_proposals(self, report_id) -> list[RepairProposal]:
        """Persisted proposals for one report in stored order; NotFound for an unknown report."""
        ...

    def list_repair_decisions(self, report_id) -> list[RepairDecision]:
        """Persisted decisions for one report in stored order; NotFound for an unknown report."""
        ...

    def eligible_repair_candidates(self, report_id, member) -> list[RepairCandidate]:
        """Eligible candidates for one report member; NotFound for an unknown report or member."""
        ...

    def propose_repair(self, report_id, member, element_id: Optional[str] = None) -> RepairProposal:
        """Propose a new element for one page-object member; InvalidInput after two attempts. Records an event."""
        ...

    def decide_repair(self, proposal_id, decision: Literal["approved","refused"], reason="") -> RepairDecision:
        """Approve or refuse one repair proposal; a refusal needs a reason. Records an event."""
        ...

    def mark_unrepairable(self, report_id, member, reason) -> RepairDecision:
        """Record that no element can replace one member, with the reason. Records an event."""
        ...

    def apply_repairs(self, report_id) -> RepairApplyResult:
        """Write the repaired plan and code versions once every changed member is decided, then check them."""
        ...
