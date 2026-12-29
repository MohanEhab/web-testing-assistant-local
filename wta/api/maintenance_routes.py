"""JSON maintenance endpoints; all validation and persistence live in services."""

from __future__ import annotations

from typing import Literal, Optional

from fastapi import APIRouter
from pydantic import BaseModel

from wta import services
from wta.models import DriftReport, RepairApplyResult, RepairDecision, RepairProposal

router = APIRouter()


class DriftRequest(BaseModel):
    new_inspection_id: str


class ProposalRequest(BaseModel):
    member: str
    element_id: Optional[str] = None


class DecisionRequest(BaseModel):
    decision: Literal["approved", "refused"]
    reason: str = ""


class UnrepairableRequest(BaseModel):
    member: str
    reason: str


@router.post("/code/{code_id}/rescan")
def rescan_for_code(code_id: str) -> dict[str, str]:
    return {"inspection_id": services.rescan_for_code(code_id)}


@router.post("/code/{code_id}/drift")
def make_drift_report(code_id: str, body: DriftRequest) -> DriftReport:
    return services.make_drift_report(code_id, body.new_inspection_id)


@router.get("/drift/{report_id}")
def get_drift_report(report_id: str) -> DriftReport:
    return services.get_drift_report(report_id)


@router.post("/drift/{report_id}/proposals")
def propose_repair(report_id: str, body: ProposalRequest) -> RepairProposal:
    return services.propose_repair(report_id, body.member, body.element_id)


@router.post("/repair-proposals/{proposal_id}/decision")
def decide_repair(proposal_id: str, body: DecisionRequest) -> RepairDecision:
    return services.decide_repair(proposal_id, body.decision, body.reason)


@router.post("/drift/{report_id}/unrepairable")
def mark_unrepairable(report_id: str, body: UnrepairableRequest) -> RepairDecision:
    return services.mark_unrepairable(report_id, body.member, body.reason)


@router.post("/drift/{report_id}/apply")
def apply_repairs(report_id: str) -> RepairApplyResult:
    return services.apply_repairs(report_id)
