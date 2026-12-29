"""Chat Completions adapter for a user-configured structured-output endpoint."""

from __future__ import annotations

import re
import time

import httpx

from wta.llm.clock import to_iso, utc_now
from wta.llm.provider import ProviderError, ProviderRequest, ProviderResult
from wta.llm.settings import COMPATIBLE_KEY, ModelClientSettings, compatible_key, get_api_key
from wta.models import RateLimitSnapshot


def _strict_schema(node):
    """Close object schemas recursively without modifying the original provider-neutral contract."""
    if isinstance(node, list):
        return [_strict_schema(value) for value in node]
    if not isinstance(node, dict):
        return node
    schema = {key: _strict_schema(value) for key, value in node.items()}
    if schema.get("type") == "object":
        schema["additionalProperties"] = False
        schema["required"] = list(schema.get("properties", {}))
    return schema


def _count(value):
    return value if type(value) is int and value >= 0 else None


def _tokens(usage):
    if not isinstance(usage, dict):
        return None, None, None, None
    incoming = _count(usage.get("prompt_tokens"))
    inclusive = _count(usage.get("completion_tokens"))
    total = _count(usage.get("total_tokens"))
    details = usage.get("completion_tokens_details")
    reasoning = _count(details.get("reasoning_tokens")) if isinstance(details, dict) else None
    if inclusive is not None and reasoning is not None and reasoning > inclusive:
        reasoning = None
    output = inclusive - reasoning if inclusive is not None and reasoning is not None else None
    if total is None and incoming is not None and inclusive is not None:
        total = incoming + inclusive
    return incoming, output, reasoning, total


def _snapshot(headers):
    def counter(name):
        value = headers.get("x-ratelimit-" + name, "")
        return int(value) if re.fullmatch(r"[0-9]{1,18}", value) else None

    requests, tokens = counter("remaining-requests"), counter("remaining-tokens")
    request_limit, token_limit = counter("limit-requests"), counter("limit-tokens")
    if all(value is None for value in (requests, tokens, request_limit, token_limit)):
        return None
    return RateLimitSnapshot(observed_at=to_iso(utc_now()), remaining_requests=requests, remaining_tokens=tokens,
                             request_limit=request_limit, token_limit=token_limit)


class CompatibleChatProvider:
    def __init__(self, settings: ModelClientSettings, *, transport: httpx.BaseTransport | None = None):
        self.settings = settings
        self.name = settings.provider_identity
        self.transport = transport

    def generate(self, request: ProviderRequest) -> ProviderResult:
        base = self.settings.compatible_base_url
        key = compatible_key(self.settings)
        if not key and (not self.settings.keyless_loopback or get_api_key(name=COMPATIBLE_KEY)):
            raise ProviderError("auth", "Configure a compatible API key bound to this API base URL.", provider_attempts=0)
        if key and (not key.isascii() or not re.fullmatch(r"[!-~]+", key)):
            raise ProviderError("auth", "Check the compatible API credential format.", provider_attempts=0)
        body = {
            "model": request.model,
            "messages": [{"role": "system", "content": request.system_instruction},
                         {"role": "user", "content": request.prompt}],
            "response_format": {"type": "json_schema", "json_schema": {
                "name": "wta_result", "strict": True, "schema": _strict_schema(request.response_schema)}},
            "max_completion_tokens": request.max_output_tokens,
        }
        headers = {"Authorization": "Bearer " + key} if key else {}
        started = time.perf_counter()
        attempts = []
        def record_dispatch(_request):
            attempts.append(to_iso(utc_now()))

        try:
            with httpx.Client(transport=self.transport, timeout=request.timeout_s, follow_redirects=False,
                              trust_env=False, event_hooks={"request": [record_dispatch]}) as client:
                response = client.post(base + "/chat/completions", json=body, headers=headers)
        except (TypeError, ValueError):
            raise ProviderError("bad_request", "Unable to encode the model request or configure HTTP transport.",
                                latency_ms=(time.perf_counter() - started) * 1000 if attempts else None,
                                provider_attempts=len(attempts), provider_attempt_times=tuple(attempts)) from None
        except httpx.RequestError as exc:
            kind = "timeout" if isinstance(exc, httpx.TimeoutException) else "network"
            raise ProviderError(kind, "The configured endpoint could not complete the request.",
                                latency_ms=(time.perf_counter() - started) * 1000 if attempts else None,
                                provider_attempts=len(attempts), provider_attempt_times=tuple(attempts)) from None
        metadata = dict(latency_ms=(time.perf_counter() - started) * 1000, rate_limit_snapshot=_snapshot(response.headers),
                        provider_attempts=len(attempts), provider_attempt_times=tuple(attempts))
        status = response.status_code
        if not 200 <= status < 300:
            kind = ("rate_limit" if status == 429 else "auth" if status in {401, 403} else
                    "timeout" if status == 408 else "server" if status >= 500 else "bad_request")
            raise ProviderError(kind, f"Configured endpoint returned HTTP {status}.", **metadata)
        try:
            data = response.json()
        except ValueError:
            raise ProviderError("bad_request", "Configured endpoint returned an unreadable response.", **metadata) from None
        if not isinstance(data, dict):
            raise ProviderError("bad_request", "Expected a Chat Completions response object.", **metadata)
        choices = data.get("choices")
        choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
        message = choice.get("message")
        content = message.get("content") if isinstance(message, dict) and not message.get("refusal") else None
        raw_reason = choice.get("finish_reason")
        reason = {"stop": "STOP", "length": "MAX_TOKENS", "content_filter": "FILTERED"}.get(raw_reason) if isinstance(raw_reason, str) else None
        incoming, output, reasoning, total = _tokens(data.get("usage"))
        return ProviderResult(text=content if isinstance(content, str) else "",
                              model_version=data["model"] if isinstance(data.get("model"), str) else None,
                              prompt_tokens=incoming, completion_tokens=output, thinking_tokens=reasoning,
                              total_tokens=total, finish_reason=reason or "UNRECOGNIZED", **metadata)
