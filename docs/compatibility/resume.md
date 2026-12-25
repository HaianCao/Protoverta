# Resuming a session with another provider

Codex and Claude Code store sessions on your computer and send the whole history again when you resume. A session can therefore continue with another provider, model or API, as long as the new route can carry its history.

| In the history | With a client profile |
| --- | --- |
| Text, function calls and their results | Carried in all directions, with the same call IDs |
| Images and PDFs | Carried within the limits of [image inputs](images.md) |
| Unsigned reasoning text | Carried between Chat and Responses with `public_reasoning`; see [reasoning](reasoning.md) |
| Signed thinking, encrypted reasoning | Left out: only the model that wrote it can read it |
| Later developer instructions (Codex) | Kept in place; see [client profiles](client-profiles.md#mid-conversation-instructions) |
| `previous_response_id`, Codex compaction state | Refused: it exists only at the original provider |

Where a route refuses the history, go back to the original provider or start a new session. Protoverta never edits session files, summarises history or switches models.

## Compaction

When the context fills up, both CLIs can ask the model for a plain-text summary and continue from it. That is an ordinary request and works on every route. Codex's own compaction endpoint, `POST /v1/responses/compact`, returns state only the same provider can read, so it is available on Responses-to-Responses routes only.

## Codex subagents

A closed Codex subagent that is resumed could silently continue on the parent's model. With `codex_model_safe_resume` the gateway refuses this (`codex_closed_resume`).

## What was checked

With scripted local providers, both CLIs resumed text and tool history after changing the provider, the model and the API, in every combination of the three APIs, and after text compaction. With real providers, sessions moved between APIs on OpenRouter and from OpenRouter to NVIDIA NIM (October 2026). This does not prove that every model continues well from another model's history.

To repeat a check from a checkout:

```powershell
python scripts/smoke_resume.py --client claude --source chat --target responses --adapter-source ../free-claude-cli --change-provider --change-model --tool-loop
```

It uses temporary sessions and no API key. `scripts/probe_clients.py --resume-target` does the same with a real provider; it needs `--allow-live` and may cost money.
