"""Errors that a provider reports inside a stream, before any output, reach the CLI in the form it acts on."""

import json
from http.client import HTTPConnection

import pytest
from test_api_choice import gateway
from test_half_characters import ROUTES, provider

OVERFLOW = "This model's maximum context length is 8192 tokens. However, your messages resulted in 9000 tokens."


def failure(api, message):
    if api == "messages":
        event = {"type": "error", "error": {"type": "invalid_request_error", "message": message}}
    elif api == "responses":
        error = {"code": "context_length_exceeded", "message": message}
        event = {"type": "response.failed", "response": {"id": "r", "status": "failed", "error": error}}
    else:
        event = {"error": {"type": "invalid_request_error", "message": message, "code": 400}}
    return f"data: {json.dumps(event)}\n\n".encode()


@pytest.mark.parametrize(("client", "upstream"), ROUTES)
def test_a_broken_stream_is_explained(client, upstream):
    with provider(b"data: not json\n\n") as base, gateway(base, upstream, client) as url:
        field = "messages" if client == "messages" else "input"
        body = {"model": "m", "stream": True, field: [{"role": "user", "content": "hi"}]}
        connection = HTTPConnection(url.removeprefix("http://").split("/")[0], timeout=20)
        connection.request("POST", f"/v1/{client}", json.dumps(body), {"Authorization": "Bearer token"})
        text = connection.getresponse().read().decode()
    assert "error" in text
    assert "StreamError" not in text


@pytest.mark.parametrize(("client", "upstream"), ROUTES)
def test_a_full_context_window_is_reported_so_that_the_cli_compacts(client, upstream):
    with provider(failure(upstream, OVERFLOW)) as base, gateway(base, upstream, client) as url:
        field = "messages" if client == "messages" else "input"
        body = {"model": "m", "stream": True, "max_tokens": 9, field: [{"role": "user", "content": "hi"}]}
        if client == "responses":
            del body["max_tokens"]
        connection = HTTPConnection(url.removeprefix("http://").split("/")[0], timeout=20)
        connection.request("POST", f"/v1/{client}", json.dumps(body), {"Authorization": "Bearer token"})
        response = connection.getresponse()
        text = response.read().decode()
    if client == "messages":
        assert response.status == 400 or '"type": "error"' in text or '"type":"error"' in text, text
        assert "maximum context length" in text or "prompt is too long" in text
    else:
        assert "context_length_exceeded" in text
