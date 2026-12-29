"""JSON routes for proposing, editing, approving and revising collaborative test plans."""

from __future__ import annotations

from typing import Literal, Optional

from fastapi import APIRouter
from pydantic import BaseModel

from wta import services
from wta.models import ArtifactVersion, CasePlan, PlanApproval, PlanResult, TestCase
from wta.protocols import InvalidInput

router = APIRouter()


class ProposalRequest(BaseModel):
    fresh: bool = False


class StrikeRequest(BaseModel):
    reason: str


class AnswerRequest(BaseModel):
    result_index: int
    answer: Literal["confirmed", "rejected"]


class ApproveRequest(BaseModel):
    version: int


class ReviseRequest(BaseModel):
    run_id: str
    fresh: bool = False


@router.post("/inspections/{inspection_id}/plans")
def propose_plan(inspection_id: str, body: Optional[ProposalRequest] = None) -> PlanResult:
    return services.propose_plan(inspection_id, body.fresh if body else False)


@router.get("/inspections/{inspection_id}/plans")
def list_plans(inspection_id: str) -> list[ArtifactVersion]:
    return services.list_plans(inspection_id)


@router.get("/plans/{plan_id}")
def get_plan(plan_id: str, version: Optional[int] = None) -> CasePlan:
    return services.get_plan(plan_id, version)


@router.put("/plans/{plan_id}/cases/{case_id}")
def edit_case(plan_id: str, case_id: str, body: TestCase) -> ArtifactVersion:
    if body.case_id != case_id:
        raise InvalidInput("The case ID in the body must match the case ID in the URL.")
    return services.edit_case(plan_id, body)


@router.post("/plans/{plan_id}/cases/{case_id}/strike")
def strike_case(plan_id: str, case_id: str, body: StrikeRequest) -> ArtifactVersion:
    return services.strike_case(plan_id, case_id, body.reason)


@router.post("/plans/{plan_id}/cases/{case_id}/answer")
def answer_plan_question(plan_id: str, case_id: str, body: AnswerRequest) -> ArtifactVersion:
    return services.answer_plan_question(plan_id, case_id, body.result_index, body.answer)


@router.post("/plans/{plan_id}/approve")
def approve_plan(plan_id: str, body: ApproveRequest) -> PlanApproval:
    return services.approve_plan(plan_id, body.version)


@router.post("/plans/{plan_id}/revise")
def revise_plan(plan_id: str, body: ReviseRequest) -> PlanResult:
    return services.revise_plan(plan_id, body.run_id, body.fresh)


@router.get("/plans/{plan_id}/approval")
def plan_approval(plan_id: str) -> Optional[PlanApproval]:
    return services.plan_approval(plan_id)
