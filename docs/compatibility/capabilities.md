# Capability records

A provider's model list does not say what a model can do through a given API. In a capability record you write down what you know about one exact model. The gateway then refuses requests the model cannot handle before they are sent, with a clear error instead of the provider's.

Records are optional. Nothing is guessed from a model's name.

## The file

```json
{
  "schema_version": 2,
  "models": [{
    "base_url": "https://provider.example/v1",
    "protocol": "chat",
    "model": "exact-model-id",
    "features": {"text": true, "streaming": true, "tools": true, "images": false},
    "context_window_tokens": 131072,
    "max_output_tokens": 16384,
    "reasoning_efforts": ["low", "high"],
    "checked_at": "2026-12-01",
    "evidence": "Where you know this from: a documentation page or a test"
  }]
}
```

Start the gateway with `--capabilities-file FILE`, or set `capabilities_file` for a provider in the launchers' `config.toml`.

- A record applies to exactly this address, API and model ID.
- A feature is `true`, `false`, or left out for "unknown". Requests that need a `false` feature are refused.
- With `--require-verified-capabilities`, unknown features are refused as well.
- Records do not expire. Update them when the provider changes.

**Features:** `text`, `streaming`, `tools`, `forced_tool_choice`, `strict_tools`, `custom_tools`, `hosted_tools`, `images`, `image_tool_results`, `documents`, `audio`, `video`, `json_object`, `json_schema`, `strict_json_schema`, `reasoning_effort`, `public_reasoning`, `temperature`, `top_p`, `frequency_penalty`, `presence_penalty`, `stop_sequences`, `text_logprobs`, `mid_conversation_system`, `prompt_caching`, `compaction`.

A record does not switch anything on: a feature Protoverta cannot convert stays refused.

## Limits

`max_output_tokens` and `reasoning_efforts` refuse requests above the maximum or with another effort; the request is not adjusted. `context_window_tokens` is used by the [check of the context window](token-counting.md#checking-the-context-window-first). These fields need `schema_version` 2 or higher.

## In Python

```python
from protoverta import CapabilityRegistry

registry = CapabilityRegistry.load("capabilities.json")
report = registry.preflight(
    "https://provider.example/v1",
    "chat",
    {"model": "exact-model-id", "stream": True, "messages": [{"role": "user", "content": "Hello"}]},
)
print(report.supported, report.unknown, report.unsupported)
```

The gateway takes the registry as `GatewayConfig(capabilities=registry)`.

## Testing a route with `doctor`

A **route** is the way from a client's API through Protoverta to one model. The launchers can test one:

```console
codex-ca doctor -p PROVIDER -m MODEL --allow-live --report report.json
claude-ca doctor -p PROVIDER -m MODEL --allow-live --check tools --check streaming_tools
```

It sends up to eight short requests, which may cost money; without `--allow-live` it sends none. The checks are `text`, `streaming`, `tools`, `streaming_tools`, `tool_result` and `history_replay`. The gateway must be in use for this provider.

`--report` writes what worked into a new file with `schema_version` 3, under `routes`. A failed check is left out, because the cause may be the network or the key. To use the report, set it as `capabilities_file`.

## Allowing tested routes only

| Gateway option | Launcher (`gateway_runtime`) | Refuses |
| --- | --- | --- |
| `--require-verified-routes` | `require_verified_routes` | Routes without a record |
| `--require-current-evidence` | `require_current_evidence` | Records made with another version of Protoverta or other profiles |
| `--evidence-max-age-days N` | `evidence_max_age_days` | Records older than N days |

A route record matches the address, API, model, client API, streaming, client profile and conversion options exactly. In Python, `route_policies(config)` returns the options to record.
