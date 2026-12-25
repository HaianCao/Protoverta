# Client profiles

Codex and Claude Code repeat the whole conversation in every request, and add hints only their own provider understands. A strict conversion would refuse many of those requests. `--client-profile codex` and `--client-profile claude` (Python: `client_profile=`) adapt them on translated routes. The default, `strict`, changes nothing, and same-protocol routes are never rewritten.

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

## Tool names and namespaces

`--tool-names alias` gives function names that the target cannot hold a short alias, only for that request, and restores the name in the answer. The profiles turn it on; `--tool-names reject` turns it off. See [tool names](tool-names.md).

`--namespace-tools flatten` turns the tool namespaces of Responses into plain functions for Chat and Messages. Names, namespaces and call IDs are restored in the answer, and the namespace description is put before that of each function. Nested namespaces, custom tools and provider-run tools inside a namespace are refused. The default is `reject`.

`--client-tool-search function` offers Codex's tool search as a function; see [custom tools and client search](custom-tools.md).

## Mid-conversation instructions

Some Claude models accept `role: "system"` messages after the conversation has started, under [placement rules](https://platform.claude.com/docs/en/build-with-claude/mid-conversation-system-messages). Name such models with `--messages-system-model EXACT_MODEL_ID` (repeatable; Python: `messages_system_models=`). No model is on the list by default. The Codex profile then uses the system role where the rules allow it, and user text elsewhere.

In the library, use `convert_request(..., messages_mid_system=True)`.
