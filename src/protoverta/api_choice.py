"""Send a model's requests to another API of the same provider.

A provider may offer several APIs and still serve a model through only some of
them. The gateway learns this from the refusal and converts the request for an
API the model has; :func:`config_for_api` is the configuration of that route.
"""

from __future__ import annotations

import threading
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
        and (client != Protocol.CHAT or config.client_profile == "copilot")
        and config.capabilities is None
        and config.provider_profiles is None
        and config.openrouter_provider is None
    )


def _profile(config: GatewayConfig, client: Protocol, translated: bool) -> str:
    if config.client_profile == "copilot":
        return "copilot"
    if not translated:
        return "strict"
    return "claude" if client == Protocol.MESSAGES else "codex"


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
        client_profile=_profile(config, client, translated),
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


class ModelApis:
    """The API of each model that is not served through the configured one.

    An API is only assumed until the provider has answered through it.
    """

    def __init__(self) -> None:
        self._apis: dict[object, Protocol] = {}
        self._assumed: set[object] = set()
        self._lock = threading.Lock()

    def get(self, model: object) -> Protocol | None:
        with self._lock:
            return self._apis.get(model) if isinstance(model, str) else None

    def is_assumed(self, model: object) -> bool:
        with self._lock:
            return isinstance(model, str) and model in self._assumed

    def assume(self, model: object, api: Protocol) -> None:
        with self._lock:
            if isinstance(model, str) and self._apis.get(model) != api:
                self._apis[model] = api
                self._assumed.add(model)

    def accepted(self, model: object, api: Protocol) -> None:
        with self._lock:
            if isinstance(model, str) and self._apis.get(model) == api:
                self._assumed.discard(model)

    def forget(self, model: object) -> None:
        with self._lock:
            if isinstance(model, str):
                self._apis.pop(model, None)
                self._assumed.discard(model)
