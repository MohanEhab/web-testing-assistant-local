"""What the model layer needs from a model provider, without importing any vendor SDK.

The Gemini and compatible Chat Completions adapters implement this interface. Tests can substitute
a local model or an HTTP fixture without connecting to either provider.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal, Optional, Protocol

from wta.models import RateLimitSnapshot

ProviderErrorKind = Literal["network", "timeout", "rate_limit", "server", "auth", "bad_request", "permission"]

# Failures where safe demo mode may show a stored answer instead. An auth or
# bad-request failure has to be fixed, so it is shown as an error, never hidden by a replay.
REPLAYABLE_KINDS: frozenset[str] = frozenset({"network", "timeout", "rate_limit", "server"})


class ProviderError(Exception):
    """A provider call that failed, classified for the caller.

    Transport-aware providers report dispatched attempts separately from elapsed time.
    """

    def __init__(self, kind: ProviderErrorKind, message: str, latency_ms: Optional[float] = None,
                 *, rate_limit_snapshot: Optional[RateLimitSnapshot] = None,
                 provider_attempts: Optional[int] = None, provider_attempt_times: tuple[str, ...] = ()) -> None:
        super().__init__(f"{kind}: {message}")
        self.kind: ProviderErrorKind = kind
        self.message = message
        self.latency_ms = latency_ms
        self.rate_limit_snapshot = rate_limit_snapshot
        self.provider_attempts = provider_attempts
        self.provider_attempt_times = provider_attempt_times


@dataclass(frozen=True)
class ProviderRequest:
    """One request to the model. `body()` is exactly what is hashed for reuse."""

    model: str
    system_instruction: str
    prompt: str
    response_schema: dict
    thinking_level: str
    max_output_tokens: int
    timeout_s: float
    # A trusted host may bind retries to live authority. Never part of the wire body or cache identity.
    retry_permitted: Optional[Callable[[int], bool]] = field(default=None, repr=False, compare=False)

    def body(self) -> dict:
        """The request body: what the model receives. The timeout is not part of it."""
        return {
            "system_instruction": self.system_instruction,
            "contents": self.prompt,
            "response_mime_type": "application/json",
            "response_json_schema": self.response_schema,
            "thinking_level": self.thinking_level,
            "max_output_tokens": self.max_output_tokens,
        }


@dataclass(frozen=True)
class ProviderResult:
    """What came back. A token count the provider did not report stays None, never 0."""

    text: str
    model_version: Optional[str]
    prompt_tokens: Optional[int]
    completion_tokens: Optional[int]
    thinking_tokens: Optional[int]
    total_tokens: Optional[int]
    # time.perf_counter() around the provider call only, in milliseconds.
    latency_ms: float
    finish_reason: Optional[str] = None
    rate_limit_snapshot: Optional[RateLimitSnapshot] = None
    provider_attempts: Optional[int] = None
    provider_attempt_times: tuple[str, ...] = ()


class Provider(Protocol):
    name: str

    def generate(self, request: ProviderRequest) -> ProviderResult:
        """Send one request. Raises ProviderError for any failure, never another exception."""
        ...
