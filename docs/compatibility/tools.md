# Tools

Function tools, their calls and their results are converted in all directions. This page covers the special cases: names, custom tools and tool search. For choosing a tool and strict schemas, see [output formats](output-formats.md).

## Tool names

Chat and Responses accept function names of 1 to 64 ASCII letters, digits, underscores and dashes. What happens to other names depends on `--tool-names` (Python: `tool_names`):

| Value | Behaviour |
| --- | --- |
| `reject` | The request is refused. Default of the `strict` profile |
| `alias` | The name gets a short alias for this request, and the original name returns in the answer. Default of the `codex` and `claude` profiles |

Only the name itself changes, never descriptions, arguments, results or call IDs. Existing names are never reused as an alias.

In the library, use one `ToolNameMap` per request:

```python
from protoverta import ToolNameMap, convert_request, convert_response

names = ToolNameMap()
prepared = names.prepare(messages_request, "messages")
chat_request = convert_request(prepared, "messages", "chat")
# Send chat_request to the provider, then:
messages_response = names.restore(convert_response(chat_response, "chat", "messages"), "messages")
```

For streams, pass `tool_name_transform=names.decode` to `StreamTranscoder`.

## Calls and results

Translated requests must have a call for every result, with an ID that is not empty, and at most one result per call. Results may come in another order than the calls. Calls belong to the assistant, results to the user or tool role. Strict mode refuses anything else; the client profiles [repair the usual cases](errors.md#with-a-client-profile).

## Custom tools

Custom tools take free text instead of JSON arguments. Definitions, grammars, forced choices, calls and results are converted between Chat and Responses.

- Messages has no custom tools, so they are refused there.
- They work in complete JSON answers. A translated request that combines them with `stream: true` is refused, because Chat defines no stream format for them.
- Results that contain images cannot go to Chat.

## Codex tool search

Codex can search for tools instead of sending every definition. With `--client-tool-search function` (Python: `client_tool_search="function"`), this search is offered to a Chat or Messages model as an ordinary function named `pv_client_tool_search`. The default is `reject`.

- Codex still does the searching; Protoverta only translates the call and its result.
- Tools that a search has found are sent as normal tools from then on. Tools that were not loaded are left out.
- The search must be marked `execution: "client"`. Searches that run at the provider are refused.

`scripts/smoke_tool_search.py` tries this with the installed Codex and a scripted provider.

## Claude Code tool search

Claude Code's tool search uses `tool_reference` blocks, which exist only in Messages. Translated routes refuse them. ClaudApter turns the feature off, so Claude Code sends complete tool definitions.

References: [Chat tools](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create), [Responses tool search](https://developers.openai.com/api/docs/guides/tools-tool-search).
