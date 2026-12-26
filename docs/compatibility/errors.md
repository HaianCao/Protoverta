# Errors and limits

The gateway reports errors in the format of the client's API. Statuses and codes are listed under [HTTP API](../http-api.md#errors); this page explains what causes them and which limits apply.

## How errors are passed on

| Situation | What the client receives |
| --- | --- |
| Client and provider use the same API | The provider's own error, unchanged, also inside a stream |
| Another API, the provider refused the request | The provider's status and message in the client's format, with keys and tokens removed |
| The request cannot be converted | 422, before anything is sent to the provider |
| The provider sent an invalid answer | 502 |
| An error after part of the answer was sent | An error event in the stream, never a normal end |

Errors that would only happen again carry `x-should-retry: false`. The gateway does not switch to another model or provider, and does not repair an answer unless a [client profile](#with-a-client-profile) says so.

An error for a conversation that is too long is given the code `context_length_exceeded`, so that Codex and Claude Code compact it.

## Known features that cannot be converted

These get 422 with their own code instead of counting as a broken answer. In Python they raise `UnsupportedFeatureError`, or `UnsupportedStreamFeatureError` in a stream.

- `unsupported_feature`: a matched Messages stop sequence, and other features the target API lacks
- `unsupported_reasoning`: see [reasoning](reasoning.md)
- `policy_refusal`: a refusal or a stop by a content filter

The message never contains the refused text.

## Tool calls the request did not allow

A call to an unknown tool, a second call when only one was allowed, or no call when one was required fails with `tool_policy_violation`. With a client profile, such calls are passed on: the CLI answers them itself. The next request then names the available tools next to the CLI's refusal, so the model can correct the name.

## Limits

| Option | Default | Limits |
| --- | --- | --- |
| `--max-concurrent-requests` | 16 | Requests at the same time in this gateway. Another one waits half a second, then gets 503 with `Retry-After: 1` |
| `--timeout` | 300 s | A single wait for the network |
| `--progress-timeout` | 300 s | Time without new text or tool arguments. Keepalives and usage do not count |
| `--total-timeout` | 3600 s | The whole request |
| `--max-stream-bytes` | 32 MiB | Size of one stream |
| `--max-stream-items` | 1024 | Items in one stream |
| `--max-tool-argument-bytes` | 8 MiB | Tool arguments in one answer |

The time limits match those of Codex and Claude Code, which also give up after five minutes of silence. Models can think for minutes before the first word, so shorter limits end good answers.

A stream that is too large fails with `stream_limit`; a passed deadline is reported as `request_deadline` or `progress_timeout`. To limit requests across several gateways, see [shared limits](runtime.md).

## Chat variants on translated routes

Many OpenAI-compatible servers deviate from the Chat contract. Deviations that
lose no information are normalized; see `protoverta.chat_compat`:

| Variant | Result |
| --- | --- |
| Opening chunk without choices or model (Azure OpenAI content-filter preamble), missing `object` | Ignored |
| Optional field, tool `id`, `type`, `name` or `arguments` sent as `null` or empty | Same as omitted |
| Tool deltas without `index`, or parallel calls all sent as index 0 | Told apart by call ID |
| `finish_reason` `stop` with a tool call, or `tool_calls` with text but no call | The actual output decides |
| Tool call cut short by the output limit in a stream | Delivered, with the output-limit stop reason |
| No `[DONE]` after `finish_reason` | Complete |
| No usage | Responses omits it; `deferred` Messages output reports zero |

Without a client profile, deviations that carry data the target cannot hold,
or leave the answer incomplete, fail:

| Variant | Result |
| --- | --- |
| `finish_reason` other than `stop`, `tool_calls`, `length` (e.g. `eos`); `content_filter` | `invalid_stream`; `content_filter` is `policy_refusal` |
| Stream ends before any `finish_reason` | `invalid_stream` ("stream ended before its terminal event") |
| Text or tool data after `finish_reason` | `invalid_stream` |
| `function_call`/`audio` with a non-null value | `invalid_stream`; explicit `null` is treated as omitted |

## With a client profile

A CLI repeats its whole conversation in every request, and repeats a request
that failed. With `--client-profile codex` or `claude`, translated routes
therefore keep the text, tool calls and usage of an answer and leave the rest out:

| Variant | Result |
| --- | --- |
| Unknown events, fields, content blocks, citations, unrequested logprobs | Left out |
| Unknown `finish_reason`, `stop_sequence`, `pause_turn`, or `[DONE]` without a reason | Complete answer |
| Refusal text (Chat, Responses) | Delivered as the answer |
| Missing or repeated tool call ID, also one used earlier in the conversation | Replaced by a new ID |
| Tool name such as `functions.Read` or `read` for the declared `Read` | The declared name |
| Tool call without a name | Named `unnamed_tool`; the CLI tells the model that no such tool exists |
| Tool call written into the text as `<tool_call>`, `<function=...>`, `<invoke>`, `[TOOL_CALLS]` or special tokens | A real call, if it names a declared tool, is complete and ends the answer; otherwise text |
| `<think>...</think>` before the answer | Reasoning |
| No text and no call | 502 with `x-should-retry: true`; accepted when the same question gets another empty answer |
| Tool input that is an object, encoded twice, or not valid JSON | Object text; decoded once; passed on, and the CLI reports it to the model |
| Missing text or tool deltas in Responses, no `sequence_number` | Read from the completed items; items without `output_item.added` also pass same-protocol routes |
| A complete JSON body although a stream was requested | Converted to a stream |

An answer that stops early, an error the provider reports, `content_filter` and
a Messages `refusal` still fail, with the reason in the message.

In requests, the profile leaves out hints and provider-hosted tools, turns
unreadable history items into text, gives repeated call IDs unique ones, leaves
out blank messages, and puts a result for every call directly after the calls,
in their order. Codex compaction state and stored responses
belong to one provider and are still refused. So is Anthropic's `web_search`.

Reference: [OpenAI Responses error events](https://developers.openai.com/api/reference/resources/responses/streaming-events).

## Error-class retry policy

`GatewayConfig.retry_policy` (CLI: `--retry-policy '{"max_retries": 10, "delay_seconds": 60}'`) makes the gateway resend a request whose provider attempt failed, before the client sees the failure. It supersedes `retry_attempts`/`retry_max_wait`.

Each failed attempt is classified by `protoverta.error_classes.classify` from the HTTP status, the structured `error.type`/`error.code` and a small set of message patterns seen from real providers:

| Class | Typical signal | Retried by default |
|---|---|---|
| `rate_limit` | 429 other than a used-up allowance, `rate_limit_error` | yes, waiting as the provider asks |
| `overloaded` | 503, 529, `overloaded_error`, "no available channel" | yes |
| `server` | 500, 502, 504, `api_error` | yes |
| `network` | connection refused/reset, DNS failure, socket timeout | yes |
| `stream_interrupted` | a stream that fails or ends before any output | yes |
| `backend_mismatch` | "created under a different Azure OpenAI resource" | yes |
| `unknown` | anything not recognised below | yes; twice at most while the provider repeats the same words |
| `auth` | 401, 403, "invalid api key", "unauthorized client" | no |
| `billing` | 402, "insufficient credits/quota", 429 for a daily, weekly or monthly allowance | no |
| `model_not_found` | 404, 410, "not a valid model ID", "model … not found" | no |
| `context_length` | 413, "maximum context length" | no |
| `content_policy` | content filter, "flagged by the safety system" | no |
| `invalid_request` | other 400/422 `invalid_request_error`; 405, 415 and other statuses about the request itself | no |

Rules:

- A stream is read until it produces output. Output is never resent; a stream that fails after output reaches the client as it is.
- An upstream `x-should-retry` header wins over the class: `false` is never retried, `true` always is.
- Waits are `delay_seconds` ± `jitter` (a fraction), or what the provider asks for in `Retry-After` or in words such as "try again in 20s". A shorter time than `delay_seconds` is followed too, at least 5 seconds, and doubles with each retry up to `delay_seconds`. Retries stop after `max_retries` retries, `max_total_seconds` of waiting or the request's total deadline. A deliberate wait does not count against `progress_timeout`.
- A provider that takes a streaming request and then goes silent is asked once more. The first attempt is abandoned after 40% of `progress_timeout` (120 s by default) if not a single byte came, or after the whole `progress_timeout` if there were only comments or metadata. It is sent again without a further wait, and the second attempt gets the whole `progress_timeout` in either case, for models that are merely slow. A second silence is reported as `progress_timeout`.
- Other local deadlines and client disconnects are never retried. Cancelling the request in the client stops the wait.
- The last failure reaches the client with `x-should-retry: false`, so the client does not retry it again on top. For `give_up_window_seconds` (30 s) after giving up, further failures are answered at once: clients that resend immediately (Codex reconnects, Claude Code resending a 400 with fewer features) do not run another full cycle each.
- `retry_classes`/`no_retry_classes` add or remove classes; `skip_status` lists statuses that are never retried.
- `retry_log` (a callable) receives one line per decision with the class, status and provider message; no request content is logged.

Network retries resend a request whose generation may already have started upstream; providers can bill such attempts. Remove `network` from the retried classes where that matters.
