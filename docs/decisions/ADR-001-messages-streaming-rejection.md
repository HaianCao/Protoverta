# ADR-001: Usage in translated Messages streams

Status: accepted

## Context

A Messages stream reports input usage in its first event. Chat Completions and Responses report usage only at the end. An exact translation while the answer is still arriving is therefore impossible. The Anthropic SDK accepts a correction in `message_delta`.

## Decision

- By default (`messages_usage_policy="strict"`), Chat or Responses streams are not translated to Messages.
- With `"deferred"`, the first event reports zero, and `message_delta` reports the real usage at the end. If the provider reports none, zero remains; a complete answer is not discarded for that.
- Text is passed on as it arrives. Tool calls that overlap are sent one after the other, in the order they started.
- The end of the stream is sent only after the provider's stream has ended cleanly.

## Consequences

Clients must accept the correction and must not use the first number to measure the context. ClaudApter uses `"deferred"` for translated providers. Same-API routes are not affected.
