"""The first line of every Phase 2 prompt: `WTA task: <purpose>`.

The plan and code calls start their prompt with `task_line(purpose)`, and the offline test model
(wta/llm/offline.py) reads it back with `task_of(prompt)` to choose which offline answer to build. This
module imports neither the model service nor the structured call (wta/llm/phase2.py), so the offline
provider can read the line without depending on the service that uses the provider.
"""

from __future__ import annotations

from typing import Optional

from wta.models import CallPurpose

# The purposes that go through structured_call(), in the order of the tester's work.
PHASE2_PURPOSES: tuple[str, ...] = ("case_plan", "case_plan_revision", "codegen")

# How the first line of every Phase 2 prompt begins; the purpose follows it.
TASK_PREFIX = "WTA task: "


def check_purpose(purpose: str) -> None:
    """Raise ValueError unless `purpose` is one of the three Phase 2 purposes."""
    if purpose not in PHASE2_PURPOSES:
        raise ValueError(f"{purpose!r} is not a Phase 2 purpose; use one of {', '.join(PHASE2_PURPOSES)}")


def task_line(purpose: CallPurpose) -> str:
    """The first line of a Phase 2 prompt, for example "WTA task: codegen"."""
    check_purpose(purpose)
    return f"{TASK_PREFIX}{purpose}"


def task_of(prompt: str) -> Optional[str]:
    """The Phase 2 purpose named on the prompt's first line, or None for any other prompt."""
    first_line = prompt.split("\n", 1)[0].strip()
    if not first_line.startswith(TASK_PREFIX):
        return None
    purpose = first_line[len(TASK_PREFIX) :].strip()
    return purpose if purpose in PHASE2_PURPOSES else None
