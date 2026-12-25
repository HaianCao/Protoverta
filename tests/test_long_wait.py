"""A used-up allowance may name a wait of hours; a CLI must not sleep that long in silence."""

import json
import threading
from http.client import HTTPConnection, HTTPMessage
from http.server import ThreadingHTTPServer
from io import BytesIO
from urllib.error import HTTPError

import pytest

from protoverta.error_classes import RetryPolicy
from protoverta.server import GatewayConfig, make_handler


@pytest.mark.parametrize(
    "policy,wait,seen", [(RetryPolicy(), "3600", None), (RetryPolicy(), "20", "20"), (None, "3600", "3600")]
)
def test_only_a_short_wait_reaches_the_client(policy, wait, seen):
    def upstream(request, *, timeout):
        headers = HTTPMessage()
        headers["Retry-After"] = wait
        body = json.dumps({"error": {"message": "You've used this period's free allowance."}}).encode()
        raise HTTPError(request.full_url, 429, "limited", headers, BytesIO(body))

    config = GatewayConfig("chat", "https://example.invalid/v1", "synthetic", "local", retry_policy=policy)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(config, upstream_open=upstream))
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    try:
        connection = HTTPConnection(*server.server_address, timeout=10)
        body = json.dumps({"model": "m", "input": "hi", "stream": True})
        connection.request("POST", "/v1/responses", body, {"Authorization": "Bearer local"})
        answer = connection.getresponse()
        assert answer.status == 429 and b"free allowance" in answer.read()
        assert answer.getheader("Retry-After") == seen
        connection.close()
    finally:
        server.shutdown()
        server.server_close()
