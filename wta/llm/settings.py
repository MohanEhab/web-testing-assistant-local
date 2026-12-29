"""Model settings and credential access. Public surfaces expose only whether a key is set."""

from __future__ import annotations

import json
import os
import re
from contextlib import contextmanager
from ipaddress import ip_address
from pathlib import Path
from typing import Literal, Optional
from urllib.parse import urlsplit

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

from wta.models import UsageLimits

# The application root, independent of the launcher's working directory.
APP_DIR = Path(__file__).resolve().parents[2]
CONFIG_PATH = APP_DIR / "config" / "model-client.json"
ENV_PATH = APP_DIR / ".env"
KEY_NAME = "GEMINI_API_KEY"
COMPATIBLE_PROVIDER = "openai-compatible"
COMPATIBLE_KEY = "WTA_COMPATIBLE_API_KEY"
COMPATIBLE_KEY_URL = "WTA_COMPATIBLE_KEY_BASE_URL"

# One desktop launcher owns one server process. Its request threads share the
# selected key in memory. Even an empty mapping blocks ambient credentials.
_desktop_keys: dict[str, str] | None = None


def normalized_base_url(url: str) -> str:
    """Validate the explicitly configured recipient without contacting it."""
    if not isinstance(url, str) or re.search(r"[\s\\%?#@]", url):
        raise ValueError("Use an absolute API base URL without credentials, escapes, query or fragment.")
    parts = urlsplit(url)
    host = parts.hostname
    if not host or parts.scheme not in {"https", "http"} or not host.isascii():
        raise ValueError("Use an HTTPS API base URL or an HTTP loopback address.")
    try:
        local = ip_address(host).is_loopback
    except ValueError:
        local = host == "localhost"
    if parts.scheme == "http" and not local:
        raise ValueError("HTTP is supported only for localhost or a loopback IP address.")
    if not re.fullmatch(r"(?:/[A-Za-z0-9._~-]+)*/?", parts.path) or any(part in {".", ".."} for part in parts.path.split("/")):
        raise ValueError("Use an API base path with ordinary path segments.")
    if not re.fullmatch(r"\[[0-9a-fA-F:.]+\](?::[0-9]+)?|[A-Za-z0-9.-]+(?::[0-9]+)?", parts.netloc):
        raise ValueError("The API base URL has an invalid host or port.")
    port = parts.port
    authority = "[" + host + "]" if ":" in host else host
    if port is not None and port != {"https": 443, "http": 80}[parts.scheme]:
        authority += f":{port}"
    return f"{parts.scheme}://{authority}{parts.path.rstrip('/')}"

# The offline test model answers only when this environment
# variable is exactly "1". It is never the default, and the config file cannot choose it.
OFFLINE_ENV = "WTA_OFFLINE_MODEL"
OFFLINE_PROVIDER = "offline"
OFFLINE_MODEL = "offline test model"

# Overrides the model screen's mode for this process ("off" or "quarantine"). The test suite sets it to
# "off" so no test sends page text by accident; a test that needs the screen builds its own settings.
SCREEN_ENV = "WTA_MODEL_SCREEN"
# Optional per-process config for isolated local rehearsals. The committed config stays the default.
CONFIG_ENV = "WTA_MODEL_CONFIG_PATH"

# The default output ceiling of each kind of Phase 2 call (StructuredCallSettings). A plan revision is a
# plan call, so it uses the case_plan settings.
STRUCTURED_OUTPUT_TOKENS = {"case_plan": 4096, "codegen": 8192}


class ScreenSettings(BaseModel):
    """The model screen (wta/llm/screening.py): the injection guard's second layer."""

    model_config = ConfigDict(extra="forbid")

    # "quarantine" withholds every page text the screen flags; "off" never runs it.
    mode: Literal["off", "quarantine"] = "quarantine"
    thinking_level: Literal["minimal", "low", "medium", "high"] = "low"
    # Texts with fewer words than this are left to the word rules (a button label cannot carry an order).
    min_words: int = Field(3, ge=1)
    # Page text characters per screen request, and the most requests one inspection may use.
    max_chars_per_call: int = Field(24000, ge=1000)
    max_calls: int = Field(3, ge=1, le=10)
    max_output_tokens: int = Field(4096, ge=256)


class StructuredCallSettings(BaseModel):
    """One kind of Phase 2 model call (wta/llm/phase2.py): how much the model thinks and how long its
    answer may be. A test plan or a set of code files is much longer than a suggestion, so each kind has
    its own output ceiling."""

    model_config = ConfigDict(extra="forbid")

    thinking_level: Literal["minimal", "low", "medium", "high"] = "low"
    max_output_tokens: int = Field(ge=512)


class ModelClientSettings(BaseModel):
    """Everything in config/model-client.json. Unknown keys are an error, so a typo is caught."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    # "offline" is set only by effective_settings() under WTA_OFFLINE_MODEL=1; load_settings() refuses
    # it in the file.
    provider: Literal["gemini", "offline", "openai-compatible"] = "gemini"
    model: str = "gemini-3.5-flash-lite"
    compatible_base_url: Optional[str] = None
    limits_for: Optional[str] = None
    # How much the model thinks before it answers; "minimal" keeps the free quota for the answer.
    thinking_level: Literal["minimal", "low", "medium", "high"] = "minimal"
    # Project setting (not from the brief): a request estimated above this is refused before sending.
    max_input_tokens: int = 16000
    max_output_tokens: int = 2048
    timeout_s: float = 30
    # Optional per-attempt deadline for Gemini suggestions, proposals and revisions only.
    # Existing custom configurations without it continue to use timeout_s.
    gemini_planning_timeout_s: Optional[int] = Field(default=None, strict=True, ge=1, le=120)
    # When the free daily limits reset, in UTC. 08:00 UTC is midnight Pacific time in winter.
    daily_reset_utc: str = "08:00"
    daily_reset_policy: Literal["fixed_utc", "midnight_pacific"] = "fixed_utc"
    # "replay_only" never calls the provider; it shows stored answers only (for rehearsals).
    demo_mode: Literal["off", "replay_only"] = "off"
    # Page origins whose content may be sent to the model, for example "http://127.0.0.1:8765".
    send_pages_from: list[str] = Field(default_factory=list)
    # Where every call's evidence line goes, relative to the app folder.
    evidence_log: str = "evidence/model-calls.jsonl"
    limits: UsageLimits = Field(default_factory=UsageLimits)
    screen: ScreenSettings = Field(default_factory=ScreenSettings)
    # The Phase 2 calls: a test plan (and its revision after feedback) and the generated test code.
    case_plan: StructuredCallSettings = Field(
        default_factory=lambda: StructuredCallSettings(max_output_tokens=STRUCTURED_OUTPUT_TOKENS["case_plan"])
    )
    submitted_email_plan: Optional[StructuredCallSettings] = None
    codegen: StructuredCallSettings = Field(
        default_factory=lambda: StructuredCallSettings(max_output_tokens=STRUCTURED_OUTPUT_TOKENS["codegen"])
    )

    @field_validator("compatible_base_url")
    @classmethod
    def _base_url(cls, value):
        return normalized_base_url(value) if value is not None else None

    @model_validator(mode="after")
    def _bind_compatible_settings(self):
        if self.provider == COMPATIBLE_PROVIDER:
            if not self.compatible_base_url or "model" not in self.model_fields_set or not self.model.strip():
                raise ValueError("Choose an explicit model and compatible_base_url for the compatible provider.")
        binding = f"{self.provider_identity}#{self.model}"
        if (self.limits_for is not None or self.provider == COMPATIBLE_PROVIDER) and self.limits_for != binding:
            self.limits = UsageLimits()
        return self

    @property
    def provider_identity(self) -> str:
        return f"{COMPATIBLE_PROVIDER}@{self.compatible_base_url}" if self.provider == COMPATIBLE_PROVIDER else self.provider

    @property
    def recipient(self) -> str:
        if self.provider == COMPATIBLE_PROVIDER:
            return str(self.compatible_base_url)
        return "Local offline test model" if self.provider == OFFLINE_PROVIDER else "Google Gemini"

    @property
    def key_name(self) -> str:
        return COMPATIBLE_KEY if self.provider == COMPATIBLE_PROVIDER else KEY_NAME

    @property
    def keyless_loopback(self) -> bool:
        if self.provider != COMPATIBLE_PROVIDER:
            return False
        host = urlsplit(self.compatible_base_url).hostname
        try:
            return ip_address(host).is_loopback
        except ValueError:
            return host == "localhost"

    @field_validator("case_plan", "codegen", mode="before")
    @classmethod
    def _keep_default_ceiling(cls, value: object, info: ValidationInfo) -> object:
        """A block in the file that sets only the thinking level keeps the default output ceiling."""
        if isinstance(value, dict):
            return {"max_output_tokens": STRUCTURED_OUTPUT_TOKENS[info.field_name], **value}
        return value

    @field_validator("daily_reset_utc")
    @classmethod
    def _check_reset_time(cls, value: str) -> str:
        match = re.fullmatch(r"(\d{2}):(\d{2})", value)
        if not match or int(match.group(1)) > 23 or int(match.group(2)) > 59:
            raise ValueError("daily_reset_utc must look like HH:MM, for example 08:00")
        return value

    @property
    def reset_hour(self) -> int:
        return int(self.daily_reset_utc[:2])

    @property
    def reset_minute(self) -> int:
        return int(self.daily_reset_utc[3:])


def load_settings(path: Optional[Path] = None) -> ModelClientSettings:
    """Read the settings file (config/model-client.json unless a path is given)."""
    config_path = path or CONFIG_PATH
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    settings = ModelClientSettings.model_validate(raw)
    if settings.provider == OFFLINE_PROVIDER:
        raise ValueError(
            f"{config_path.name}: provider \"offline\" is not allowed here; the offline test model is chosen "
            f"only by {OFFLINE_ENV}=1"
        )
    return settings


def offline_mode() -> bool:
    """True when WTA_OFFLINE_MODEL is exactly "1": the offline test model answers every call."""
    return os.environ.get(OFFLINE_ENV) == "1"


def effective_settings(path: Optional[Path] = None) -> ModelClientSettings:
    """The settings this process runs with: the file's, relabelled for the offline test model when it is on.

    Every other setting (limits, ceiling, demo mode, allowed origins) is kept, so the offline model is
    refused, reused and replayed exactly like Gemini. WTA_MODEL_SCREEN, when set, replaces the model
    screen's mode.
    """
    config_override = os.environ.get(CONFIG_ENV, "").strip()
    settings = load_settings(path if path is not None else Path(config_override) if config_override else None)
    screen_mode = os.environ.get(SCREEN_ENV, "").strip()
    if screen_mode:
        if screen_mode not in ("off", "quarantine"):
            raise ValueError(f"{SCREEN_ENV} must be \"off\" or \"quarantine\", not {screen_mode!r}")
        screen = settings.screen.model_copy(update={"mode": screen_mode})
        settings = settings.model_copy(update={"screen": screen})
    if offline_mode():
        return settings.model_copy(update={"provider": OFFLINE_PROVIDER, "model": OFFLINE_MODEL})
    return settings


@contextmanager
def desktop_credentials(settings: ModelClientSettings, key: str):
    """Use only the desktop selection for this server's lifetime, including keyless loopback."""
    global _desktop_keys
    if _desktop_keys is not None:
        raise RuntimeError("A desktop session is already active.")
    selected = {}
    if settings.provider == "gemini" and key:
        selected[KEY_NAME] = key
    elif settings.provider == COMPATIBLE_PROVIDER and key:
        selected[COMPATIBLE_KEY] = key
        selected[COMPATIBLE_KEY_URL] = settings.compatible_base_url
    _desktop_keys = selected
    try:
        yield
    finally:
        _desktop_keys = None


def get_api_key(env_path: Optional[Path] = None, *, name: str = KEY_NAME) -> Optional[str]:
    """Desktop selection only, or for the CLI, the environment followed by .env."""
    if name not in {KEY_NAME, COMPATIBLE_KEY, COMPATIBLE_KEY_URL}:
        raise ValueError("Unknown model credential setting.")
    if _desktop_keys is not None:
        return _desktop_keys.get(name)
    value = os.environ.get(name, "").strip()
    if value:
        return value
    file_path = env_path or ENV_PATH
    if file_path.is_file():
        value = (dotenv_values(file_path, interpolate=False).get(name) or "").strip()
        if value:
            return value
    return None


def key_configured(env_path: Optional[Path] = None) -> bool:
    """True when a Gemini API key is set. Safe to show: it never reveals the key."""
    return get_api_key(env_path) is not None


def compatible_key(settings: ModelClientSettings) -> Optional[str]:
    """Only release the dedicated credential to the base URL configured alongside it."""
    source = _desktop_keys if _desktop_keys is not None else os.environ
    if _desktop_keys is None and COMPATIBLE_KEY not in source and COMPATIBLE_KEY_URL not in source:
        source = dotenv_values(ENV_PATH, interpolate=False) if ENV_PATH.is_file() else {}
    binding = source.get(COMPATIBLE_KEY_URL)
    if binding and source.get(COMPATIBLE_KEY):
        try:
            if normalized_base_url(binding) == settings.compatible_base_url:
                return source[COMPATIBLE_KEY].strip() or None
        except ValueError:
            pass
    return None


def key_status(env_path: Optional[Path] = None) -> str:
    """"SET" or "UNSET", the only thing the app ever prints about the key."""
    return "SET" if key_configured(env_path) else "UNSET"
