"""The only file that talks to Google: GeminiProvider, built on the google-genai SDK (3.2.0).

What the installed SDK source says (read from .venv/Lib/site-packages/google/genai, not guessed):

- `genai.Client(api_key=..., http_options=types.HttpOptions(...))`; `HttpOptions.timeout` is in
  milliseconds, and `HttpOptions.retry_options=types.HttpRetryOptions(attempts=1)` means one attempt
  and no retries inside the SDK, so a 429 is never retried behind our back. GeminiProvider asks again
  itself, only after a server error (see its docstring).
- `client.models.generate_content(model=..., contents=..., config=types.GenerateContentConfig(...))`.
  The config fields used: `system_instruction`, `response_mime_type="application/json"`,
  `response_json_schema` (a plain JSON schema dict), `thinking_config=types.ThinkingConfig(
  thinking_level=types.ThinkingLevel.MINIMAL)` (values MINIMAL, LOW, MEDIUM, HIGH) and
  `max_output_tokens`. The temperature is left unset, as Google advises for Gemini 3 models.
- The response is a `types.GenerateContentResponse`: `.text` joins the first candidate's text parts and
  skips thought parts; `.model_version` is the version that answered; `.usage_metadata` has
  `prompt_token_count`, `candidates_token_count`, `thoughts_token_count` and `total_token_count`, each
  Optional[int]; `.candidates[0].finish_reason` is a `types.FinishReason` (STOP, MAX_TOKENS, SAFETY, ...);
  a blocked prompt has no candidates and `.prompt_feedback.block_reason` instead.
- Errors: `errors.APIError` (with `.code`, `.status`, `.message`), split into `ClientError` (4xx) and
  `ServerError` (5xx). Network problems come straight from the HTTP library, which is httpx2 by default
  and httpx as the fallback (`TimeoutException`, `ConnectError` and other `TransportError`s in each).
- `client.close()` closes the sync HTTP client.
"""

from __future__ import annotations

import time
from contextlib import ExitStack
from dataclasses import replace
from typing import Any, Callable, Optional

from wta.llm.clock import to_iso, utc_now
from wta.llm.provider import ProviderError, ProviderRequest, ProviderResult
from wta.llm.settings import ENV_PATH, KEY_NAME, ModelClientSettings, get_api_key

MAX_MESSAGE_LENGTH = 300

# Seconds to wait before asking again after a server error; two waits mean at most three attempts.
SERVER_ERROR_WAITS_S = (1.0, 3.0)

ClientFactory = Callable[[str, int], Any]


def make_client(api_key: str, timeout_s: int, *, on_dispatch: Optional[Callable[[Any], None]] = None) -> Any:
    """A google-genai client with the request timeout and a single attempt per call."""
    from google import genai
    from google.genai import types

    return genai.Client(
        api_key=api_key,
        vertexai=False,
        http_options=types.HttpOptions(
            base_url="https://generativelanguage.googleapis.com/",
            timeout=int(timeout_s * 1000),
            client_args={"follow_redirects": False, "event_hooks": {"request": [on_dispatch] if on_dispatch else []}},
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )


def build_config(request: ProviderRequest) -> Any:
    """The GenerateContentConfig for one request; it matches ProviderRequest.body() field for field."""
    from google.genai import types

    return types.GenerateContentConfig(
        system_instruction=request.system_instruction,
        response_mime_type="application/json",
        response_json_schema=request.response_schema,
        thinking_config=types.ThinkingConfig(thinking_level=types.ThinkingLevel(request.thinking_level.upper())),
        max_output_tokens=request.max_output_tokens,
    )


def _short(text: str) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= MAX_MESSAGE_LENGTH else text[: MAX_MESSAGE_LENGTH - 3] + "..."


def _class_names(error: BaseException) -> set[str]:
    return {cls.__name__ for cls in type(error).__mro__}


def classify_error(error: BaseException, *, latency_ms: Optional[float]) -> ProviderError:
    """Sort an SDK or network error into one of the six ProviderError kinds."""
    from google.genai import errors

    if isinstance(error, errors.APIError):
        code = error.code or 0
        status = (error.status or "").upper()
        message = error.message or ""
        text = _short(f"{code} {status}: {message}" if status else f"{code}: {message}")
        if code == 429 or status == "RESOURCE_EXHAUSTED":
            kind = "rate_limit"
        elif code in (401, 403) or status in ("UNAUTHENTICATED", "PERMISSION_DENIED"):
            kind = "auth"
        elif code == 400 and "api key" in message.lower():
            kind = "auth"
        elif code in (408, 504) or status == "DEADLINE_EXCEEDED":
            kind = "timeout"
        elif code >= 500 or isinstance(error, errors.ServerError):
            kind = "server"
        else:
            kind = "bad_request"
        return ProviderError(kind, text, latency_ms=latency_ms)  # type: ignore[arg-type]

    names = _class_names(error)
    if "TimeoutException" in names or isinstance(error, TimeoutError):
        return ProviderError("timeout", _short(f"no answer in time ({type(error).__name__}: {error})"), latency_ms)
    if "TransportError" in names or isinstance(error, OSError):
        return ProviderError("network", _short(f"{type(error).__name__}: {error}"), latency_ms)
    return ProviderError("bad_request", _short(f"unexpected {type(error).__name__}: {error}"), latency_ms)


def _finish_reason(response: Any) -> Optional[str]:
    candidates = getattr(response, "candidates", None) or []
    if candidates and candidates[0].finish_reason is not None:
        return candidates[0].finish_reason.value
    feedback = getattr(response, "prompt_feedback", None)
    if feedback is not None and feedback.block_reason is not None:
        return feedback.block_reason.value
    return None


def read_response(response: Any, latency_ms: float) -> ProviderResult:
    """Text, counts and model version exactly as the response holds them; a missing count stays None."""
    usage = response.usage_metadata
    return ProviderResult(
        text=response.text or "",
        model_version=response.model_version,
        prompt_tokens=usage.prompt_token_count if usage else None,
        completion_tokens=usage.candidates_token_count if usage else None,
        thinking_tokens=usage.thoughts_token_count if usage else None,
        total_tokens=usage.total_token_count if usage else None,
        latency_ms=latency_ms,
        finish_reason=_finish_reason(response),
    )


class GeminiProvider:
    """Sends one request to the Gemini API and returns its text, counts, version and latency.

    A server error (500 to 503, such as Google's "503 UNAVAILABLE ... high demand") is asked again
    after the waits in SERVER_ERROR_WAITS_S, here and not inside the SDK, so the retry is visible and
    tested. Rate limits, timeouts, key problems and bad requests are never asked again: a second try
    would not change them, and a hidden retry on a 429 would spend more of the free allowance. The
    latency covers every attempt and wait, because that is how long the tester waited.
    """

    name = "gemini"

    def __init__(
        self,
        settings: ModelClientSettings,
        *,
        client_factory: Optional[ClientFactory] = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings
        self._client_factory = client_factory
        self._sleep = sleep
        self._clock: Callable[[], float] = time.perf_counter

    def generate(self, request: ProviderRequest) -> ProviderResult:
        api_key = get_api_key(ENV_PATH)
        if not api_key:
            raise ProviderError("auth", f"{KEY_NAME} is not set; add it to app/.env", provider_attempts=0)

        # HTTP dispatches, not invocations of models.generate_content: the SDK can reject locally.
        # A custom client without this hook cannot supply measured transport information.
        attempts: list[str] = []
        try:
            config = build_config(request)
            if self._client_factory is None:
                client = make_client(api_key, request.timeout_s, on_dispatch=lambda _: attempts.append(to_iso(utc_now())))
            else:
                client = self._client_factory(api_key, request.timeout_s)
        except Exception as error:
            failure = classify_error(error, latency_ms=None)
            failure.provider_attempts = 0
            raise failure from None

        started = self._clock()
        try:
            with ExitStack() as cleanup:
                close = getattr(client, "close", None)
                if close is not None:
                    cleanup.callback(close)
                response = self._generate_with_retries(client, request, config, started)
                result = read_response(response, (self._clock() - started) * 1000)
        except Exception as error:
            failure = error if isinstance(error, ProviderError) else classify_error(
                error, latency_ms=(self._clock() - started) * 1000)
            if self._client_factory is None:
                failure.provider_attempts = len(attempts)
                failure.provider_attempt_times = tuple(attempts)
            raise failure from None
        if self._client_factory is None:
            return replace(result, provider_attempts=len(attempts), provider_attempt_times=tuple(attempts))
        return result

    def _generate_with_retries(self, client: Any, request: ProviderRequest, config: Any, started: float) -> Any:
        waits = list(SERVER_ERROR_WAITS_S)
        while True:
            try:
                return client.models.generate_content(model=request.model, contents=request.prompt, config=config)
            except Exception as error:
                failure = classify_error(error, latency_ms=(self._clock() - started) * 1000)
                if failure.kind != "server" or not waits:
                    raise failure from None
                self._sleep(waits.pop(0))
                if request.retry_permitted is not None:
                    next_attempt = len(SERVER_ERROR_WAITS_S) + 1 - len(waits)
                    try:
                        permitted = request.retry_permitted(next_attempt) is True
                    except Exception:
                        permitted = False
                    if not permitted:
                        raise ProviderError("permission", f"Permission for transport attempt {next_attempt} could not be verified.",
                                            latency_ms=(self._clock() - started) * 1000) from None
