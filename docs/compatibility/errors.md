# Gateway failures and resource boundaries

Translated and locally generated errors use one numeric-status classification:
invalid request, authentication, permission, not found, too large, rate limit,
overload, timeout or generic upstream failure. Recognized structured context
codes map to `context_length_exceeded`; arbitrary message text does not authorize
context classification or request changes. Unknown provider codes are not copied
into the normalized code vocabulary.

Messages uses a `type: error` envelope and Messages error types. Chat/Responses
use an `error` object, including `server_error` for generic upstream failures.
Responses SSE errors instead use the typed `error` event's top-level `code`,
`message`, `param` and monotonically increasing `sequence_number`, not the HTTP
error envelope.
When no invalid request parameter is identified, translated Responses SSE
errors use `param: null`. The optional gateway `path` names the HTTP route and
is separate from `param`; clients must not interpret a route as a field name.
HTTP statuses and allowed retry/request-ID headers are preserved. Native upstream
API errors keep their original valid JSON body and status. This normalization
does not add retries, provider/model fallback or output repair.

Translated HTTP error messages are bounded and redact known configured keys and
tokens. Raw transport/stream exception text is not exposed. Native error bodies
remain upstream-owned and are not rewritten. Keep raw diagnostics disabled and
never use private conversations as fixtures.

With a client profile and automatic tool choice, a call to an unknown tool or an
extra parallel call is passed on, because the CLI answers it itself. The next
request names the real tools beside the CLI's refusal, so the model can correct the name. So is an
answer without a call that the client required. Other
translated tool-policy violations use `tool_policy_violation` and
`feature=tool_policy`. Before headers they return 502 with
`x-should-retry: false`; after visible SSE they emit an error without a success
terminal. The gateway does not replay generation or execute the offending tool.
Errors use fixed messages without tool names or arguments. Unsatisfiable client
policies are rejected before upstream I/O with 422. See
[effective request metadata](response-metadata.md).

Unsupported reasoning before visible content returns HTTP 422 with
`unsupported_reasoning` and `x-should-retry: false`. Stream errors after content
produce an SSE error, never a successful terminal event. Socket timeouts map to
504; malformed/truncated upstream streams remain 502. No estimated token usage
is substituted to make an interrupted stream appear successful.

## Recognized but unrepresentable semantics

`UnsupportedFeatureError` (a `ConversionError` subclass) separates selected
known wire features from malformed output. It currently covers refusal,
content-filter termination, matched Messages stop-sequence termination and an
unsupported translated Chat stream-usage policy. These remain STRICT rejections,
not newly supported refusal/stop mappings or permission to bypass filtering.

For translated JSON output, or SSE before visible payload, the gateway returns
422 / `unsupported_feature` / `x-should-retry: false`. Once SSE headers/payload
are committed, it emits a protocol-correct error without a successful terminal.
`UnsupportedStreamFeatureError` is the corresponding `StreamError` subclass.
Messages must retain its own semantics; refusal text is not flattened into an
ordinary answer, except refusal text of Chat and Responses providers under a
client profile. Error messages for these categories never contain refusal text
or the matched private stop sequence. Reasoning keeps its existing separate
`unsupported_reasoning` code and strict policy.

Unknown statuses, malformed refusal field types, contradictory snapshots and
truncated streams remain invalid upstream responses (502), not automatically
recognized features. Native protocol forwarding remains unchanged. This is an
incremental taxonomy: not every older unsupported-field rejection has been
migrated to the new class. Do not infer semantics by matching exception messages.

`--max-concurrent-requests` (Python: `max_concurrent_requests`) defaults to 16
active authenticated requests per gateway. A request or connection that finds
no free slot waits up to 0.5 s for one (a client that sends its next request as
soon as a response ends would otherwise race the slot release), then receives
503 with `Retry-After: 1` without reaching upstream. Slots are released on
completion, failure or disconnect. This is local concurrency control, not a provider RPM/TPM
rate limiter and not a global limit across gateway processes.

`--timeout` (Python: `timeout`) defaults to 300 seconds and bounds socket I/O,
including client body reads. It is **not a total generation or semantic-progress
deadline**. Incomplete client body reads time out with 408. Limits must be finite
and positive; no timeout, sandbox, privilege or real user installation is altered
by the test harnesses.

Two more budgets apply to the upstream: `--total-timeout` (3600 seconds)
and `--progress-timeout` (300 seconds). The former never resets; the latter
resets for content/tool-argument progress, not pings, usage or repeated function
metadata. Deadlines cover header/body reads in the default HTTP(S) transport,
including slow-drip headers/JSON bodies, HTTP chunk-size lines, chunk terminators
and trailers. OS-rounded deadline timeouts retain non-retryable deadline codes;
a shorter socket I/O timeout keeps its transport classification. Connection establishment uses the
smaller remaining socket budget; OS DNS resolution is not forcibly cancellable.
Custom injected transports must implement bounded I/O themselves; checks around
their reads cannot interrupt arbitrary blocking Python callbacks.

The defaults are deliberately no stricter than the clients they serve: Codex
CLI's per-provider `stream_idle_timeout_ms` and Claude Code's streaming body idle
timeout are both five minutes, and neither bounds a whole stream. Hidden
reasoning can stay silent for minutes before the first visible delta, and long
outputs on slow providers can exceed ten minutes. The total budget stays finite;
shared-admission leases therefore last `total_timeout + timeout + 5` seconds.

Native routes (same protocol in and out) forward an upstream-reported stream
failure verbatim instead of replacing it with a gateway error: a Messages
`error` event, a Responses `error` or `response.failed` event, or a Chat chunk
with an `error` object. Clients keep the provider's own classification, such as
`overloaded_error`, `rate_limit_error` or `context_length_exceeded`. Only that
protocol's own epilogue may follow (Responses `response.failed` after `error`,
Chat `[DONE]`); anything else is rejected as an invalid stream. Translated routes
cannot carry the upstream error envelope verbatim, so they report the provider's
bounded, secret-redacted message with the provider's status (see
[reasoning](reasoning.md#provider-errors-inside-a-stream)); malformed streams remain
`invalid_stream`.

### Chat variants on translated routes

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

### With a client profile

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

Live route-doctor checks (`--allow-live`) record the resulting outcome, so the
provider/protocol choice can be changed before regular use.

`--max-stream-bytes` (32 MiB), `--max-stream-items` (1024), and
`--max-tool-argument-bytes` (8 MiB) bound cumulative upstream wire data, logical
items, and aggregate argument data before successful completion. These bounds
also apply to native `StreamValidator`; library `StreamTranscoder` accepts the
same Python options. Low-level direct decoders remain caller-managed.
The budget limits retained data asymptotically, not an exact process-RSS ceiling.
Oversized streams fail with `stream_limit`; explicit elapsed budgets use
`request_deadline` or `progress_timeout`. No success terminal is fabricated.
Local policy-limit failures are non-retryable before headers are sent.

Malformed enum types produce structured validation errors (422 for client
requests, 502 for upstream output). JSON recursion failures and truncated HTTP
bodies also fail explicitly; partial HTTP payload bytes are not copied into
generated error messages.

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
