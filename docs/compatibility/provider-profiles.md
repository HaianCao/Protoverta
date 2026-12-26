# Provider profiles

A provider profile changes how requests to one exact model are written, for providers that use other field names or need a default value. Profiles are optional, and none are built in.

Load a file with `--provider-profiles-file FILE`, in Python with `provider_profiles=ProviderProfiles.load(path)`, or in a launcher with `gateway_runtime = { provider_profiles_file = "profiles.json" }`.

```json
{
  "schema_version": 1,
  "profiles": [
    {
      "base_url": "https://provider.example/v1",
      "protocol": "chat",
      "model": "exact-model-id",
      "checked_at": "2026-12-01",
      "evidence": "Link to the provider's documentation",
      "chat_token_field": "max_tokens",
      "token_budget_semantics": "completion_total",
      "sampling_defaults": {"temperature": 0.7}
    },
    {
      "kind": "generation",
      "base_url": "https://provider.example/v1",
      "protocol": "messages",
      "model": "another-model-id",
      "checked_at": "2026-12-01",
      "evidence": "Link to the provider's documentation",
      "sampling_defaults": {"temperature": 0.7, "top_p": 0.9}
    }
  ]
}
```

There can be one profile per address, API and model. `checked_at` and `evidence` are required, so that you can later see why a setting is there.

## Fields of a Chat profile

| Field | Meaning |
| --- | --- |
| `chat_token_field` | `max_tokens` or `max_completion_tokens`: the name the provider expects for the output limit |
| `token_budget_semantics` | `completion_total`: confirms that this limit includes reasoning tokens |
| `sampling_defaults` | See below |
| `reasoning_field`, `reasoning_values`, `reasoning_semantics` | Where the provider expects the reasoning effort, and its value for each level. `reasoning_semantics` is `effort_equivalent` |
| `parameter_aliases` | Other names for the parameters of a tool, for a provider that refuses certain names |
| `prompt_cache_semantics` | Support for a cache marker; see [prompt caching](token-counting.md#prompt-caching) |

Example for a provider with its own reasoning field:

```json
{
  "reasoning_field": "thinking.level",
  "reasoning_values": {"low": 1, "medium": 2, "high": 3},
  "reasoning_semantics": "effort_equivalent"
}
```

Each level needs a value of its own. Levels that are not listed are refused.

`parameter_aliases` has the form `{"tool": {"original": "replacement"}}`. It renames the parameters in the tool's definition and calls, and restores them in the answer.

## Fields of a generation profile

A profile with `"kind": "generation"` works for all three APIs.

| Field | Meaning |
| --- | --- |
| `sampling_defaults` | `temperature` and `top_p` to send when the request has none. A value in the request always wins, also zero |
| `responses_penalties` | `true` allows `frequency_penalty` and `presence_penalty` for a Responses provider that supports them |

Profiles also apply on same-API routes.
