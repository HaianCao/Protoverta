# Changelog

All notable changes to Protoverta are listed here. Each version is published
as a GitHub release with a wheel, an sdist and `SHA256SUMS`. Versions before
0.3.0 were previews (`0.3.0aN`). The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added
- `GatewayConfig.adapt_requests` (off by default): when a provider refuses a
  request as invalid, it is sent again with only its essential parts, and the
  gateway learns per model which optional parts the provider refuses. It needs no
  list of providers. `protoverta.adaptation.RequestAdapter` offers the same to
  other HTTP clients.

### Fixed
- When the prompt and the requested output limit together exceeded the context
  window, every request of the session failed. The limit is now lowered to the
  room that is left, or the client is told to compact.
- `RequestAdapter` blamed optional parts of a request that had failed for another
  reason. A part now stays out only once the request works without it, and one
  unreadable picture no longer removes the others.
- A retry waited a minute although the provider asked for less. The time in
  `Retry-After` or in the error message is now followed, and doubles while the
  provider stays busy. `description` beside a generic error message is read too.
- With a client profile, a model that called a tool by a wrong name repeated the
  call, because the CLI does not say which tools exist. The result now names them.
- An unknown error that repeats word for word is reported after two retries
  instead of ten.
- With a client profile, a conversation was refused for good after an interrupted
  parallel tool call, a remark between a call and its result, or a damaged or
  unsupported picture or PDF.
- With a client profile, an answer was lost when the stream began with a byte
  order mark, contained empty `data:` lines or `"error": null`, split an emoji
  between two events, or put more than a million characters into one event.
- Model lists without the `data` wrapper, with repeated models or with an unused
  `has_more` are read when `invalid_entries` is `"skip"`.
- A client that left while a failed stream waited for its retry kept its shared
  concurrency slot until the lease ran out. Nothing is held during the wait now.
- Changing a shared request or token limit made every request fail with 503 until
  the database was deleted. The new limits apply once the old ones are unused.
- A model the provider has removed (HTTP 410), and other answers that never
  change, are reported at once instead of being retried for ten minutes. Error
  texts in RFC 9457 and FastAPI form are read too.
- An answer with a tool call written as text could stall the gateway for minutes
  when the model left out a closing tag.
- When a provider took a request and never answered, the CLI waited five minutes
  and then failed. A streaming request is now sent once more, after two minutes
  if not a single byte came.
- Codex could wait in silence for as long as a provider said, an hour or more,
  once a free allowance was used up. Such a wait is no longer passed on, and more
  wordings of a used-up allowance are recognized.
- Models took the result of one parallel tool call for that of another, so they
  confused files without any error. Claude Code lists results as they finish, and
  many models go by position instead of the call ID. Client profiles and
  `RequestAdapter` now put the results in the order of the calls.
- A request refused by NVIDIA's content safety screening is reported at once. It
  was sent again up to ten times, so the client seemed to hang for minutes.
- Requests to providers now carry the name `Protoverta/<version>`. Several
  providers' website firewalls block Python's default name (Cloudflare error
  1010), which looked like a rejected key.
- A conversation that outgrew the model's context window stayed stuck: the
  provider's wording reached Claude Code and Codex unrecognized, so neither
  compacted. The gateway now reports it in the form each client acts on.
- Codex on a Messages provider could not continue after compacting or after a
  model or permission change. Such later instructions are now kept in place as
  labelled user text instead of being refused.
- When a model set a goal in Codex, every later request failed on providers
  that do not speak Responses. Codex's note is now sent as labelled user text.
- With a client profile, a call to an unknown tool, or several calls at once when
  the client asked for one, no longer cuts the answer off. Claude Code and Codex
  answer such calls themselves, so the model can correct itself.
- With a client profile, translated routes no longer stop the work when a model
  makes one of these mistakes:
  - A tool call written into the answer as text becomes a real call. It is read
    by its notation, only when it names a declared tool, is complete and ends
    the answer; anything else stays text.
  - An empty answer is reported so that the client asks again. A second empty
    answer to the same question is accepted.
  - A call without a name, or a missing required call, goes to the client.
  - Reasoning written as `<think>...</think>` before the answer is treated as
    reasoning.
- One picture in a Codex conversation blocked every later request to a Messages
  provider, because of a resolution hint that Messages does not have.
- Errors that a router reports as "Provider returned error" now include the
  provider's own reason.
- Translated routes failed whole answers over harmless provider deviations:
  null or empty tool fields, calls without parameters, missing or repeated tool
  indexes, a `finish_reason` that disagrees with the output, cumulative or missing usage,
  unknown service tiers, Azure's opening chunk, and a missing `[DONE]`.
- A tool call cut short by the output limit now reaches the client with that
  stop reason instead of an invalid stream error.
- With a client profile, one screenshot or PDF from a tool, a remark after a
  tool call, or thinking from another model no longer blocks every later
  request of a Chat session.
- Tools that Codex groups in a namespace reached translated providers under
  opaque names such as `pv_ns_25c413...`; models now see readable ones such as
  `goals__get_goal`.
- A used-up daily, weekly or monthly allowance (HTTP 429) is reported at once.
  It was retried for ten minutes or longer while the CLI showed nothing.
- "Invalid API parameter" (Z.AI) is no longer retried.
- With a client profile, one item a provider cannot read no longer blocks a
  Claude Code or Codex conversation for good. This happened after switching
  providers (web search results, citations, generated pictures), after a broken
  tool call, and when a provider numbers the calls of every answer from zero.
- With a client profile, answers no longer fail over unknown events, fields and
  finish reasons, citations, missing or repeated call IDs, tool input that is not
  valid JSON, incomplete Responses events, or a JSON body instead of a stream.
- Results of parallel Codex calls reach Messages providers in one message.
- An error for a too long conversation sent inside a stream is recognized, so
  the CLI compacts. Stream errors name their cause with a client profile.
- Same-protocol gateway routes accept Responses streams without sequence numbers
  and with provider notices such as keepalives.
- Requests rejected before their body was read (401, 404, 413, 503) could reach
  Windows clients as a connection reset instead of the error.

### Changed
- Responses output keeps text that follows a tool call, in order.
- The gateway is split into `gateway_config`, `gateway_request` and
  `gateway_handler`; `protoverta.server` still exports its public names. The
  launchers use `protoverta.retry.RetryRun` instead of a retry loop of their own.
- The documentation is shorter and grouped by topic, with new pages about client
  profiles and testing. Dated development notes were removed.
- PDF tool results map between Messages and Responses, up to 32 MiB.
- The client profiles send effort `xhigh` and `max` as `high`, and `minimal` as `low`.
  They ignore settings without a counterpart instead of refusing the request.
- `convert_request(..., arrange_history=True)` and
  `convert_response(..., messages_usage_policy="deferred")` expose the same
  policies to library users. Strict conversion is unchanged for history.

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

[0.4.0]: https://github.com/HaianCao/Protoverta/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/HaianCao/Protoverta/compare/v0.3.0a11...v0.3.0
[0.3.0a11]: https://github.com/HaianCao/Protoverta/releases/tag/v0.3.0a11
[0.3.0a10]: https://github.com/HaianCao/Protoverta/releases/tag/v0.3.0a10
[0.3.0a8]: https://github.com/HaianCao/Protoverta/releases/tag/v0.3.0a8
[0.3.0a6]: https://github.com/HaianCao/Protoverta/releases/tag/v0.3.0a6
