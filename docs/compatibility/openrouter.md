# OpenRouter

API prefix `https://openrouter.ai/api/v1`; it offers all three APIs. Current results by model are under [tested providers](providers.md).

## Reasoning

Many models on OpenRouter reason by default. To ask for no reasoning, use `--upstream-reasoning openrouter_disabled`, which sends `reasoning: {"enabled": false}` on Chat and Responses, or `thinking: {"type": "disabled"}` on Messages. Models that always reason may refuse it. The launchers choose a setting automatically; see [reasoning](reasoning.md).

## Accepted differences

OpenRouter's answers differ from the original APIs in ways that lose nothing. These are accepted, also without a client profile:

- Chat repeats its last, empty choice together with the usage.
- Completed Chat `tool_calls` carry an `index`, which must match the position of the call.
- Responses events come without an `event:` name, and one `[DONE]` follows the final event.
- Messages tool calls carry `caller: {"type": "direct"}`.
- Reasoning and citation fields are present but empty.

Wrong positions, conflicting names, or data after the end are still errors.

References: [reasoning controls](https://openrouter.ai/docs/guides/best-practices/reasoning-tokens).
