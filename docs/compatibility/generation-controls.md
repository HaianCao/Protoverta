# Sampling, penalties and log probabilities

Settings that a target API does not have are refused. The client profiles leave out those that Codex and Claude Code send on their own, such as `service_tier`. Nothing is filled in for you: a setting you did not send stays unset, unless you declare a default in a [provider profile](provider-profiles.md).

| Setting | Chat | Responses | Messages |
| --- | --- | --- | --- |
| `temperature` | 0 to 2 | 0 to 2 | 0 to 1 |
| `top_p` | 0 to 1 | 0 to 1 | 0 to 1 |
| `frequency_penalty`, `presence_penalty` | -2 to 2 | Only with a [profile](provider-profiles.md) that allows them | Refused |
| Log probabilities | Converted | Converted | Refused |

Values outside these ranges are refused, never adjusted.

## Log probabilities

The gateway converts them whenever the client asks:

- in Chat with `logprobs: true` and optionally `top_logprobs` (0 to 20);
- in Responses with `include: ["message.output_text.logprobs"]` and optionally `top_logprobs`.

`top_logprobs` without the switch that turns log probabilities on is refused.

Tokens, bytes, scores and their order are kept exactly. The bytes of the tokens must add up to the text of the answer; otherwise the answer fails, because the values would belong to other text. Not every provider meets this.

The library needs the option in each step:

```python
from protoverta import StreamTranscoder, convert_request, convert_response

request = {
    "model": "example-model",
    "input": "Hello",
    "include": ["message.output_text.logprobs"],
    "top_logprobs": 2,
}
chat_request = convert_request(request, "responses", "chat", text_logprobs=True)
# Send chat_request to the provider, then:
response = convert_response(
    chat_response, "chat", "responses", text_logprobs=True,
    request_context=request, max_top_logprobs=2,
)
stream = StreamTranscoder("chat", "responses", text_logprobs=True, request_context=request)
```

## Service tier

A `service_tier` that the provider reports (`auto`, `default`, `flex`, `scale`, `priority` or `fast`) is kept between Chat and Responses. In a stream it appears at the end, when it is certain. Other values are left out. Asking for a tier is refused on translated routes.

References: [Chat Completions](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create), [Responses](https://developers.openai.com/api/reference/python/resources/responses/methods/retrieve).
