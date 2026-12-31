"""The immutable configuration of one local gateway session."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from .admission import SharedAdmission
from .capabilities import CLIENT_PROFILES, CapabilityRegistry
from .context import TokenCount
from .core import Protocol
from .error_classes import RetryPolicy
from .model_snapshot import ModelSnapshot
from .provider_profiles import ProviderProfiles
from .resources import StreamLimits, positive_number


@dataclass(frozen=True, slots=True)
class GatewayConfig:
    """Immutable configuration of one local gateway session.

    The required fields are the upstream protocol, its base URL (HTTPS, or HTTP
    on loopback), the upstream API key and the inbound token local clients must
    send. Every other field is an explicit, validated policy with a
    conservative default; see the gateway documentation for each one. Invalid
    combinations raise ``ValueError`` when the object is created.
    """

    upstream_protocol: Protocol
    upstream_base_url: str
    upstream_api_key: str = field(repr=False)
    inbound_token: str = field(repr=False)
    auth_style: str = "bearer"
    timeout: float = 300.0
    max_body_bytes: int = 8 * 1024 * 1024
    client_profile: str = "strict"
    default_max_output_tokens: int | None = None
    messages_usage_policy: str = "strict"
    upstream_reasoning: str = "provider_default"
    namespace_tools: str = "reject"
    messages_system_models: tuple[str, ...] = ()
    capabilities: CapabilityRegistry | None = None
    require_verified_capabilities: bool = False
    public_reasoning: bool = False
    tool_names: str | None = None
    reasoning_output: str = "reject"
    max_concurrent_requests: int = 16
    total_timeout: float = 3600.0
    progress_timeout: float = 300.0
    max_stream_bytes: int = 32 * 1024 * 1024
    max_stream_items: int = 1024
    max_tool_argument_bytes: int = 8 * 1024 * 1024
    client_tool_search: str = "reject"
    provider_profiles: ProviderProfiles | None = None
    shared_admission_db: str | None = None
    shared_requests: int = 40
    shared_window: float = 60.0
    shared_concurrency: int = 5
    retry_attempts: int = 1
    retry_max_wait: float = 5.0
    require_verified_routes: bool = False
    context_preflight: str = "off"
    token_counter: Callable[[dict[str, Any], Protocol], TokenCount] | None = field(
        default=None, repr=False, compare=False
    )
    token_count_mode: str = "off"
    require_current_evidence: bool = False
    evidence_max_age_days: int | None = None
    prompt_caching: str = "off"
    openrouter_provider: str | None = None
    shared_token_limit: int | None = None
    codex_model_safe_resume: bool = False
    model_snapshot: ModelSnapshot | None = field(default=None, repr=False)
    # Error-class retry (supersedes retry_attempts/retry_max_wait when set).
    retry_policy: RetryPolicy | None = None
    retry_log: Callable[[str], None] | None = field(default=None, repr=False, compare=False)
    # Resend a refused request without its optional parts (see ``adaptation``).
    adapt_requests: bool = False
    # The model of every request of a Gemini API client; those also name Google's own models.
    gemini_model: str | None = None
    # Let the CLIs show waits and final failures (see ``cli_notices``).
    cli_notices: bool = False

    def __post_init__(self) -> None:
        # Each group validates one area; they run in this fixed order, so the
        # first error reported for an invalid combination never changes.
        self._check_retry_hooks()
        self._check_model_snapshot()
        self._check_evidence_freshness()
        self._check_token_policies()
        self._check_simple_retry()
        self._check_shared_admission()
        self._check_tool_and_reasoning_policies()
        self._normalize_protocol_and_routing()
        self._check_token_quota()
        self._check_upstream_endpoint()
        self._check_limits()
        self._check_client_policies()
        self._check_capability_policies()

    def _check_retry_hooks(self) -> None:
        """Error-class retry policy and its log callback."""
        if self.retry_policy is not None and not isinstance(self.retry_policy, RetryPolicy):
            raise ValueError("retry_policy must be a RetryPolicy")
        if self.retry_log is not None and not callable(self.retry_log):
            raise ValueError("retry_log must be callable")
        if type(self.adapt_requests) is not bool:
            raise ValueError("adapt_requests must be a boolean")
        if type(self.cli_notices) is not bool:
            raise ValueError("cli_notices must be a boolean")

    def _check_model_snapshot(self) -> None:
        """The session model snapshot and Codex resume guard."""
        if self.model_snapshot is not None and (
            not isinstance(self.model_snapshot, ModelSnapshot)
            or not self.model_snapshot.matches(self.upstream_base_url, self.upstream_protocol)
        ):
            raise ValueError("model snapshot must match this gateway's exact upstream prefix and protocol")
        if type(self.codex_model_safe_resume) is not bool:
            raise ValueError("codex_model_safe_resume must be a boolean")

    def _check_evidence_freshness(self) -> None:
        """Evidence identity and age limits."""
        if (
            type(self.require_current_evidence) is not bool
            or self.evidence_max_age_days is not None
            and (type(self.evidence_max_age_days) is not int or self.evidence_max_age_days < 0)
        ):
            raise ValueError("invalid evidence identity/freshness policy")

    def _check_token_policies(self) -> None:
        """Prompt caching, token counting and context preflight."""
        if (
            self.prompt_caching not in ("off", "ephemeral")
            or self.prompt_caching != "off"
            and self.provider_profiles is None
        ):
            raise ValueError("explicit caching requires certified provider profiles")
        if self.token_count_mode not in ("off", "estimate", "native", "operator"):
            raise ValueError("invalid token count mode")
        if self.token_count_mode == "operator" and not callable(self.token_counter):
            raise ValueError("operator counting needs a configured callback")
        if self.context_preflight not in ("off", "estimate", "reject_estimate", "exact"):
            raise ValueError("invalid context preflight policy")
        if self.token_counter is not None and not callable(self.token_counter):
            raise ValueError("token_counter must be callable")
        if self.context_preflight == "exact" and self.token_counter is None:
            raise ValueError("exact context policy needs an operator token counter")

    def _check_simple_retry(self) -> None:
        """The fixed-attempt retry used without a retry policy."""
        if (
            type(self.retry_attempts) is not int
            or not 1 <= self.retry_attempts <= 4
            or not positive_number(self.retry_max_wait)
        ):
            raise ValueError("retry_attempts must be 1-4 and retry_max_wait must be finite and positive")

    def _check_shared_admission(self) -> None:
        """The shared admission database and its limits."""
        if self.shared_admission_db is not None:
            if not isinstance(self.shared_admission_db, str) or not self.shared_admission_db.strip():
                raise ValueError("shared_admission_db must be a nonempty path")
            SharedAdmission(
                self.shared_admission_db,
                "validation",
                requests=self.shared_requests,
                window=self.shared_window,
                concurrency=self.shared_concurrency,
            )

    def _check_tool_and_reasoning_policies(self) -> None:
        """Provider profiles, client tool search, reasoning and tool-name policies."""
        if self.provider_profiles is not None and not isinstance(self.provider_profiles, ProviderProfiles):
            raise ValueError("provider_profiles must be a ProviderProfiles registry")
        if self.client_tool_search not in ("reject", "function"):
            raise ValueError("client_tool_search must be reject or function")
        if not isinstance(self.public_reasoning, bool):
            raise TypeError("public_reasoning must be a boolean")
        if self.reasoning_output not in ("reject", "omit"):
            raise ValueError("reasoning_output must be reject or omit")
        if self.tool_names is None:
            object.__setattr__(self, "tool_names", "reject" if self.client_profile == "strict" else "alias")
        if self.tool_names not in {"reject", "alias"}:
            raise ValueError("tool_names must be reject or alias")

    def _normalize_protocol_and_routing(self) -> None:
        """Normalizes the upstream protocol and checks OpenRouter routing."""
        object.__setattr__(self, "upstream_protocol", Protocol(self.upstream_protocol))
        from .routing import validate_openrouter

        validate_openrouter(self)

    def _check_token_quota(self) -> None:
        """The shared per-model token quota."""
        if self.shared_token_limit is not None and (
            type(self.shared_token_limit) is not int
            or not 0 < self.shared_token_limit <= 2**63 - 1
            or self.shared_admission_db is None
            or not callable(self.token_counter)
        ):
            raise ValueError(
                "shared_token_limit requires a positive limit, dedicated shared database and exact operator token counter"
            )

    def _check_upstream_endpoint(self) -> None:
        """Upstream URL, authentication style and credentials."""
        if not isinstance(self.upstream_base_url, str) or any(
            char.isspace() or ord(char) < 32 or ord(char) == 127 for char in self.upstream_base_url
        ):
            raise ValueError("upstream_base_url must be text without whitespace or control characters")
        parsed = urlsplit(self.upstream_base_url)
        port = parsed.port
        if port is not None and port < 1:
            raise ValueError("upstream_base_url port must be between 1 and 65535")
        local_http = parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
        if (
            (parsed.scheme != "https" and not local_http)
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "upstream_base_url must be HTTPS (HTTP is allowed only for loopback), without credentials, query or fragment"
            )
        if parsed.path.rstrip("/").endswith(("/responses", "/messages", "/chat/completions")):
            raise ValueError("upstream_base_url must omit the endpoint suffix")
        if self.auth_style not in {"bearer", "x-api-key"}:
            raise ValueError("auth_style must be bearer or x-api-key")
        if not self.upstream_api_key or not self.inbound_token:
            raise ValueError("both upstream key and inbound token are required")
        if any(char in self.upstream_api_key + self.inbound_token for char in "\r\n"):
            raise ValueError("credentials cannot contain line breaks")
        if not self.inbound_token.isascii():
            raise ValueError("inbound_token must be ASCII")

    def _check_limits(self) -> None:
        """Timeouts, body and stream size limits and concurrency."""
        if (
            isinstance(self.timeout, bool)
            or not isinstance(self.timeout, int | float)
            or not math.isfinite(self.timeout)
            or self.timeout <= 0
            or type(self.max_body_bytes) is not int
            or self.max_body_bytes <= 0
        ):
            raise ValueError("timeout and max_body_bytes must be positive")
        if type(self.max_concurrent_requests) is not int or self.max_concurrent_requests <= 0:
            raise ValueError("max_concurrent_requests must be a positive integer")
        if not positive_number(self.total_timeout) or not positive_number(self.progress_timeout):
            raise ValueError("total_timeout and progress_timeout must be finite positive numbers")
        StreamLimits(self.max_stream_bytes, self.max_stream_items, self.max_tool_argument_bytes)

    def _check_client_policies(self) -> None:
        """Client profile, usage, reasoning and request-shape policies."""
        if self.client_profile not in CLIENT_PROFILES:
            raise ValueError("client_profile must be strict, codex, claude or copilot")
        if self.messages_usage_policy not in {"strict", "deferred"}:
            raise ValueError("messages_usage_policy must be strict or deferred")
        if self.upstream_reasoning not in ("provider_default", "disabled", "openrouter_disabled"):
            raise ValueError("upstream_reasoning must be provider_default, disabled or openrouter_disabled")
        if self.namespace_tools not in ("reject", "flatten"):
            raise ValueError("namespace_tools must be reject or flatten")
        if not isinstance(self.messages_system_models, tuple) or any(
            not isinstance(model, str) or not model or any(char.isspace() for char in model)
            for model in self.messages_system_models
        ):
            raise ValueError("messages_system_models must be a tuple of exact model IDs")
        if self.messages_system_models and self.upstream_protocol != Protocol.MESSAGES:
            raise ValueError("messages_system_models requires a Messages upstream")
        if self.gemini_model is not None and (not isinstance(self.gemini_model, str) or not self.gemini_model.strip()):
            raise ValueError("gemini_model must be a model ID")
        if self.default_max_output_tokens is not None and (
            isinstance(self.default_max_output_tokens, bool)
            or not isinstance(self.default_max_output_tokens, int)
            or self.default_max_output_tokens <= 0
        ):
            raise ValueError("default_max_output_tokens must be a positive integer")

    def _check_capability_policies(self) -> None:
        """The capability registry and the checks that require it."""
        if self.capabilities is not None and not isinstance(self.capabilities, CapabilityRegistry):
            raise ValueError("capabilities must be a CapabilityRegistry")
        if (
            not isinstance(self.require_verified_capabilities, bool)
            or self.require_verified_capabilities
            and self.capabilities is None
        ):
            raise ValueError("require_verified_capabilities requires a capability registry")
        if type(self.require_verified_routes) is not bool or self.require_verified_routes and self.capabilities is None:
            raise ValueError("require_verified_routes requires a capability registry")
        if (self.require_current_evidence or self.evidence_max_age_days is not None) and self.capabilities is None:
            raise ValueError("evidence identity/freshness checks require a capability registry")

    @property
    def upstream_url(self) -> str:
        base = self.upstream_base_url.rstrip("/")
        path = {Protocol.CHAT: "/chat/completions", Protocol.MESSAGES: "/messages", Protocol.RESPONSES: "/responses"}[
            self.upstream_protocol
        ]
        return base + path
