"""Offline decision at a trusted host's disclosure boundary."""
from __future__ import annotations

from dataclasses import dataclass

_ACTIONS = frozenset({"local_review", "model_submit"})
_ORIGINS = frozenset({"page", "reviewed_plan", "tool", "model"})


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    """Metadata for a single decision. Use the explicit allowed field at the gate."""

    allowed: bool
    reason: str

    def __bool__(self) -> bool:
        return self.allowed


def decide_action(
    origin: str, requested_action: str, *, allowed_actions: frozenset[str], consent: bool = False
) -> PolicyDecision:
    """Check host-attested provenance, explicit grants and affirmative consent."""
    if type(allowed_actions) is not frozenset or len(allowed_actions) > len(_ACTIONS):
        return PolicyDecision(False, "invalid_policy")
    if any(type(item) is not str or item not in _ACTIONS for item in allowed_actions):
        return PolicyDecision(False, "invalid_policy")
    if type(origin) is not str or origin not in _ORIGINS:
        return PolicyDecision(False, "unknown_origin")
    if type(requested_action) is not str or requested_action not in _ACTIONS:
        return PolicyDecision(False, "unknown_action")
    if consent is not True:
        return PolicyDecision(False, "consent_required")
    if requested_action not in allowed_actions:
        return PolicyDecision(False, "action_not_granted")
    if requested_action == "model_submit" and origin not in ("page", "reviewed_plan"):
        return PolicyDecision(False, "origin_restricted")
    return PolicyDecision(True, "allowed")
