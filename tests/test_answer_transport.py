"""Answers over connections that do not behave: compressed, cut at the end or left open."""

import gzip
import io
import json
import socket
import threading
import time
import zlib
from email.message import Message
from urllib.request import Request, urlopen

import pytest
from test_same_api_repairs import EXPECTED, STREAMS, understood, wire

from protoverta.compression import uncompressed
from protoverta.core import Protocol
from protoverta.server import GatewayConfig, gateway_session

HEAD = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
STAYS_OPEN = 20


def chunked(raw, *, end=b"0\r\n\r\n"):
    pieces = (raw[start : start + 50] for start in range(0, len(raw), 50))
    return b"".join(b"%x\r\n%s\r\n" % (len(piece), piece) for piece in pieces) + end


ANSWERS = {
    "whole": lambda raw: f"{HEAD}Transfer-Encoding: chunked\r\n\r\n".encode() + chunked(raw),
    "without the last chunk": lambda raw: f"{HEAD}Transfer-Encoding: chunked\r\n\r\n".encode() + chunked(raw, end=b""),
    "gzip": lambda raw: f"{HEAD}Content-Encoding: gzip\r\n\r\n".encode() + gzip.compress(raw),
    "deflate": lambda raw: f"{HEAD}Content-Encoding: deflate\r\n\r\n".encode() + zlib.compress(raw),
    "never closed": lambda raw: f"{HEAD}\r\n".encode() + raw,
}


class Provider:
    """Answers one request with exactly these bytes."""

    def __init__(self, answer, *, stays_open=False):
        self.answer, self.done = answer, threading.Event()
        self.stays_open = stays_open
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.listener.getsockname()[1]}/v1"
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self):
        connection, _ = self.listener.accept()
        with connection, connection.makefile("rb") as request:
            length = 0
            while line := request.readline().strip():
                name, _, value = line.partition(b":")
                if name.lower() == b"content-length":
                    length = int(value)
            request.read(length)
            connection.sendall(self.answer)
            if self.stays_open:
                self.done.wait(STAYS_OPEN)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.done.set()
        self.listener.close()
        self.thread.join(5)


def ask(provider, protocol):
    config = GatewayConfig(
        Protocol(protocol),
        provider.url,
        "provider-key",
        "local-token",
        adapt_requests=True,
        cli_notices=True,
        messages_usage_policy="deferred",
        **({} if protocol == "messages" else {"client_profile": "claude"}),
    )
    tool = {"name": "Read", "input_schema": {"type": "object", "properties": {"a": {"type": "integer"}}}}
    body = {
        "model": "m",
        "stream": True,
        "max_tokens": 100,
        "tools": [tool],
        "messages": [{"role": "user", "content": "hi"}],
    }
    with gateway_session(config) as origin:
        headers = {"Authorization": "Bearer local-token", "Content-Type": "application/json"}
        with urlopen(Request(f"{origin}/v1/messages", json.dumps(body).encode(), headers), timeout=30) as response:
            return response.read()


@pytest.mark.parametrize("protocol", STREAMS)
@pytest.mark.parametrize("connection", ANSWERS)
def test_a_whole_answer_arrives_however_the_connection_ends(connection, protocol):
    started = time.monotonic()
    answer = ANSWERS[connection](wire(protocol, STREAMS[protocol]))
    with Provider(answer, stays_open=connection == "never closed") as provider:
        assert understood("messages", ask(provider, protocol)) == EXPECTED
    assert time.monotonic() - started < STAYS_OPEN / 2


def test_an_answer_cut_in_the_middle_is_an_error():
    raw = wire("messages", STREAMS["messages"][:-2])
    with Provider(ANSWERS["without the last chunk"](raw)) as provider:
        answer = ask(provider, "messages")
    assert b"event: error" in answer and b"IncompleteRead" in answer
    assert b"message_stop" not in answer


def compressed(raw, encoding="gzip"):
    response = io.BytesIO(raw)
    response.headers = Message()
    response.headers["Content-Encoding"] = encoding
    return response


def test_compressed_content_is_read_in_the_sizes_asked_for():
    content = bytes(200_000) + b"end"
    assert uncompressed(compressed(gzip.compress(content))).read() == content
    reader = uncompressed(compressed(gzip.compress(content), " GZIP "))
    pieces = iter(lambda: reader.read1(1000), b"")
    assert max(map(len, sizes := list(pieces))) == 1000
    assert b"".join(sizes) == content
    assert (reader.read(0), reader.read(5)) == (b"", b"")


def test_events_of_a_compressed_stream_are_not_held_back():
    packer = zlib.compressobj(wbits=31)
    first = packer.compress(b"data: 1\n\n") + packer.flush(zlib.Z_SYNC_FLUSH)
    assert uncompressed(compressed(first)).read1(4096) == b"data: 1\n\n"


def test_unreadable_compressed_content_is_a_transport_error():
    with pytest.raises(OSError, match="unreadable compressed answer"):
        uncompressed(compressed(b"not compressed")).read()


def test_other_responses_stay_as_they_are():
    for response in (io.BytesIO(b"x"), compressed(b"x", "identity")):
        assert uncompressed(response) is response
