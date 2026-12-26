"""Upstream requests carry Protoverta's name: some firewalls block Python's default."""

import io
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen

from protoverta.discovery import USER_AGENT, fetch_catalog
from protoverta.server import GatewayConfig, make_handler


def test_model_list_names_protoverta_unless_the_caller_names_itself():
    seen = []

    def opener(request, timeout):
        seen.append(request.get_header("User-agent"))
        return io.BytesIO(json.dumps({"data": [{"id": "m"}]}).encode())

    fetch_catalog("https://p.test/v1", {}, upstream_open=opener)
    fetch_catalog("https://p.test/v1", {"User-Agent": "launcher/1"}, upstream_open=opener)
    assert seen == [USER_AGENT, "launcher/1"] and USER_AGENT.startswith("Protoverta/")


def test_gateway_generation_names_protoverta():
    seen = []

    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            seen.append(self.headers["User-Agent"])
            message = {"role": "assistant", "content": "hi"}
            body = json.dumps(
                {
                    "id": "c",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "m",
                    "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    config = GatewayConfig("chat", f"http://127.0.0.1:{upstream.server_port}/v1", "k", "t")
    gateway = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(config))
    for server in (upstream, gateway):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        request = Request(
            f"http://127.0.0.1:{gateway.server_port}/v1/chat/completions",
            json.dumps({"model": "m", "messages": [{"role": "user", "content": "x"}]}).encode(),
            {"Authorization": "Bearer t", "Content-Type": "application/json"},
        )
        with urlopen(request, timeout=10) as response:
            assert response.status == 200
        assert seen == [USER_AGENT]
    finally:
        for server in (gateway, upstream):
            server.shutdown()
            server.server_close()
