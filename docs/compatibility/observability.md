# Diagnostics

Diagnostics show how requests went, never what was in them. They are off by default.

## One line per request

`--diagnostics` writes one JSON line per request to stderr:

```json
{"request_id":"0123456789abcdef0123456789abcdef","protocol":"responses","upstream_protocol":"chat","status":200,"outcome":"success","duration_ms":18,"streaming":true}
```

It can also contain the time until the first output and the reported input, output and cache tokens. A missing value was not reported; it does not mean zero.

- `status` is the HTTP status, `outcome` how the request really ended. A stream can start with 200 and still fail, for example with `invalid_stream`, `stream_limit` or `timeout`.
- `request_id` is new for every request. The client gets it in the header `X-Protoverta-Request-ID`, also when diagnostics are off.
- Prompts, answers, reasoning, tool data, keys, addresses, model names and error texts are never recorded.

In Python, pass `observer=` to `serve` or `gateway_session` to receive the records. The function runs inside the request, so it must be fast and safe to call from several threads.

## In the launchers

```toml
gateway_runtime = { diagnostics_dir = "diagnostics" }
```

The folder is relative to `config.toml`. Each session writes one file, and **Recorded sessions** on the setup page shows the latest. A file holds up to 1,024 requests or 1 MiB, and the 32 newest files are kept. If writing fails or is slow, the session goes on, and the report says how many records are missing. Turning diagnostics off does not delete existing files.
