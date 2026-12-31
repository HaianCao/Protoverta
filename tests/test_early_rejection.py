"""A request refused before its body was read must still deliver the HTTP error."""

import http.client
from urllib.parse import urlsplit

import pytest

from protoverta.server import GatewayConfig, gateway_session


@pytest.mark.parametrize("size", [400_000, 20_000_000])
@pytest.mark.parametrize(
    "path,token,status",
    [("/v1/responses", "wrong", 401), ("/v1/unknown", "local", 404), ("/v1/messages", "local", 413)],
)
def test_unread_body_does_not_reset_the_connection(path, token, status, size):
    config = GatewayConfig("chat", "https://example.invalid/v1", "synthetic", "local", max_body_bytes=300_000)
    with gateway_session(config) as url:
        for _ in range(8):
            connection = http.client.HTTPConnection("127.0.0.1", urlsplit(url).port, timeout=5)
            connection.request("POST", path, b"x" * size, {"Authorization": "Bearer " + token})
            assert connection.getresponse().status == status
            connection.close()
