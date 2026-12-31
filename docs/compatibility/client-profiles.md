# Client profiles

Codex, Claude Code and Copilot CLI repeat the whole conversation in every request, and add hints only their own provider understands. A strict conversion would refuse many of those requests. `--client-profile codex`, `claude` or `copilot` (Python: `client_profile=`) adapts them on translated routes. The default, `strict`, changes nothing, and same-protocol routes are never rewritten.

What the profiles accept in a provider's **answer** is listed under [errors](errors.md#with-a-client-profile). This page is about **requests**.

## Codex

| In the request | What happens |
| --- | --- |
| Telemetry, cache hints, the request for encrypted reasoning | Left out |
| Developer instructions before the conversation | System text for Messages |
| Developer instructions later in the conversation | Kept in place, as user text between `<system-reminder>` tags; see [mid-conversation instructions](#mid-conversation-instructions) |
| Reasoning only the original provider can read, empty assistant placeholders | Left out |
| Text after a tool call, for a Chat provider | Moved before the call, where Chat can hold it |
| No output limit, for a Messages provider | `--default-max-output-tokens` is sent, because Messages requires one |

## Claude Code

Use it with `--messages-usage-policy deferred`: Messages reports input usage in its first event, which the other protocols only know at the end. The first count is then zero and is corrected in `message_delta`. The default, `strict`, refuses such streams.

| In the request | What happens |
| --- | --- |
| Cache hints, metadata, thinking blocks of earlier turns | Left out |
| Effort above `high` | `high` |
| Failed tool results | Text that says so, where the target has no error flag |
| The `?beta=true` query of the Anthropic SDK | Accepted, not forwarded |

Compaction items and tools that run at Anthropic, such as web search, cannot be translated.

## Copilot CLI

Copilot CLI speaks Chat Completions, Responses and Messages, so give it the API the provider has. On a translated route `copilot` treats its Responses requests like those of Codex and its Messages requests like those of Claude Code.

## Gemini API clients

Antigravity CLI speaks only the Gemini API. The gateway rewrites its requests as Messages requests and the answers back, so the settings are those of a Messages client: profile `claude` in front of Chat Completions or Responses, and `strict` in front of Messages. Providers are never called with the Gemini API.

Set `--gemini-model EXACT_MODEL_ID` (Python: `gemini_model=`). Every request then uses this model; Antigravity CLI names Google's own models for titles, web search and subagents.

| In the request | What happens |
| --- | --- |
| `thinkingLevel` | Effort, at most `high` |
| Schemas in the OpenAPI style | JSON Schema |
| Pictures, PDFs and text files, also in tool results | Kept; a note replaces other media |
| `topK`, safety settings, thought signatures | Left out |
| Tools that run at Google, such as `googleSearch`, and cached content | Refused |

An answer that breaks off ends with an error, because the client would otherwise keep the half as complete. An empty answer is requested once more and then replaced by a short note, because the client would repeat the request without end.

## Tool names and namespaces

`--tool-names alias` gives function names that the target cannot hold a short alias, only for that request, and restores the name in the answer. The profiles turn it on; `--tool-names reject` turns it off. See [tools](tools.md#tool-names).

`--namespace-tools flatten` turns the tool namespaces of Responses into plain functions for Chat and Messages. Names, namespaces and call IDs are restored in the answer, and the namespace description is put before that of each function. Nested namespaces, custom tools and provider-run tools inside a namespace are refused. The default is `reject`.

`--client-tool-search function` offers Codex's tool search as a function; see [tools](tools.md#codex-tool-search).

## Mid-conversation instructions

Some Claude models accept `role: "system"` messages after the conversation has started, under [placement rules](https://platform.claude.com/docs/en/build-with-claude/mid-conversation-system-messages). Name such models with `--messages-system-model EXACT_MODEL_ID` (repeatable; Python: `messages_system_models=`). No model is on the list by default. The Codex profile then uses the system role where the rules allow it, and user text elsewhere.

In the library, use `convert_request(..., messages_mid_system=True)`.
