"""JSON routes for generated code, approved runs and feedback."""

from __future__ import annotations

from typing import Literal, Optional

from fastapi import APIRouter
from fastapi.responses import FileResponse
from pydantic import BaseModel

from wta import services
from wta.models import (
    ArtifactVersion,
    CaseFeedback,
    CodeBundle,
    CodeCheck,
    CodegenResult,
    ProgressLine,
    RunApproval,
    TestResult,
    TestRun,
)

router = APIRouter()


class GenerateRequest(BaseModel):
    fresh: bool = False


class EditRequest(BaseModel):
    text: str


class ApproveRequest(BaseModel):
    version: int
    target_origin: str
    spec_paths: list[str]
    case_ids: Optional[list[str]] = None
    feedback_case_ids: Optional[list[str]] = None
    headed: bool = True


class RefuseRequest(BaseModel):
    version: int
    reason: str


class FeedbackRequest(BaseModel):
    case_id: str
    verdict: Literal["accept", "revise"]
    note: str = ""


@router.post("/plans/{plan_id}/code")
def generate_code(
    plan_id: str, body: Optional[GenerateRequest] = None
) -> CodegenResult:
    return services.generate_code(plan_id, body.fresh if body else False)


@router.get("/plans/{plan_id}/code")
def list_code(plan_id: str) -> list[ArtifactVersion]:
    return services.list_code(plan_id)


@router.get("/code/{code_id}")
def get_code(code_id: str, version: Optional[int] = None) -> CodeBundle:
    return services.get_code(code_id, version)


@router.get("/code/{code_id}/check")
def check_code(code_id: str, version: Optional[int] = None) -> CodeCheck:
    return services.check_code(code_id, version)


@router.post("/code/{code_id}/approve")
def approve_run(code_id: str, body: ApproveRequest) -> RunApproval:
    return services.approve_run(
        code_id,
        body.version,
        body.target_origin,
        body.spec_paths,
        body.case_ids,
        body.headed,
        **({"feedback_case_ids": body.feedback_case_ids} if body.feedback_case_ids else {}),
    )


@router.post("/code/{code_id}/refuse")
def refuse_run(code_id: str, body: RefuseRequest) -> RunApproval:
    return services.refuse_run(code_id, body.version, body.reason)


@router.put("/code/{code_id}/files/{path:path}")
def edit_code(code_id: str, path: str, body: EditRequest) -> CodeCheck:
    return services.edit_code(code_id, path, body.text)


@router.post("/run-approvals/{approval_id}/start")
def start_run(approval_id: str) -> dict[str, str]:
    return {"run_id": services.start_run(approval_id)}


@router.get("/runs")
def list_runs(
    code_id: Optional[str] = None, inspection_id: Optional[str] = None
) -> list[TestRun]:
    return services.list_runs(code_id, inspection_id)


@router.get("/runs/{run_id}")
def get_run(run_id: str) -> TestRun:
    return services.get_run(run_id)


@router.get("/runs/{run_id}/results")
def list_results(run_id: str) -> list[TestResult]:
    return services.list_results(run_id)


@router.get("/runs/{run_id}/progress")
def run_progress(run_id: str) -> list[ProgressLine]:
    return services.run_progress(run_id)


@router.get("/runs/{run_id}/feedback")
def list_feedback(run_id: str) -> list[CaseFeedback]:
    return services.list_feedback(run_id)


@router.post("/runs/{run_id}/feedback")
def give_feedback(run_id: str, body: FeedbackRequest) -> CaseFeedback:
    return services.give_feedback(run_id, body.case_id, body.verdict, body.note)


@router.get("/runs/{run_id}/files/{relative:path}")
def run_file(run_id: str, relative: str) -> FileResponse:
    path = services.run_file(run_id, relative)
    # The service verifies the suffix against the recorded evidence role.
    media_type = {".png": "image/png", ".zip": "application/zip", ".log": "text/plain"}[path.suffix]
    return FileResponse(
        path, media_type=media_type, filename=None if path.suffix == ".png" else path.name,
        headers={"X-Content-Type-Options": "nosniff"},
    )
