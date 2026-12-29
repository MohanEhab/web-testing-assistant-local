"""Command line for the model layer.

    python -m wta.llm check         print the model settings; the key is shown only as SET or UNSET
    python -m wta.llm ping --live   make one tiny real call and print the model version, token counts
                                    and latency (it uses a little of the free allowance)

`ping` without `--live` sends nothing. The ping is not saved in the call history or the evidence log.
`check` shows whether the offline test model (WTA_OFFLINE_MODEL=1) is on; `ping` always asks Gemini.
"""

from __future__ import annotations

import argparse
import importlib.metadata
import os
import sys
from pathlib import Path
from typing import Callable, Optional

from wta.llm.evidence import evidence_path
from wta.llm.provider import Provider, ProviderError, ProviderRequest
from wta.llm.settings import (
    COMPATIBLE_PROVIDER,
    CONFIG_ENV,
    OFFLINE_ENV,
    ModelClientSettings,
    compatible_key,
    effective_settings,
    key_status,
    load_settings,
    offline_mode,
)

ProviderFactory = Callable[[ModelClientSettings], Provider]

PING_SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
PING_MAX_OUTPUT_TOKENS = 64


def _sdk_version() -> str:
    try:
        return importlib.metadata.version("google-genai")
    except importlib.metadata.PackageNotFoundError:
        return "not installed"


def _shown(value: object) -> str:
    return "not copied yet" if value is None else str(value)


def _offline_line() -> str:
    return f"on ({OFFLINE_ENV}=1)" if offline_mode() else f"off (set {OFFLINE_ENV}=1 for tests)"


def check() -> int:
    """Print the settings this process runs with. Never the key, only SET or UNSET."""
    settings = effective_settings()
    lines = [
        f"provider: {settings.provider}",
        f"model: {settings.model}",
        f"thinking_level: {settings.thinking_level}",
        f"max_input_tokens: {settings.max_input_tokens}",
        f"max_output_tokens: {settings.max_output_tokens}",
        f"timeout_s: {settings.timeout_s}",
        f"daily_reset_utc: {settings.daily_reset_utc}",
        f"demo_mode: {settings.demo_mode}",
        f"send_pages_from: {', '.join(settings.send_pages_from)}",
        f"requests_per_minute: {_shown(settings.limits.requests_per_minute)}",
        f"tokens_per_minute: {_shown(settings.limits.tokens_per_minute)}",
        f"requests_per_day: {_shown(settings.limits.requests_per_day)}",
        f"tokens_per_day: {_shown(settings.limits.tokens_per_day)}",
        f"limits source: {settings.limits.source}",
        f"limits checked_on: {_shown(settings.limits.checked_on)}",
        f"evidence log: {evidence_path(settings)}",
        f"recipient: {settings.recipient}",
        f"{settings.key_name}: {_key_status(settings)}",
        f"offline test model: {_offline_line()}",
    ]
    if settings.provider != COMPATIBLE_PROVIDER:
        lines.append(f"google-genai: {_sdk_version()}")
    print("\n".join(lines))
    return 0


def _real_provider(settings: ModelClientSettings) -> Provider:
    from wta.llm.service import _make_provider

    return _make_provider(settings)


def _key_status(settings: ModelClientSettings) -> str:
    if settings.provider == COMPATIBLE_PROVIDER:
        return "SET" if compatible_key(settings) else "UNSET"
    return key_status()


def ping(live: bool, provider_factory: Optional[ProviderFactory] = None) -> int:
    """One tiny real call, only with live=True. Returns 0 on success, 1 on failure, 2 when not live."""
    if not live:
        print("ping sends one real request to the configured provider and can use account quota.")
        print("Run `python -m wta.llm ping --live` to send it.")
        return 2
    override = os.environ.get(CONFIG_ENV, "").strip()
    settings = load_settings(Path(override) if override else None)
    if _key_status(settings) != "SET" and not settings.keyless_loopback:
        print(f"{settings.key_name} is UNSET for this destination. Configure it and run again. Nothing was sent.")
        return 1

    request = ProviderRequest(
        model=settings.model,
        system_instruction="Answer with JSON only.",
        prompt='Reply with {"ok": true}.',
        response_schema=PING_SCHEMA,
        thinking_level=settings.thinking_level,
        max_output_tokens=PING_MAX_OUTPUT_TOKENS,
        timeout_s=settings.timeout_s,
    )
    provider = (provider_factory or _real_provider)(settings)
    try:
        result = provider.generate(request)
    except ProviderError as error:
        print(f"ping failed: {error.kind}: {error.message}")
        return 1

    print(f"model: {settings.model}")
    print(f"model_version: {result.model_version}")
    print(f"prompt_token_count: {result.prompt_tokens}")
    print(f"candidates_token_count: {result.completion_tokens}")
    print(f"thoughts_token_count: {result.thinking_tokens}")
    print(f"total_token_count: {result.total_tokens}")
    print(f"latency_ms: {result.latency_ms:.0f}")
    print(f"finish_reason: {result.finish_reason}")
    print(f"answer: {result.text}")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m wta.llm", description="Model layer checks.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="print the model settings (the key only as SET or UNSET)")
    ping_parser = commands.add_parser("ping", help="one tiny real call (needs --live)")
    ping_parser.add_argument("--live", action="store_true", help="send the request to the configured provider")
    args = parser.parse_args(argv)
    if args.command == "check":
        return check()
    return ping(live=args.live)


if __name__ == "__main__":
    sys.exit(main())
