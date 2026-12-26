# Counting tokens and prompt caching

## Counting endpoints

`POST /v1/messages/count_tokens` and `POST /v1/responses/input_tokens` answer when `--token-count-mode` is set:

| Mode | Result |
| --- | --- |
| `off` (default) | 422 |
| `native` | Asks the provider's own counting endpoint. Works with Messages and Responses providers; Chat has none |
| `estimate` | The size of the request in bytes, which is usually well above the real number of tokens. Requests with images or documents are refused |

The header `X-Protoverta-Count-Category` says `exact` or `estimate`. Many clients do not read it, so use `estimate` only if a rough number is good enough.

## Checking the context window first

`--context-preflight` compares a request with the model's context window before sending it:

| Mode | Behaviour |
| --- | --- |
| `off` (default) | No check |
| `estimate` | The result is reported in `X-Protoverta-Context-*` headers; nothing is refused |
| `reject_estimate` | 422 if the request looks too long, or if this cannot be determined |

The check needs the model's `context_window_tokens` in a [capability record](capabilities.md#limits) and an output limit in the request. Because the estimate is usually too high, `reject_estimate` can refuse requests that would have fitted.

## Your own counter

In Python, `GatewayConfig(token_counter=...)` takes a function that returns `TokenCount(..., exact=True)`. It enables `token_count_mode="operator"`, `context_preflight="exact"` and [token limits](runtime.md#token-limits-python-only). `ModelTokenCounter` builds one from your own renderer and encoder for one model. The function must count everything, including tools and the system prompt, and must limit its own running time. Protoverta contains no tokenizer.

## Prompt caching

On same-API routes, cache hints are forwarded unchanged. On translated routes they are left out by the client profiles and refused in strict mode, with one exception: `--prompt-caching ephemeral` passes on the marker at the end of the system prompt, from Messages to a Chat provider that supports the same marker.

The provider needs a [profile](provider-profiles.md) with `"prompt_cache_semantics": "anthropic_ephemeral_system_end"`, and only the last block of the system prompt may be marked. Whether the cache was used is shown in the reported usage.

References: [Responses token counts](https://developers.openai.com/api/docs/guides/token-counting), [Messages token counts](https://platform.claude.com/docs/en/build-with-claude/token-counting).
