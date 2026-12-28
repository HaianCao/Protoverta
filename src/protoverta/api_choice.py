"""Send a model's requests to another API of the same provider.

A provider may offer several APIs and still serve a model through only some of
them. The gateway learns this from the refusal and converts the request for an
API the model has; :func:`config_for_api` is the configuration of that route.
"""

from __future__ import annotations

from dataclasses import replace

from .automatic_reasoning import automatic_route_reasoning
from .core import Protocol
from .gateway_config import GatewayConfig


def may_change_api(config: GatewayConfig, client: Protocol) -> bool:
    """Whether requests of ``client`` may use another API than the configured one.

    Settings that were checked for one exact API rule it out.
    """
    return (
        config.adapt_requests
        and client != Protocol.CHAT
        and config.capabilities is None
        and config.provider_profiles is None
        and config.openrouter_provider is None
    )


def config_for_api(config: GatewayConfig, client: Protocol, upstream: Protocol) -> GatewayConfig:
    """``config`` for requests of ``client`` that go to the ``upstream`` API of the same provider."""
    translated = client != upstream
    _, public_reasoning, reasoning_output = automatic_route_reasoning(client.value, upstream.value)
    return replace(
        config,
        upstream_protocol=upstream,
        # Only the Messages API takes the key in its own header.
        auth_style=(
            "bearer"
            if config.upstream_protocol == Protocol.MESSAGES and upstream != Protocol.MESSAGES
            else config.auth_style
        ),
        client_profile=("claude" if client == Protocol.MESSAGES else "codex") if translated else "strict",
        tool_names="alias" if translated else "reject",
        namespace_tools="flatten" if translated and client == Protocol.RESPONSES else "reject",
        client_tool_search=config.client_tool_search if translated else "reject",
        messages_usage_policy="deferred" if translated else "strict",
        public_reasoning=public_reasoning,
        reasoning_output=reasoning_output,
        messages_system_models=(),
        # The snapshot belongs to the configured API, which keeps answering catalog requests.
        model_snapshot=None,
    )
