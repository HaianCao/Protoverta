"""A provider may take a request and never answer; the CLI must not wait in vain."""

import json
import threading
import time
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from protoverta.error_classes import RetryPolicy
from protoverta.server import GatewayConfig, make_handler

LIMIT = 1.5
ANSWER = [
    {"id": "c", "model": "m", "choices": [{"index": 0, "delta": {"content": "hello"}, "finish_reason": None}]},
    {"id": "c", "model": "m", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
]


def serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    return server


def ask(behaviours, policy=None, stream=True):
    """Ask once; the provider acts as each of ``behaviours`` says, then answers."""
    seen, log, closing = [], [], threading.Event()

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            seen.append(1)
            how = behaviours[len(seen) - 1] if len(seen) <= len(behaviours) else "answer"
            if how == "nothing":
                closing.wait(10)
                return
            if how == "slow":
                closing.wait(LIMIT * 0.7)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if how == "headers":
                self.wfile.flush()
                closing.wait(10)
                return
            while how == "comments" and not closing.wait(0.1):
                try:
                    self.wfile.write(b": waiting\n\n")
                except OSError:
                    return
            self.wfile.write(b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in ANSWER))
            self.wfile.write(b"data: [DONE]\n\n")

    provider = serve(Provider)
    config = GatewayConfig(
        "chat",
        f"http://127.0.0.1:{provider.server_port}/v1",
        "synthetic",
        "local",
        client_profile="codex",
        timeout=LIMIT,
        progress_timeout=LIMIT,
        retry_policy=policy or RetryPolicy(delay_seconds=30, jitter=0),
        retry_log=log.append,
    )
    gateway = serve(make_handler(config))
    started = time.perf_counter()
    try:
        connection = HTTPConnection(*gateway.server_address, timeout=10)
        body = json.dumps({"model": "m", "input": "hi", "stream": stream})
        connection.request("POST", "/v1/responses", body, {"Authorization": "Bearer local"})
        answer = connection.getresponse()
        text = answer.read().decode()
        connection.close()
        return answer.status, text, len(seen), log, time.perf_counter() - started
    finally:
        closing.set()
        for server in (gateway, provider):
            server.shutdown()
            server.server_close()


@pytest.mark.parametrize("how", ["nothing", "headers"])
def test_a_provider_that_sends_nothing_is_asked_again_early(how):
    status, text, requests, log, seconds = ask([how])
    assert status == 200 and "hello" in text and requests == 2
    assert seconds < LIMIT and "sent no answer" in log[0]


def test_a_provider_that_only_shows_it_is_alive_gets_the_full_time():
    status, text, requests, _, seconds = ask(["comments"])
    assert status == 200 and "hello" in text and requests == 2 and seconds >= LIMIT * 0.9


def test_a_slow_model_answers_the_second_request():
    status, text, requests, _, _ = ask(["slow", "slow"])
    assert status == 200 and "hello" in text and requests == 2


def test_silence_twice_is_reported():
    status, text, requests, log, _ = ask(["nothing"] * 3)
    assert status == 504 and "no content progress" in text and requests == 2
    assert "gave up after 1 retries" in log[-1]


@pytest.mark.parametrize("options", [{"policy": RetryPolicy(enabled=False)}, {"stream": False}])
def test_no_second_request_without_retries_or_streaming(options):
    status, _, requests, _, seconds = ask(["nothing"], **options)
    assert status == 504 and requests == 1 and seconds >= LIMIT * 0.9
