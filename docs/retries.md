# Retries

```{include} compatibility/errors.md
:start-after: "## Error-class retry policy"
```

## Configuration

From the command line, pass a JSON object; from Python, a {class}`protoverta.error_classes.RetryPolicy`:

```console
protoverta ... --retry-policy '{"max_retries": 10, "delay_seconds": 60, "no_retry_classes": ["network"]}'
```

```python
from protoverta.error_classes import RetryPolicy
from protoverta.server import GatewayConfig

config = GatewayConfig(..., retry_policy=RetryPolicy(max_retries=10, delay_seconds=60), retry_log=print)
```

The launchers read the same settings from the `[retry]` table of their configuration file.

## Waits and failures the user can see

Claude Code and Codex say nothing while a request is open, so a wait inside the gateway looks like a model that thinks for minutes. With `cli_notices=True`, the gateway answers with a failure the client shows as a retry, and waits for what is left when the same request comes back:

- Claude Code gets HTTP 503 with `Retry-After` (60 seconds at most) and counts down. Codex gets a `response.failed` event and shows its message with "Reconnecting…".
- The gateway still decides when and how often the provider is asked. The attempts of a request are kept in memory while the client waits.
- Only streaming requests with tools are announced, because the clients give up side requests sooner. After eight notices to Claude Code or six to Codex, further waits are silent.
- A final failure says what happened and what to do. Codex receives it as `invalid_prompt`, the one code after which it does not reconnect. Claude Code receives HTTP 422, except for 400, 404 and 413, which it handles itself. An overflowing context window is reported as before, so that the client compacts.

The option is off by default because it changes statuses; the launchers turn it on. Codex needs `stream_max_retries` of at least `protoverta.cli_notices.CODEX_STREAM_RETRIES`.

## Requests a provider refuses

Providers support different parts of the API they copy. With `adapt_requests=True`, a request refused as invalid (HTTP 400 or 422, or an error before any output) is sent again at once without its optional parts. If that works, later requests put the parts back one at a time, so only what this model refuses stays out. The gateway keeps this in memory, per model, until it stops, and writes each step to `retry_log`. Call IDs in the history that the provider refuses, for example after switching providers, are replaced.

Pictures and grouped tools are left out only as a last resort, and new pictures are tried again, because one picture may be damaged or too large. `store: false` asks the provider to keep nothing, so it is left out only when the provider names `store` as unsupported.

A provider may also answer every request that has a picture with a server error, because its picture service is down. After two such failures the request is sent without pictures. If that works, they are left out for ten minutes and then tried again. A provider that says it is busy keeps getting them.

An output limit that is too high is lowered instead: from then on when the provider names its maximum, and for one request when prompt and output together exceed the context window. When less than 2,048 tokens would be left for the answer, the client is told that the conversation is too long, so that it compacts.

Refused keys, used-up allowances, unknown models and conversations that are too long are never handled this way. The option is off by default because it changes requests; the launchers turn it on.

## Models offered through another API

A provider may have several APIs and serve a model through only some of them. When its refusal says so, for example "This model does not support the messages API, please use any of: chat_completions", the gateway converts the request for an API the model has, sends it there and uses that API for the model until the gateway stops. If no other API works, the client gets the first refusal, without a wait. When the provider names the only API of the model and refuses the key there, the client gets that reason instead.

This is part of `adapt_requests` and applies to Messages and Responses clients. It is off with a capability registry, provider profiles or `openrouter_provider`, because those are checked for one exact API.
