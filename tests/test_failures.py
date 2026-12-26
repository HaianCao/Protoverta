import io
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import pytest
from test_gateway_capabilities import listener, post

from protoverta.error_classes import error_detail, prompt_too_long
from protoverta.failures import gateway_failure
from protoverta.server import GatewayConfig, gateway_session


@pytest.mark.parametrize("target", ["chat", "messages", "responses"])
@pytest.mark.parametrize(
    "status,kind",
    [
        (400, "invalid_request"),
        (401, "authentication"),
        (403, "permission"),
        (404, "not_found"),
        (413, "too_large"),
        (422, "invalid_request"),
        (429, "rate_limit"),
        (500, "upstream"),
        (503, "overloaded"),
        (504, "timeout"),
        (529, "overloaded"),
    ],
)
def test_failure_taxonomy_is_independent_of_provider_message(target, status, kind):
    failure = gateway_failure(status, "context window rate limit authentication")
    payload = failure.payload(target)
    assert failure.kind == payload["error"]["code"] == kind
    assert (payload.get("type") == "error") == (target == "messages")


@pytest.mark.parametrize("target", ["messages", "responses"])
@pytest.mark.parametrize("status", [400, 401, 403, 429, 503, 504])
def test_translated_upstream_errors_preserve_status_retry_headers_and_redact_secrets(target, status):
    def upstream(request, *, timeout):
        raw = json.dumps(
            {"error": {"message": "failed upstream-secret and local-secret", "code": "unknown-provider-code"}}
        ).encode()
        raise HTTPError(
            request.full_url,
            status,
            "failed",
            {"Retry-After": "12", "x-should-retry": "false", "Authorization": "private"},
            io.BytesIO(raw),
        )

    config = GatewayConfig("chat", "https://example.test/v1", "upstream-secret", "local")
    body = {"model": "m", "messages": [], "max_tokens": 8} if target == "messages" else {"model": "m", "input": "Hi"}
    with listener(config, upstream) as url, pytest.raises(HTTPError) as caught:
        post(url.removesuffix("responses") + target, body)
    assert caught.value.code == status
    assert caught.value.headers["Retry-After"] == "12"
    assert caught.value.headers["x-should-retry"] == "false"
    assert "Authorization" not in caught.value.headers
    payload = caught.value.read()
    caught.value.close()
    assert b"upstream-secret" not in payload and b"local-secret" not in payload
    assert b"unknown-provider-code" not in payload


def test_context_errors_require_known_structured_codes_and_messages_are_bounded():
    failure = gateway_failure(400, "secret" * 1000, code="context_window_exceeded", secrets=("secret",))
    assert failure.kind == "context_window" and failure.code == "context_length_exceeded"
    assert "secret" not in failure.message and len(failure.message) == 2000


def test_responses_stream_errors_use_event_fields_not_http_error_envelope():
    failure = gateway_failure(502, "Upstream failed")
    payload = failure.stream_payload("responses", sequence_number=12)
    assert payload == {
        "type": "error",
        "code": "upstream",
        "message": "Upstream failed",
        "param": None,
        "sequence_number": 12,
    }
    assert "error" not in payload


def test_gateway_config_repr_never_includes_keys_or_tokens():
    config = GatewayConfig("chat", "https://example.test/v1", "private-upstream-key", "private-local-token")
    assert "private-upstream-key" not in repr(config)
    assert "private-local-token" not in repr(config)


@pytest.mark.parametrize("status,kind", [(401, "authentication"), (403, "permission"), (429, "rate_limit")])
def test_context_code_never_overrides_authentication_permission_or_rate_limit(status, kind):
    assert gateway_failure(status, "failure", code="context_length_exceeded").kind == kind


@pytest.mark.parametrize(
    "exception,status,code",
    [
        (TimeoutError("private"), 504, "upstream_timeout"),
        (URLError(TimeoutError("private")), 504, "upstream_timeout"),
        (URLError("private"), 502, "upstream_transport"),
    ],
)
def test_transport_failure_does_not_expose_raw_exception(exception, status, code):
    def upstream(request, *, timeout):
        raise exception

    config = GatewayConfig("chat", "https://example.test/v1", "key", "local")
    with listener(config, upstream) as url, pytest.raises(HTTPError) as caught:
        post(url, {"model": "m", "input": "Hi"})
    assert caught.value.code == status
    payload = caught.value.read()
    caught.value.close()
    assert json.loads(payload)["error"]["code"] == code
    assert b"private" not in payload


OPENAI_WORDS = "This model's maximum context length is 8192 tokens. However, you requested 9100 tokens."


@pytest.mark.parametrize(
    "status,body,expected",
    [
        (400, {"error": {"message": OPENAI_WORDS}}, True),
        (400, {"error": {"message": "Bad request", "code": "context_length_exceeded"}}, True),
        (422, {"error": {"message": "Input is too long for requested model."}}, True),
        (
            400,
            {
                "error": {
                    "message": "Provider returned error",
                    "metadata": {"raw": json.dumps({"error": {"message": OPENAI_WORDS}})},
                }
            },
            True,
        ),
        (400, {"error": {"message": "max_tokens 64000 exceeds the context window"}}, False),
        (400, {"error": {"message": "temperature must be a number"}}, False),
        (429, {"error": {"message": "too many tokens per minute"}}, False),
    ],
)
def test_prompt_too_long_is_recognized_from_provider_wording(status, body, expected):
    assert prompt_too_long(status, body) is expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        ('{"error":{"message":"screening is down"}}', "Provider returned error: screening is down"),
        ('{"detail":"Function not found"}', "Provider returned error: Function not found"),
        ("model is rate-limited upstream", "Provider returned error: model is rate-limited upstream"),
        ("<html>oops</html>", "Provider returned error"),
        (None, "Provider returned error"),
    ],
)
def test_generic_router_message_gains_the_provider_reason(raw, expected):
    body = {"error": {"message": "Provider returned error", "code": 503, "metadata": {"raw": raw}}}
    assert error_detail(body)[1] == expected


def test_context_failure_uses_the_words_each_client_recognizes():
    failure = gateway_failure(400, OPENAI_WORDS, code="context_length_exceeded")
    assert failure.payload("messages")["error"]["message"].startswith("capability_rejected: prompt_too_long ")
    assert failure.payload("responses")["error"]["code"] == "context_length_exceeded"
    assert failure.payload("responses")["error"]["message"] == OPENAI_WORDS


@pytest.mark.parametrize("client", ["messages", "responses"])
@pytest.mark.parametrize("upstream", ["chat", "messages", "responses"])
def test_gateway_reports_a_full_context_window_so_the_client_compacts(client, upstream):
    raw = json.dumps({"error": {"type": "invalid_request_error", "message": OPENAI_WORDS}}).encode()

    class Upstream(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(400)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    body = {"model": "m", "max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]}
    if client == "responses":
        body = {"model": "m", "max_output_tokens": 5, "input": "hi"}
    try:
        config = GatewayConfig(upstream, f"http://127.0.0.1:{server.server_port}/v1", "upstream-secret", "local-secret")
        with gateway_session(config) as url:
            request = Request(f"{url}/v1/{client}", json.dumps(body).encode(), {"Authorization": "Bearer local-secret"})
            with pytest.raises(HTTPError) as caught:
                urlopen(request, timeout=5)
            error = json.loads(caught.value.read())["error"]
            caught.value.close()
    finally:
        server.shutdown()
        server.server_close()
    if client == "messages":
        assert error["message"].startswith("capability_rejected: prompt_too_long")
    else:
        assert error["code"] == "context_length_exceeded"
