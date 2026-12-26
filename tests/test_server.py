import io
import json
import threading
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import pytest

from protoverta.core import Protocol
from protoverta.gateway_request import prepare_request
from protoverta.resources import RequestBudget
from protoverta.server import GatewayConfig, gateway_session, make_handler, serve


def test_native_error_preserves_body_and_retry_headers():
    original = b'{"type":"error","error":{"type":"invalid_request_error","message":"thinking.type is unsupported"}}'

    def upstream_open(request, *, timeout):
        raise HTTPError(
            request.full_url,
            400,
            "Bad Request",
            {"retry-after": "5", "x-should-retry": "false", "Authorization": "secret"},
            io.BytesIO(original),
        )

    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        make_handler(GatewayConfig("messages", "https://example.com/v1", "key", "local"), upstream_open=upstream_open),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        request = Request(
            f"http://127.0.0.1:{server.server_port}/v1/messages",
            data=b'{"model":"m"}',
            headers={"Authorization": "Bearer local"},
        )
        with pytest.raises(HTTPError) as caught:
            urlopen(request, timeout=3)
        assert caught.value.read() == original
        assert caught.value.headers["retry-after"] == "5"
        assert caught.value.headers["x-should-retry"] == "false"
        assert "Authorization" not in caught.value.headers
        caught.value.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_base_url_joining_and_validation():
    config = GatewayConfig(Protocol.MESSAGES, "https://example.com/v1", "key", "local", "x-api-key")
    assert config.upstream_url == "https://example.com/v1/messages"
    assert (
        GatewayConfig(Protocol.CHAT, "https://example.com", "key", "local").upstream_url
        == "https://example.com/chat/completions"
    )
    assert (
        GatewayConfig(Protocol.CHAT, "https://example.com/api/v1", "key", "local").upstream_url
        == "https://example.com/api/v1/chat/completions"
    )
    assert (
        GatewayConfig(Protocol.MESSAGES, "https://example.com/prefix", "key", "local").upstream_url
        == "https://example.com/prefix/messages"
    )
    assert (
        GatewayConfig(Protocol.CHAT, "https://example.com/api/v4", "key", "local").upstream_url
        == "https://example.com/api/v4/chat/completions"
    )
    assert (
        GatewayConfig(Protocol.CHAT, "http://127.0.0.1:8765/v1", "key", "local").upstream_url
        == "http://127.0.0.1:8765/v1/chat/completions"
    )
    with pytest.raises(ValueError):
        GatewayConfig(Protocol.CHAT, "http://example.com/v1", "key", "local")
    with pytest.raises(ValueError, match="line breaks"):
        GatewayConfig(Protocol.CHAT, "https://example.com/v1", "bad\nkey", "local")


def test_gateway_session_starts_and_stops_loopback_listener():
    config = GatewayConfig(Protocol.CHAT, "https://example.com/v1", "key", "local")
    with gateway_session(config) as origin:
        with pytest.raises(HTTPError) as unauth:
            urlopen(Request(origin + "/v1/responses", data=b"{}", method="POST"))
        assert unauth.value.code == 401
    with pytest.raises(URLError):
        urlopen(Request(origin + "/v1/responses", data=b"{}", method="POST"), timeout=1)


def test_native_messages_preserves_beta_query_and_version_with_bearer_auth():
    captured = {}

    def upstream_open(request, *, timeout):
        captured["url"] = request.full_url
        captured["headers"] = dict(request.header_items())
        return io.BytesIO(json.dumps({"model": "m", "content": []}).encode())

    config = GatewayConfig(Protocol.MESSAGES, "https://example.com/prefix", "key", "local")
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(config, upstream_open=upstream_open))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        request = Request(
            f"http://127.0.0.1:{server.server_port}/v1/messages?beta=true",
            data=b'{"model":"m","stream":false}',
            headers={
                "Authorization": "Bearer local",
                "anthropic-version": "2023-06-01",
                "anthropic-beta": "fixture-beta",
            },
            method="POST",
        )
        with urlopen(request, timeout=3) as response:
            assert response.status == 200
        assert captured["url"] == "https://example.com/prefix/messages?beta=true"
        headers = {key.lower(): value for key, value in captured["headers"].items()}
        assert headers["authorization"] == "Bearer key"
        assert headers["anthropic-version"] == "2023-06-01"
        assert headers["anthropic-beta"] == "fixture-beta"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_local_auth_and_unsupported_stream_route():
    server = serve(GatewayConfig(Protocol.CHAT, "https://example.com/v1", "key", "local"))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/v1/chat/completions"
    try:
        with pytest.raises(HTTPError) as unauth:
            urlopen(Request(url, data=b"{}", method="POST"))
        assert unauth.value.code == 401
        body = json.dumps({"model": "m", "messages": [], "max_tokens": 8, "stream": True}).encode()
        with pytest.raises(HTTPError) as unsupported:
            urlopen(
                Request(
                    url.replace("/chat/completions", "/messages"),
                    data=body,
                    headers={"Authorization": "Bearer local"},
                    method="POST",
                )
            )
        assert unsupported.value.code == 422
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_gateway_transcodes_messages_sse_to_chat_without_network():
    captured = {}

    def upstream_open(request, *, timeout):
        captured["body"] = json.loads(request.data)
        events = [
            (
                "message_start",
                {"type": "message_start", "message": {"model": "m", "content": [], "usage": {"input_tokens": 3}}},
            ),
            (
                "content_block_start",
                {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            ),
            (
                "content_block_delta",
                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "pong"}},
            ),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            (
                "message_delta",
                {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}},
            ),
            ("message_stop", {"type": "message_stop"}),
        ]
        from protoverta.sse import encode_sse

        return io.BytesIO(b"".join(encode_sse(kind, json.dumps(body)) for kind, body in events))

    config = GatewayConfig(Protocol.MESSAGES, "https://example.com/v1", "upstream-secret", "local-token", "x-api-key")
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(config, upstream_open=upstream_open))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/v1/chat/completions"
        body = {"model": "m", "messages": [{"role": "user", "content": "ping"}], "max_tokens": 8, "stream": True}
        request = Request(
            url, data=json.dumps(body).encode(), headers={"Authorization": "Bearer local-token"}, method="POST"
        )
        with urlopen(request) as response:
            wire = response.read()
            assert response.headers["Content-Type"].startswith("text/event-stream")
        assert b'"content":"pong"' in wire
        assert b"[DONE]" in wire
        assert captured["body"]["stream"] is True
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_gateway_reports_interrupted_sse_without_done_marker():
    from protoverta.sse import encode_sse

    def upstream_open(request, *, timeout):
        return io.BytesIO(
            encode_sse(
                "message_start",
                json.dumps(
                    {
                        "type": "message_start",
                        "message": {"model": "m", "content": [], "usage": {"input_tokens": 1}},
                    }
                ),
            )
        )

    config = GatewayConfig(Protocol.MESSAGES, "https://example.com/v1", "key", "local", "x-api-key")
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(config, upstream_open=upstream_open))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/v1/chat/completions"
        body = {"model": "m", "messages": [], "max_tokens": 8, "stream": True}
        request = Request(url, data=json.dumps(body).encode(), headers={"Authorization": "Bearer local"}, method="POST")
        with pytest.raises(HTTPError) as caught:
            urlopen(request)
        assert caught.value.code == 502
        wire = caught.value.read()
        caught.value.close()
        assert b"server_error" in wire
        assert b"[DONE]" not in wire
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_gateway_validates_interrupted_same_protocol_stream():
    from protoverta.sse import encode_sse

    def upstream_open(request, *, timeout):
        chunk = {
            "object": "chat.completion.chunk",
            "model": "m",
            "choices": [
                {"index": 0, "delta": {"content": "partial"}, "finish_reason": None},
            ],
        }
        return io.BytesIO(encode_sse("message", json.dumps(chunk)))

    config = GatewayConfig(Protocol.CHAT, "https://example.com/v1", "key", "local")
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(config, upstream_open=upstream_open))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/v1/chat/completions"
        body = {"model": "m", "messages": [], "stream": True}
        request = Request(url, data=json.dumps(body).encode(), headers={"Authorization": "Bearer local"}, method="POST")
        with urlopen(request) as response:
            wire = response.read()
        assert b"partial" in wire
        assert b"event: error" in wire
        assert b"[DONE]" not in wire
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_gateway_does_not_forward_done_before_clean_eof():
    from protoverta.sse import encode_sse

    def upstream_open(request, *, timeout):
        first = {
            "object": "chat.completion.chunk",
            "model": "m",
            "choices": [
                {"index": 0, "delta": {"content": "ok"}, "finish_reason": None},
            ],
        }
        last = {
            "object": "chat.completion.chunk",
            "model": "m",
            "choices": [
                {"index": 0, "delta": {}, "finish_reason": "stop"},
            ],
        }
        wire = encode_sse("message", json.dumps(first)) + encode_sse("message", json.dumps(last))
        wire += encode_sse("message", "[DONE]") + b"data: truncated"
        return io.BytesIO(wire)

    config = GatewayConfig(Protocol.CHAT, "https://example.com/v1", "key", "local")
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(config, upstream_open=upstream_open))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/v1/chat/completions"
        body = {"model": "m", "messages": [], "stream": True}
        request = Request(url, data=json.dumps(body).encode(), headers={"Authorization": "Bearer local"}, method="POST")
        with urlopen(request) as response:
            wire = response.read()
        assert b"ok" in wire
        assert b"event: error" in wire
        assert b"[DONE]" not in wire
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize("disconnect", [BrokenPipeError, ConnectionResetError, ConnectionAbortedError])
def test_client_disconnect_stops_upstream_stream_processing(disconnect):
    from protoverta.sse import encode_sse

    class Upstream(io.BytesIO):
        reads = 0

        def read1(self, size):
            self.reads += 1
            return super().read1(1)

    class DisconnectedWriter:
        def write(self, data):
            raise disconnect("client closed the connection")

        def flush(self):
            raise AssertionError("must not flush a disconnected writer")

    class Connection:
        def settimeout(self, seconds):
            assert 0 < seconds <= config.timeout

    config = GatewayConfig(Protocol.MESSAGES, "https://example.com/v1", "key", "local", "x-api-key")
    handler_type = make_handler(config)
    handler = handler_type.__new__(handler_type)
    from protoverta.observability import RequestTrace

    handler._trace = RequestTrace("chat", "messages")
    handler.connection = Connection()
    handler.wfile = DisconnectedWriter()
    handler.send_response = lambda status: None
    handler.send_header = lambda name, value: None
    handler.end_headers = lambda: None
    first = encode_sse(
        "message_start",
        json.dumps(
            {
                "type": "message_start",
                "message": {"model": "m", "content": [], "usage": {"input_tokens": 1, "output_tokens": 1}},
            }
        ),
    )
    first += encode_sse(
        "content_block_start",
        json.dumps({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
    )
    first += encode_sse(
        "content_block_delta",
        json.dumps({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "visible"}}),
    )
    upstream = Upstream(first + b"irrelevant trailing bytes")
    handler._protocol = Protocol.CHAT
    handler._budget = RequestBudget(config.timeout, config.total_timeout, config.progress_timeout)
    request = {"model": "m", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 9, "stream": True}
    handler._stream(upstream, prepare_request(config, request, Protocol.CHAT))
    assert upstream.tell() < len(first) + len(b"irrelevant trailing bytes")
    assert handler._trace.outcome == "client_disconnected"


def test_gateway_converts_request_and_response_without_network():
    captured = {}

    def upstream_open(request, *, timeout):
        captured["url"] = request.full_url
        captured["headers"] = dict(request.header_items())
        captured["body"] = json.loads(request.data)
        return io.BytesIO(
            json.dumps(
                {
                    "model": "m",
                    "choices": [{"message": {"role": "assistant", "content": "pong"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 1},
                }
            ).encode()
        )

    config = GatewayConfig(Protocol.CHAT, "https://example.com/v1", "upstream-secret", "local-token")
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(config, upstream_open=upstream_open))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/v1/messages"
        body = {"model": "m", "messages": [{"role": "user", "content": "ping"}], "max_tokens": 32}
        request = Request(
            url, data=json.dumps(body).encode(), headers={"Authorization": "Bearer local-token"}, method="POST"
        )
        with urlopen(request) as response:
            result = json.loads(response.read())
        assert result["content"] == [{"type": "text", "text": "pong"}]
        assert result["usage"] == {"input_tokens": 3, "output_tokens": 1}
        assert captured["url"] == "https://example.com/v1/chat/completions"
        assert captured["body"]["messages"][0]["content"] == "ping"
        assert captured["headers"]["Authorization"] == "Bearer upstream-secret"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
