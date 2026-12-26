# Reasoning

The three APIs handle a model's reasoning differently, and most of it can be read only by the provider that wrote it. By default, translated routes refuse reasoning in answers and history. Same-API routes forward it unchanged.

| Kind | Can be converted |
| --- | --- |
| Plain text: Chat `reasoning_content` or `reasoning`, Responses `reasoning_text` | Between Chat and Responses, with `public_reasoning` |
| Signed thinking (Messages), encrypted reasoning (Responses), `reasoning_details` (OpenRouter) | No |
| Reasoning summaries (Responses) | No |

Reasoning is never turned into answer text and never given a made-up signature.

## Options

| Gateway option | Python | Effect |
| --- | --- | --- |
| `--public-reasoning` | `public_reasoning=True` | Converts plain reasoning text between Chat and Responses |
| `--reasoning-output omit` | `reasoning_output="omit"` | Leaves out reasoning the client cannot read, instead of failing |
| `--upstream-reasoning` | `upstream_reasoning` | `provider_default`, `disabled` or `openrouter_disabled`: asks the provider for less reasoning |

In the library, `convert_response`, `StreamDecoder` and `StreamTranscoder` take `omit_reasoning=True`.

**Recommended:** leave the provider's default on and use `omit`. Many models always reason; some refuse a request to stop, others ignore it. The launchers do this on translated routes, and convert plain reasoning text between Chat and Responses. Use `disabled` to save tokens with a model that honours it.

Reasoning must come before the text and the tool calls of an answer. Omitted reasoning is still billed by the provider.

## When reasoning is refused

If a model reasons although the route cannot carry it, the request fails with 422 and `unsupported_reasoning`, and is not retried. When part of the answer was already sent, the stream ends with an error event.

## Provider errors inside a stream

Some providers answer HTTP 200 and then send an error, for example for a reasoning effort the model does not have. The client receives the provider's message with the provider's 4xx status, or 502 if there is none. To refuse such requests before they are sent, list the allowed efforts in a [capability record](capabilities.md#limits).

References: [OpenAI reasoning](https://developers.openai.com/api/docs/guides/reasoning), [Anthropic thinking and tools](https://platform.claude.com/docs/en/build-with-claude/thinking-tool-workflows), [OpenRouter reasoning](https://openrouter.ai/docs/guides/best-practices/reasoning-tokens).
