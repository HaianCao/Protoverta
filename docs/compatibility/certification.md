# Checking a provider yourself

Whether something works depends on the exact address, API, model and settings. A model list, an HTTP 200 or a good answer on another API proves little.

The launchers' `doctor` command runs the usual checks for you; see [testing a route](capabilities.md#testing-a-route-with-doctor). For a wider check:

1. Read the provider's current documentation for its address, APIs and models. Do not assume that a provider with Chat Completions also has Responses or Messages.
2. Use made-up prompts and temporary CLI settings. Keep keys in environment variables, never in commands or reports.
3. Leave retries off, and respect rate limits and refusals.
4. Check separately what you need, on the API you will use:

| Check | What counts as working |
| --- | --- |
| Text, as JSON and as a stream | The expected answer and a proper end |
| Tools | Valid arguments, unique call IDs, and an answer that uses the result |
| Resume | The same session recalls earlier text and tool results |
| Limits | Long input, long output and wrong settings give clear errors |

Results can be recorded for one exact route in a [capability record](capabilities.md). They go out of date when the provider, model, CLI or Protoverta changes.
