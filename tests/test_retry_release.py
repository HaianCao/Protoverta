"""An attempt gives back its budget slot and connection however it ends."""

import io
from email.message import Message
from http.client import IncompleteRead
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from protoverta.error_classes import RetryPolicy
from protoverta.resources import ClientDisconnected
from protoverta.retry import RetryState, open_with_policy

BUSY = b'event: error\ndata: {"type":"error","error":{"type":"overloaded_error","message":"busy"}}\n\n'
TEXT = b'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"text":"hi"}}\n\n'


class Slots:
    def __init__(self):
        self.count, self.held = 0, set()

    def acquire(self):
        self.count += 1
        self.held.add(self.count)
        return self.count

    def release(self, identifier):
        self.held.remove(identifier)  # A second release would be a mistake.

    def cooldown(self, seconds):
        pass


class Stream(io.BytesIO):
    pass


class Budget:
    total_timeout, progress_timeout, started, last_progress = 600, 300, 0, 0

    def __init__(self, on_wait=lambda: None):
        self.on_wait = on_wait

    def clock(self):
        return 0.0

    def remaining(self):
        return 100

    def wait(self, seconds):
        self.on_wait()

    def read(self, response, size, *, streaming=False):
        return response.read(size)

    def progress(self):
        pass

    heard = progress

    def begin_attempt(self, patience):
        pass


def run(answers, slots, budget):
    def opener(request, timeout):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return open_with_policy(
        opener,
        Request("http://provider.test"),
        budget,
        RetryPolicy(),
        "messages",
        streaming=True,
        state=RetryState(),
        admission=slots,
    )


def test_client_leaving_during_the_wait_frees_the_slot_and_the_connection():
    slots, response = Slots(), Stream(BUSY)

    def leave():
        raise ClientDisconnected("gone")

    with pytest.raises(ClientDisconnected):
        run([response], slots, Budget(leave))
    assert not slots.held
    assert response.closed


def test_no_slot_or_connection_is_held_while_waiting():
    slots, first, second = Slots(), Stream(BUSY), Stream(TEXT)
    seen = []
    response, lease = run([first, second], slots, Budget(lambda: seen.append((set(slots.held), first.closed))))
    assert seen == [(set(), True)]
    assert slots.held == {lease}
    assert response.read() == TEXT


def test_an_error_body_cut_off_by_the_provider_is_still_retried():
    class Cut(io.BytesIO):
        def read(self, size=-1):
            raise IncompleteRead(b"")

    slots = Slots()
    broken = HTTPError("http://provider.test", 503, "busy", Message(), Cut())
    response, _ = run([broken, Stream(TEXT)], slots, Budget())
    assert response.read() == TEXT
