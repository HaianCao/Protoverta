# Shared limits and running gateways

## Sharing a limit between gateways

Every session of a launcher runs its own gateway. To keep all of them together below a provider's limit, let them use one database:

```console
protoverta ... --shared-admission-db C:/path/shared.sqlite --shared-requests 40 --shared-window 60 --shared-concurrency 5
```

In the launchers, set the same in `config.toml`. Use an absolute path so that CodexApter and ClaudApter share it:

```toml
gateway_runtime = { shared_admission_db = "C:/path/shared.sqlite", shared_requests = 40, shared_concurrency = 5 }
```

The defaults are 40 requests in 60 seconds and 5 at the same time.

- A limit applies to one provider address together with one key. It cannot know about limits across several keys or for a whole account.
- A request over the limit gets 429 with `Retry-After` and is not sent. Each retry counts as a request.
- When a provider answers 429 or 503 with `Retry-After`, all gateways wait.
- Gateways with different limits for the same key conflict: the later one gets 503 until the requests of the other have left the window.
- The database holds counts, times and a fingerprint of address and key, never the key or any content.
- Keep it on a local disk, not on a network share or in a synchronized folder. If it cannot be used, requests fail with 503.

## Token limits (Python only)

`GatewayConfig(shared_token_limit=N, shared_admission_db=..., token_counter=...)` also limits tokens per window. Before each request, the counted input plus the request's output limit are reserved; afterwards the reservation is replaced by the usage the provider reports. If none is reported, the full reservation stays.

This needs a `token_counter` that returns exact counts, and requests that state an output limit. See [counting tokens](token-counting.md#your-own-counter).

## One OpenRouter provider

OpenRouter can send each request to a different company. `--openrouter-provider SLUG` (launchers: `gateway_runtime = { openrouter_provider = "SLUG" }`) keeps all requests with one and turns fallbacks off. It works with Chat Completions at `https://openrouter.ai/api/v1`. The slugs are in OpenRouter's [provider documentation](https://openrouter.ai/docs/guides/routing/provider-selection).

## Simple retries

`--retry-attempts` (1 to 4, default 1 for none) and `--retry-max-wait` (5 seconds) repeat a request the provider refused with 429, 502, 503 or 504. [`--retry-policy`](../retries.md), which the launchers use, handles more cases and replaces both.

## When the client leaves

If the client closes its connection, the gateway stops the request to the provider and frees the slot. A client must keep its side of the connection open while it waits. Leaving a `gateway_session` block closes all connections of that gateway and waits up to two seconds for running requests.

If you pass your own transport or callbacks, they need their own time limits; the gateway cannot interrupt them.

## Keepalives

During a long pause in a translated stream, the gateway sends a sign of life every 15 seconds: a `ping` event for Messages, a comment for Chat and Responses. Pings contain no output and do not extend any time limit. They start after the first output. Same-API streams are forwarded unchanged.
