# Request details in Responses answers

A Responses answer repeats settings of its request, such as the tools, `tool_choice` and `temperature`. A Chat or Messages provider does not return them, so they must come from the original request.

**The gateway** does this for you. It also applies the usual defaults for tools and checks them: `tool_choice` is `auto` when there are tools and `none` otherwise, and parallel calls are allowed unless the request says no. A provider that breaks these rules causes a `tool_policy_violation`; see [errors](errors.md).

**The library** leaves out what it does not know. Pass the original request to fill it in:

```python
from protoverta import StreamTranscoder, convert_request, convert_response

request = {"model": "example-model", "input": "Hello", "tools": [], "tool_choice": "none"}
chat_request = convert_request(request, "responses", "chat")
# Send chat_request to the provider, then:
response = convert_response(chat_response, "chat", "responses", request_context=request)
stream = StreamTranscoder("chat", "responses", request_context=request)
```

These fields are taken over: `instructions`, `max_output_tokens`, `tools`, `tool_choice`, `parallel_tool_calls`, `text`, `temperature`, `top_p`, `frequency_penalty`, `presence_penalty` and `top_logprobs`. The stream copies them at the start, so later changes to your request have no effect. If you use your own `response_transform`, add the fields with `bind_response_context(request)`.

## Fields that can be missing

Some clients expect every field of the Responses schema. Protoverta leaves a field out when neither the request nor the provider stated it, for example `temperature` or the number of reasoning tokens. It does not make up a value. A client that needs all of them should use a provider with its own Responses API.

`truncation` is always `disabled`, `background` and `store` are `false`: the gateway neither shortens nor stores anything.
