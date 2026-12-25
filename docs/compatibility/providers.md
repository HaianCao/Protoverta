# Providers

Protoverta works with any provider that offers Chat Completions, Anthropic Messages or Responses. Give it the provider's API prefix and name the API it speaks:

```console
protoverta --upstream-protocol chat --upstream-base-url https://provider.example/v1 --upstream-key-env PROTOVERTA_UPSTREAM_KEY --inbound-token-env PROTOVERTA_LOCAL_TOKEN
```

If a provider offers several APIs, choose the one your client speaks: nothing has to be translated then. The launchers for Codex and Claude Code find the API themselves.

## What differs between providers

Providers that copy the same API still differ in the details. These differences matter most:

- **Reasoning.** It is usually on, and often cannot be turned off: some models refuse such a request, others ignore it. Leave it at the provider's default unless you know that the model honours `disabled`. Reasoning that a client cannot show is still billed. See [reasoning](reasoning.md).
- **Context window and output limit.** The gateway does not guess them. Read them from the provider's model list or documentation and set them in your client.
- **Tools the provider runs itself**, such as web search, are rarely available outside the original API. Function tools work on every route.
- **Errors inside a stream.** Some providers answer HTTP 200 and then send an error. The client receives that error with its own status and message. See [errors](errors.md).
- **Rate limits.** Free models usually have low limits. [Retries](../retries.md) follow the waiting time a provider names.
- **Restricted clients.** Some providers accept only certain official clients and answer HTTP 401 to everything else. Protoverta does not imitate another client, so such a provider cannot be used through the gateway.

## OpenRouter

| | |
|---|---|
| API prefix | `https://openrouter.ai/api/v1` |
| APIs | Chat Completions, Responses, Messages |
| Authentication | `Authorization: Bearer` |

Models that always reason answer HTTP 400 when asked not to. Structured `reasoning_details` can hold encrypted data and are left out on translated routes. Accepted differences are listed under [OpenRouter](openrouter.md).

## NVIDIA NIM

| | |
|---|---|
| API prefix | `https://integrate.api.nvidia.com/v1` |
| APIs | Chat Completions for every chat model, Responses for some |
| Authentication | `Authorization: Bearer` |

Use Chat Completions. Its Responses endpoint accepts function tools only and refuses `web_search`, which Codex sends by default. Some models accept only certain reasoning efforts. A conversation stopped by NVIDIA's content screening fails with HTTP 422.

## Z.AI

| | |
|---|---|
| API prefix | `https://api.z.ai/api/paas/v4` (Chat Completions), `https://api.z.ai/api/anthropic` (Messages) |
| APIs | Chat Completions, Messages |
| Authentication | `Authorization: Bearer` |

The Messages endpoint refuses `tool_reference` blocks, so turn off tool search in clients that use it. The model list does not show every model; an ID from Z.AI's documentation can be used directly.
