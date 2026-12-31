# Changelog

All notable changes to Protoverta are listed here. Each version is published
as a GitHub release with a wheel, an sdist and `SHA256SUMS`. Versions before
0.3.0 were previews (`0.3.0aN`). The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [0.6.1] - 2026-12-31

### Fixed
- A request far above the size limit gets the answer that says so. The connection used to break
  before a client on Linux or macOS had read it.

## [0.6.0] - 2026-12-31

GitHub Copilot CLI and Google Antigravity CLI can use any provider, and incomplete answers of
providers are completed instead of failing or losing a part.

### Added
- With `adapt_requests`, a model that the provider serves only through another of its
  APIs works without a change of settings: the gateway converts the request for that API
  and remembers it for the model.
- Client profile `copilot` for GitHub Copilot CLI, which speaks all three protocols. With
  `cli_notices`, waits stay inside the gateway and a final failure is shown once, in plain words.
- Clients of the Gemini API, such as Google Antigravity CLI, can use any provider: the gateway
  answers `generateContent` and `streamGenerateContent`. `gemini_model` sets the model of
  every request.

### Fixed
- The route checks behind the launchers' `doctor` command no longer fail every model that
  reasons before it answers.
- A Responses stream whose reasoning items have no status, as with OpenAI, can be translated
  for a client that is not shown the reasoning.
- An emoji that a provider cut in half between two events no longer fails the whole answer;
  the halves are joined. Half an emoji in the history of a CLI no longer blocks the
  conversation when the provider has the same API as the CLI.
- An answer ends about 0.1 seconds sooner: the gateway no longer waits for a helper thread
  before it closes the connection.
- With `adapt_requests`, a broken stream in the client's own API is explained instead of
  reported as `StreamError`.
- A conversation goes on after switching to a provider that refuses the call IDs, blank
  text or system messages in its history: they are replaced or left out once refused.
- A refusal that says the model is not offered through the API in use is reported at
  once instead of after two retries.
- Codex and Claude Code accept answers in their own API from providers that leave out
  parts of it: the ID, status or token total of the final response, usage details, event
  names, sequence numbers, or the end of an item. Codex used to ask up to nine times for
  an answer it already had. `protoverta.native_answer.AnswerCompleter` adds the parts.
  Blocks and items without a usable number, content placed in the start of a block, and a
  missing last event are repaired as well.
- A finished answer counts as finished when the connection then breaks or stays open, and
  answers that a proxy compressed unasked are read.
- `input_tokens` is never negative when a provider reports cached tokens without a total.
- Codex no longer rejects a finished answer when the provider reports cache writes but no
  cache reads: `input_tokens_details` always has `cached_tokens`.
- An account without credit is reported as that, also when the provider answers 401 or 403.
  It used to be reported as a refused key.
- A Codex conversation goes on after switching to a stricter Responses provider, also when its history
  holds freeform, shell or tool search calls, or a call whose input the model wrote as broken JSON.
- A conversation goes on when the provider says that earlier reasoning or items belong to another
  provider or account: after one repeated request they are left out.
- A provider that answers 415 to a picture gets the request without it. A lowered output limit also lowers
  the thinking budget, and a request that is nested very deeply no longer fails the adaptation.
- A Codex conversation with a goal goes on when the provider refuses the goal in its history: it
  is sent as text instead.
- A model that calls a tool that does not exist is told the real names on every route, also when the
  provider has the same API as the CLI and in the launchers' Direct mode.
- A tool call or text that only the final event of a Responses stream holds is no longer lost, and no
  call runs twice. A Chat Completions stream that repeats the whole message in its last chunk no longer
  shows the text twice.
- A Chat Completions call to a tool without parameters gets the empty input that some providers leave out.
- An answer that reached the output limit in the middle of a tool call keeps its text.
- Parallel Chat Completions calls stay apart when the server sends neither their number nor their ID.
- A whole JSON answer in the client's own API is completed like a stream: missing IDs, and input sent as an object.

## [0.5.0] - 2026-12-26

Long conversations keep working on providers that support only part of an API, and the
user sees why a request waits or fails.

### Added
- `GatewayConfig.cli_notices` (off by default): Claude Code and Codex show each wait
  before a retry with its reason and length, and final failures say in plain words
  what happened and what to do.
- `GatewayConfig.adapt_requests` (off by default): a request the provider refuses
  as invalid is sent again without its optional parts, and the gateway learns per
  model which of them to leave out. `protoverta.adaptation.RequestAdapter` offers
  the same to other HTTP clients.
- `convert_request(..., arrange_history=True)` and
  `convert_response(..., messages_usage_policy="deferred")` give library users the
  policies of the client profiles.
- PDFs in tool results are converted between Messages and Responses, up to 32 MiB.

### Changed
- `protoverta.server` is split into `gateway_config`, `gateway_request` and
  `gateway_handler`, and still exports its public names. `protoverta.retry.RetryRun`
  is the retry loop the launchers use.
- The client profiles send effort `xhigh` and `max` as `high`, and `minimal` as
  `low`. They leave out hints without a counterpart.
- Responses output keeps text that follows a tool call, in order.
- Requests to providers carry the name `Protoverta/<version>`. Firewalls of several
  providers block Python's default name, which looked like a rejected key.
- The documentation is shorter and grouped by topic.
- Large requests take less time and memory while the gateway adapts them.

### Removed
- `automatic_reasoning.automatic_reasoning`. Use `automatic_route_reasoning`, which
  the launchers use.

### Fixed

**Conversations with a client profile**

- One item the target cannot read no longer blocks the rest of the conversation:
  pictures and PDFs, broken, interrupted or repeated tool calls, a remark between a
  call and its result, citations, web search results, thinking of another model,
  and later instructions from Codex.
- Tool results are sent in the order of their calls. Many models mixed up parallel
  results without any error.
- A tool call written as text becomes a real call, `<think>` sections become
  reasoning, an empty answer is asked for again, and a call to an unknown tool
  reaches the client, whose reply then names the available tools.
- Grouped Codex tools have readable names such as `goals__get_goal`.
- Unknown events and fields, missing or repeated call IDs, invalid tool input and a
  JSON body instead of a stream no longer end an answer. The JSON body is also read
  when both sides use the same protocol, and the request is not sent again for it.

**Provider deviations on all translated routes**

- Null or empty tool fields, missing tool indexes, a contradicting `finish_reason`,
  cumulative or missing usage, Azure's opening chunk and a missing `[DONE]` are
  accepted.
- Streams with a byte order mark, empty events, an emoji split in two or very large
  events are read.
- A tool call cut short by the output limit is reported with that reason.

**Errors, retries and limits**

- A conversation that is too long is reported in the form each client acts on, so
  Claude Code and Codex compact it. If only the output limit is too high, it is
  lowered.
- A provider that fails on every request with a picture no longer blocks the rest of
  the conversation: the pictures are left out for ten minutes.
- Used-up allowances, removed models and content screening are reported at once.
  An unknown error that repeats word for word is retried twice instead of ten times.
- Retries follow the waiting time a provider names, and a very long one is no longer
  passed on to the client.
- A provider that takes a streaming request and never answers is asked once more.
- Errors of a router include the provider's own reason, also in RFC 9457 and FastAPI
  form.
- Changed shared limits apply once the old ones are unused, and a waiting retry no
  longer holds a slot.
- A client that stops reading no longer gets a second HTTP response in the same
  answer.
- Requests refused before their body was read reach Windows clients as an error, not
  as a broken connection.
- A tool call written as text with a missing closing tag could stall the gateway for
  minutes.

**Model lists**

- Lists without the `data` wrapper, with repeated models or with an unused `has_more`
  are read when `invalid_entries` is `"skip"`.

## [0.4.0] - 2026-11-11

Internal restructuring with one user-visible addition (catalog skip mode).
The public API and wire behaviour are unchanged; the gateway is now fully typed.

### Added
- `CatalogPolicy(invalid_entries="skip")`: one invalid entry no longer fails
  the whole model catalog. Entries without a valid ID are left out and
  malformed optional metadata (name, token limits, modalities) is dropped,
  never guessed. The default stays `"reject"`.
- `fetch_catalog` returns a `Catalog`: still a tuple of `ModelInfo`, with
  `skipped` and `dropped_fields` counts.

### Changed
- The whole package is fully typed and checked with strict mypy (all 46
  modules; previously 17). `fetch_catalog`, the token counters, the gateway
  config and stream types now carry precise annotations; `GatewayConfig`
  `token_counter` and `retry_log` are typed callables.
- Stream events and content parts that lack a field their kind requires now
  fail with a `StreamError`/`ConversionError` instead of a `TypeError`.
- Protocol handling is organised per codec: `protoverta.core.CODECS` maps
  each protocol to its request and response decoders/encoders and to the
  response features it can represent, instead of `if/elif` branches.
  Responses stream events dispatch through a handler table, and the
  gateway classifies stream failures in one place. No wire behaviour changes.
- `GatewayConfig` validation runs as named check groups (limits, admission,
  token policies, endpoint, capabilities, ...) in the same order as before,
  and the gateway handles a POST as read -> prepare -> exchange steps. The
  public `GatewayConfig(...)` constructor is unchanged.
- The HTTPS transport keeps the TLS context it was given instead of reading
  CPython's private `HTTPSHandler._context`.
- Response headers and chunked framing are read a buffered run at a time
  instead of byte by byte; every socket read still runs under the request
  deadline.

## [0.3.0] - 2026-11-10

First stable release.

### Added
- Error-class retry policy (`GatewayConfig.retry_policy`, `--retry-policy`):
  failed provider attempts are classified (rate limit, overloaded, server,
  network, stream interrupted, backend mismatch, auth, billing, model not
  found, context length, content policy, invalid request, unknown) and
  transient classes are resent after a configurable wait. Streams are only
  retried before any output. `protoverta.error_classes` exposes the
  classifier for the launchers' direct-mode relay.
- README badges, launcher links, package metadata (authors, keywords,
  classifiers, project URLs), contributor guide and issue templates.
- Documentation site (Sphinx, published on GitHub Pages): guides, the
  gateway HTTP API, command reference and Python API reference.
- Release assets include `SHA256SUMS` and build provenance attestations;
  PyPI publishing through Trusted Publishing.
- `protoverta` console command (also `python -m protoverta`), `--version`,
  `protoverta.__version__` and a `py.typed` marker (PEP 561).

### Changed
- `/v1/models` accepts requests that carry both `Authorization` and
  `x-api-key` when every credential matches (Claude Code 2.1.248+ sends both).
- The source distribution no longer includes internal development reports.

### Fixed
- An unexpected gateway fault is answered with HTTP 500 `internal_error`
  and `x-should-retry: false` instead of a dropped connection, and no
  traceback is printed into the client's terminal.

## [0.3.0a11] - 2026-11-07

### Fixed
- Responses streams whose text events omit `logprobs` (for example
  TokenHarbor) are accepted when logprobs were not requested. They were
  rejected with "unsupported Responses content part metadata" (HTTP 502).
- A connection that arrives while the gateway is at its connection limit waits
  up to 0.5 s for a slot before receiving 503, so an immediate reconnect after a
  closed connection is served.

### Changed
- CI also tests Python 3.14. GitHub Actions moved to Node 24 releases.
- Provider compatibility notes cover TokenHarbor's Responses and Messages
  endpoints, AgentRouter in direct mode, and a live re-check on
  Claude Code 2.1.319 and Codex CLI 0.167.0.

## [0.3.0a10] - 2026-11-07

### Fixed
- A request that arrives right after a response finished could get a spurious
  503 "capacity reached" because the slot was released late. Requests now wait
  up to 0.5 s for a slot.
- Shared admission storage uses SQLite WAL and one kept connection per gateway
  (about 0.2 ms per admission instead of about 11 ms), closed with the server.
  Busy storage is waited on for up to 5 s.

`v0.3.0a9` was tagged but never released (its validation exposed the issues
fixed in 0.3.0a10); the tag was removed.

## [0.3.0a8] - 2026-11-06

### Added
- `--reasoning-output omit` (`reasoning_output` policy): reasoning a translated
  route cannot represent is dropped instead of failing the request. Nothing is
  fabricated or forwarded.
- Provider errors reported inside an HTTP 200 stream reach the client with the
  provider's status and message.
- `docs/compatibility/providers.md`: tested providers, their limits and
  recommended settings.

### Fixed
- Chat responses with `function_call: null` or `audio: null` are accepted.
- Over-capacity connections receive 503 with `Retry-After` instead of a reset;
  request headers must arrive within 15 s.

### Changed
- Default timeouts: 300 s socket and progress, 3600 s total, matching the
  Codex and Claude Code idle limits.
- The strict type gate covers seventeen runtime modules.

## [0.3.0a6] - 2026-10-23

Earlier previews (0.3.0a5 and 0.3.0a6) are described in their
[GitHub releases](https://github.com/HaianCao/Protoverta/releases).

[0.6.1]: https://github.com/HaianCao/Protoverta/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/HaianCao/Protoverta/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/HaianCao/Protoverta/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/HaianCao/Protoverta/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/HaianCao/Protoverta/compare/v0.3.0a11...v0.3.0
[0.3.0a11]: https://github.com/HaianCao/Protoverta/releases/tag/v0.3.0a11
[0.3.0a10]: https://github.com/HaianCao/Protoverta/releases/tag/v0.3.0a10
[0.3.0a8]: https://github.com/HaianCao/Protoverta/releases/tag/v0.3.0a8
[0.3.0a6]: https://github.com/HaianCao/Protoverta/releases/tag/v0.3.0a6
