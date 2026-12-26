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

## Requests a provider refuses

Providers support different parts of the API they copy. With `adapt_requests=True`, a request refused as invalid (HTTP 400 or 422, or an error before any output) is sent again at once without its optional parts. If that works, later requests put the parts back one at a time, so only what this model refuses stays out. The gateway keeps this in memory, per model, until it stops, and writes each step to `retry_log`.

Pictures and grouped tools are left out only as a last resort, and new pictures are tried again, because one picture may be damaged or too large. `store: false` asks the provider to keep nothing, so it is left out only when the provider names `store` as unsupported.

A provider may also answer every request that has a picture with a server error, because its picture service is down. After two such failures the request is sent without pictures. If that works, they are left out for ten minutes and then tried again. A provider that says it is busy keeps getting them.

An output limit that is too high is lowered instead: from then on when the provider names its maximum, and for one request when prompt and output together exceed the context window. When less than 2,048 tokens would be left for the answer, the client is told that the conversation is too long, so that it compacts.

Refused keys, used-up allowances, unknown models and conversations that are too long are never handled this way. The option is off by default because it changes requests; the launchers turn it on.
