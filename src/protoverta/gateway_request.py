"""Turn a client's request into the one the provider receives, and the answer back.

:func:`prepare_request` adapts and converts a decoded request.
:meth:`PreparedRequest.check` then applies the preflight policies, still before
anything is sent. Both report a problem as a :class:`ConversionError`.
"""

from __future__ import annotations

import copy
import hashlib
from collections import deque
from dataclasses import dataclass
from typing import Any

from .capabilities import provider_prefix, request_features, route_policies
from .cli_requests import clean_codex_request, conversation_call_ids, prepare_claude_request
from .context import assess_context
from .core import ConversionError, Protocol, convert_request
from .errors import UnsupportedFeatureError
from .evidence_identity import evidence_options
from .formats import decode_output_format
from .gateway_config import GatewayConfig
from .harness_controls import guard_codex_closed_resume
from .json_wire import encode_json
from .lenient_stream import LenientDecoder
from .logprobs import requested
from .namespaces import NamespaceMap
from .profiles import prepare_codex_request
from .prompt_cache import CacheCheckpoint
from .response_context import restore_request_context
from .routing import apply_openrouter
from .streaming import Delta, DeltaTransform
from .token_quota import SharedTokenQuota, input_reserve, output_reserve
from .tool_names import ToolNameMap
from .tool_policy import BoundToolPolicy, normalize_tool_policy
from .tool_search import ClientToolSearchMap

Body = dict[str, Any]


def apply_upstream_reasoning(payload: dict[str, Any], protocol: Protocol, policy: str) -> dict[str, Any]:
    """Apply an explicit operator override after conversion, without hiding output.

    provider_default leaves the request untouched. Disabled policies override any
    request-level effort/budget; unsupported models must return their own error.
    OpenRouter's vendor extension is opt-in, never inferred from the hostname.
    """
    if policy == "provider_default":
        return payload
    if policy not in ("disabled", "openrouter_disabled"):
        raise ValueError("invalid upstream reasoning policy")
    outbound = dict(payload)
    for key in ("reasoning", "reasoning_effort", "thinking"):
        outbound.pop(key, None)
    if protocol == Protocol.MESSAGES:
        outbound["thinking"] = {"type": "disabled"}
        if "output_config" in outbound:
            if not isinstance(outbound["output_config"], dict):
                raise ConversionError("output_config must be an object")
            output_config = dict(outbound["output_config"])
            output_config.pop("effort", None)
            if output_config:
                outbound["output_config"] = output_config
            else:
                outbound.pop("output_config")
    elif policy == "openrouter_disabled":
        outbound["reasoning"] = {"enabled": False}
    elif protocol == Protocol.CHAT:
        outbound["reasoning_effort"] = "none"
    else:
        outbound["reasoning"] = {"effort": "none"}
    return outbound


@dataclass(slots=True)
class PreparedRequest:
    """One request after conversion, with what is needed to restore its answer."""

    config: GatewayConfig
    protocol: Protocol
    streaming: bool
    compact: bool
    text_logprobs: bool
    #: The client's request as its Responses answer has to repeat it.
    response_request: Body
    #: The client's request after the CLI and tool adaptations.
    client_request: Body
    #: What the provider receives, and the same before provider profiles.
    outbound: Body
    semantic_outbound: Body
    tool_name_map: ToolNameMap | None = None
    namespace_map: NamespaceMap | None = None
    search_map: ClientToolSearchMap | None = None
    tool_policy: BoundToolPolicy | None = None
    cache_active: bool = False
    token_quota: SharedTokenQuota | None = None
    token_amount: int = 0

    @property
    def translated(self) -> bool:
        return self.protocol != self.config.upstream_protocol

    @property
    def max_top_logprobs(self) -> int | None:
        limit: int | None = self.outbound.get("top_logprobs") if self.text_logprobs else None
        return limit

    # -- Before sending ------------------------------------------------------

    def _translate(self) -> None:
        """Convert ``client_request`` to the upstream protocol."""
        config, protocol, target = self.config, self.protocol, self.config.upstream_protocol
        payload = self.client_request
        codex = config.client_profile in ("codex", "copilot") and protocol == Protocol.RESPONSES
        cache = CacheCheckpoint()
        if config.prompt_caching == "ephemeral":
            payload = cache.prepare(payload, protocol, config)
            self.cache_active = cache.hint is not None
        if codex:
            payload = clean_codex_request(payload, target, search=config.client_tool_search == "function")
        elif config.client_profile in ("claude", "copilot") and protocol == Protocol.MESSAGES:
            payload = prepare_claude_request(payload, target)
        if protocol == Protocol.RESPONSES and config.client_tool_search == "function":
            self.search_map = ClientToolSearchMap()
            payload = self.search_map.prepare(payload)
        logical_tools = (
            self.search_map.snapshot_tools()
            if self.search_map is not None and self.search_map.enabled
            else copy.deepcopy(payload.get("tools") or [])
        )
        mid_system = target == Protocol.MESSAGES and payload.get("model") in config.messages_system_models
        if protocol == Protocol.RESPONSES and config.namespace_tools == "flatten":
            self.namespace_map = NamespaceMap()
            payload = self.namespace_map.prepare(payload)
        if config.tool_names == "alias":
            self.tool_name_map = ToolNameMap()
            payload = self.tool_name_map.prepare(payload, protocol)
        report = self.response_request
        if codex:
            payload = prepare_codex_request(
                payload,
                target,
                default_max_output_tokens=config.default_max_output_tokens,
                messages_mid_system=mid_system,
                public_reasoning=config.public_reasoning,
            )
            # Report the output cap this profile introduced, never a provider default.
            if report.get("max_output_tokens") is None and payload.get("max_output_tokens") is not None:
                report["max_output_tokens"] = payload["max_output_tokens"]
        payload, choice, parallel = normalize_tool_policy(payload, protocol)
        if protocol == Protocol.RESPONSES:
            report["tools"] = logical_tools
            if report.get("tool_choice") is None:
                report["tool_choice"] = choice
            if report.get("parallel_tool_calls") is None:
                report["parallel_tool_calls"] = parallel
        self.client_request = payload
        outbound = convert_request(
            payload,
            protocol,
            target,
            messages_mid_system=mid_system,
            public_reasoning=config.public_reasoning,
            text_logprobs=self.text_logprobs,
            responses_penalties=config.provider_profiles is not None
            and config.provider_profiles.supports_responses_penalties(
                config.upstream_base_url, target, payload.get("model")
            ),
            arrange_history=config.client_profile != "strict",
        )
        # The request to the provider is known here: without a setting for structured output, the
        # text is unconstrained.
        if protocol == Protocol.RESPONSES and decode_output_format(outbound, target) is None:
            report["text"] = {"format": {"type": "text"}}
        self.outbound = cache.restore(outbound) if config.prompt_caching == "ephemeral" else outbound

    def _bind_tool_policy(self) -> None:
        """Check the provider's calls against what this request allows."""
        self.tool_policy = BoundToolPolicy(
            self.outbound,
            self.config.upstream_protocol,
            client_checks_calls=self.config.client_profile != "strict",
        )
        if not self.tool_policy.allowed:
            # No tools are sent, so tool settings are left out too: some models refuse them. Calls
            # are refused locally.
            self.outbound.pop("tool_choice", None)
            self.outbound.pop("parallel_tool_calls", None)
        if self.protocol == Protocol.RESPONSES:
            for key in ("temperature", "top_p", "top_logprobs"):
                if self.outbound.get(key) is not None:
                    self.response_request[key] = self.outbound[key]

    def check(self) -> dict[str, str]:
        """Apply the preflight policies; returns headers about the context window."""
        self._check_capabilities()
        headers = self._assess_context()
        self._account_tokens()
        return headers

    def _check_capabilities(self) -> None:
        config, target = self.config, self.config.upstream_protocol
        registry = config.capabilities
        if registry is None:
            return
        base_url, model = config.upstream_base_url, self.outbound.get("model")
        verified = config.require_verified_capabilities
        registry.preflight(base_url, target, self.outbound, require_verified=verified)
        if self.semantic_outbound is not self.outbound:
            registry.preflight(base_url, target, self.semantic_outbound, require_verified=verified)
        extra = ({"prompt_caching"} if self.cache_active else set()) | ({"compaction"} if self.compact else set())
        for feature in sorted(extra, reverse=True):
            registry.assess(base_url, target, model, {feature}).require(verified=verified)
        registry.assess_route(
            base_url,
            target,
            model,
            request_features(self.client_request, self.protocol)
            | request_features(self.outbound, target)
            | request_features(self.semantic_outbound, target)
            | extra,
            source_protocol=self.protocol,
            streaming=self.streaming,
            client_profile=config.client_profile,
            policies=route_policies(config),
            **evidence_options(config),
        ).require(
            verified=config.require_verified_routes
            or config.require_current_evidence
            or config.evidence_max_age_days is not None
        )

    def _assess_context(self) -> dict[str, str]:
        config = self.config
        if config.context_preflight == "off" or self.compact:
            return {}
        record = (
            config.capabilities.lookup(config.upstream_base_url, config.upstream_protocol, self.outbound.get("model"))
            if config.capabilities
            else None
        )
        return assess_context(
            self.outbound,
            config.upstream_protocol,
            record.context_window_tokens if record else None,
            policy=config.context_preflight,
            counter=config.token_counter,
        ).headers()

    def _account_tokens(self) -> None:
        """Find the shared token quota and what this request has to reserve."""
        config, model = self.config, self.outbound.get("model")
        if config.shared_token_limit is None:
            return
        if self.compact:
            raise ConversionError("token quota cannot account for opaque compaction input")
        if not isinstance(model, str) or not model:
            raise ConversionError("token quota requires an exact model ID")
        self.token_amount = input_reserve(config, self.outbound).tokens + output_reserve(
            self.semantic_outbound, config.upstream_protocol
        )
        if config.shared_admission_db is None:  # GatewayConfig requires one with a token limit.
            raise ConversionError("token quota requires a shared admission database")
        self.token_quota = SharedTokenQuota(
            config.shared_admission_db,
            provider_prefix(config.upstream_base_url) + "\0" + config.upstream_api_key,
            model,
            limit=config.shared_token_limit,
            window=config.shared_window,
            lease=config.total_timeout + config.timeout + 5,
        )

    def encode(self, session_id: str) -> bytes:
        """The request body to send."""
        self.outbound = apply_openrouter(self.outbound, self.config.openrouter_provider, session_id)
        if self.streaming and self.config.upstream_protocol == Protocol.CHAT and self.translated:
            self.outbound["stream_options"] = {"include_usage": True}
        return encode_json(self.outbound)

    # -- After the answer ----------------------------------------------------

    def lenient_decoder(self, empty_answers: deque[bytes]) -> LenientDecoder | None:
        """The reader for a CLI's answer; None where the strict one applies.

        ``empty_answers`` remembers the requests that got an empty answer. Asked
        again, the model may really have nothing to add.
        """
        config, outbound = self.config, self.outbound
        if not self.translated or config.client_profile == "strict" or self.text_logprobs:
            return None
        history = outbound.get("messages") or outbound.get("input")
        # The last entry and the length identify it; a CLI may vary its system prompt.
        asked = [outbound.get("model"), len(history), history[-1:]] if isinstance(history, list) else history
        question = hashlib.sha256(encode_json(asked)).digest()
        policy = self.tool_policy
        schemas: dict[str, Any] = {}
        for tool in outbound.get("tools") or []:
            definition = tool.get("function") if config.upstream_protocol == Protocol.CHAT else tool
            if isinstance(definition, dict):
                schema = definition.get("parameters", definition.get("input_schema"))
                schemas[str(definition.get("name"))] = schema
        return LenientDecoder(
            config.upstream_protocol,
            public_reasoning=config.public_reasoning,
            omit_reasoning=config.reasoning_output == "omit",
            model=str(outbound.get("model") or ""),
            tool_names=[] if policy is None or policy.choice == "none" else [name for _, name in policy.allowed],
            tool_schemas=schemas,
            allow_empty=question in empty_answers,
            on_empty=lambda: empty_answers.append(question),
            used_call_ids=conversation_call_ids(self.response_request, outbound),
        )

    def restore(self, result: Body) -> Body:
        """Undo the tool adaptations in a converted answer."""
        if self.tool_name_map is not None:
            result = self.tool_name_map.restore(result, self.protocol)
        result = self.namespace_map.restore(result) if self.namespace_map else copy.deepcopy(result)
        if self.search_map is not None:
            result = self.search_map.restore(result)
        if self.protocol == Protocol.RESPONSES:
            if self.config.codex_model_safe_resume:
                guard_codex_closed_resume(result, streaming=self.streaming)
            result = restore_request_context(result, self.response_request)
        return result

    def delta_transform(self) -> DeltaTransform | None:
        """What to change in each piece of a translated stream."""
        config = self.config
        profile = (
            config.provider_profiles.stream_delta_restorer(
                config.upstream_base_url, config.upstream_protocol, self.outbound.get("model")
            )
            if config.provider_profiles is not None and self.translated
            else None
        )
        search = self.search_map.stream_delta if self.search_map is not None else None
        if profile is None or search is None:
            return profile or search

        def both(delta: Delta) -> list[Delta]:
            return [search(item) for item in profile(delta)]

        return both


def _check_shape(config: GatewayConfig, payload: Body, protocol: Protocol, *, query: str, compact: bool) -> None:
    """Refuse what this route cannot do for any provider."""
    streaming = payload.get("stream", False)
    if compact and config.upstream_protocol != Protocol.RESPONSES:
        raise UnsupportedFeatureError("compaction")
    if compact and (streaming or query):
        raise ConversionError(
            "compaction requires a native non-streaming Responses upstream; opaque state cannot be translated"
        )
    if not isinstance(streaming, bool):
        raise ConversionError("stream must be a boolean")
    if protocol == config.upstream_protocol:
        return
    if streaming and protocol == Protocol.MESSAGES and config.messages_usage_policy == "strict":
        raise ConversionError(
            "incremental Messages output requires input usage before the first event; this route cannot provide it"
        )
    claude_beta = (
        config.client_profile in ("claude", "copilot") and protocol == Protocol.MESSAGES and query == "beta=true"
    )
    if query and not claude_beta:
        raise ConversionError("query parameters cannot be translated between protocols")


def prepare_request(
    config: GatewayConfig, payload: Body, protocol: Protocol, *, query: str = "", compact: bool = False
) -> PreparedRequest:
    """Adapt and convert one decoded request; ``payload`` may be changed."""
    _check_shape(config, payload, protocol, query=query, compact=compact)
    translated = protocol != config.upstream_protocol
    prepared = PreparedRequest(
        config=config,
        protocol=protocol,
        streaming=payload.get("stream", False),
        compact=compact,
        text_logprobs=requested(payload, protocol),
        response_request=copy.deepcopy(payload) if translated else dict(payload),
        client_request=payload,
        outbound=payload,
        semantic_outbound=payload,
    )
    if translated:
        prepared._translate()
    if not compact:
        prepared.outbound = apply_upstream_reasoning(
            prepared.outbound, config.upstream_protocol, config.upstream_reasoning
        )
    prepared.semantic_outbound = prepared.outbound
    if config.provider_profiles is not None:
        prepared.outbound = config.provider_profiles.apply(
            config.upstream_base_url, config.upstream_protocol, prepared.outbound
        )
    if translated:
        prepared._bind_tool_policy()
    return prepared
