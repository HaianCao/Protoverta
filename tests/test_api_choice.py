"""A model the provider serves only through another of its APIs."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from protoverta.adaptation import RequestAdapter
from protoverta.api_choice import ModelApis, config_for_api, may_change_api
from protoverta.capabilities import CapabilityRegistry
from protoverta.core import Protocol
from protoverta.error_classes import RetryPolicy, classify, other_apis
from protoverta.gateway_handler import GatewayHandler
from protoverta.model_snapshot import ModelSnapshot, SnapshotModel
from protoverta.provider_profiles import ProviderProfiles
from protoverta.server import GatewayConfig, gateway_session

PATHS = {"/v1/chat/completions": "chat", "/v1/messages": "messages", "/v1/responses": "responses"}
COMPACT = "/v1/responses/compact"
KILO = "This model does not support the {} API, please use any of: {}"


@pytest.mark.parametrize(
    ("status", "message", "current", "expected"),
    [
        (
            400,
            "This model does not support the messages API, please use any of: chat_completions",
            "messages",
            ("chat",),
        ),
        (400, KILO.format("chat_completions", "messages, responses"), "chat", ("responses", "messages")),
        (404, "This model is only supported in v1/responses and not in v1/chat/completions.", "chat", ("responses",)),
        (
            404,
            "This is not a chat model and thus not supported in the v1/chat/completions endpoint. Did you mean to use v1/completions?",
            "chat",
            ("responses", "messages"),
        ),
        (
            400,
            'model "gpt-5.1-x" is not accessible via the /chat/completions endpoint',
            "chat",
            ("responses", "messages"),
        ),
        (400, "The model only supports the Responses API.", "chat", ("responses",)),
        (400, "The model only supports the Responses API.", "responses", ()),
        (429, "This model does not support the messages API", "messages", ()),
        (400, "This model does not support images in the messages API", "messages", ()),
        (
            400,
            "This model does not support assistant message prefill. The conversation must end with a user message.",
            "messages",
            (),
        ),
        (400, "messages: at least one message is required", "messages", ()),
        (404, "The model x does not exist", "chat", ()),
        (
            400,
            "Function tools with reasoning_effort are not supported in /v1/chat/completions. Use /v1/responses.",
            "chat",
            (),
        ),
    ],
)
def test_wording_of_a_refused_api(status, message, current, expected):
    body = json.dumps({"error": {"message": message}})
    assert other_apis(status, body, current) == expected
    assert other_apis(status, json.dumps({"error": message}), current) == expected
    if expected:
        assert classify(status, body) == "invalid_request"


def answer(api, text="PONG"):
    if api == "chat":
        return [
            {
                "id": "c",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "m",
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}],
            },
            {
                "id": "c",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "m",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
            },
        ]
    if api == "messages":
        return [
            {
                "type": "message_start",
                "message": {
                    "id": "m",
                    "type": "message",
                    "role": "assistant",
                    "model": "m",
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 3, "output_tokens": 0},
                },
            },
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": 1},
            },
            {"type": "message_stop"},
        ]
    item = {
        "id": "i",
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }
    response = {
        "id": "r",
        "object": "response",
        "created_at": 1,
        "status": "in_progress",
        "model": "m",
        "output": [],
        "error": None,
        "incomplete_details": None,
        "usage": None,
    }
    done = {
        **response,
        "status": "completed",
        "output": [item],
        "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
    }
    events = [
        {"type": "response.created", "response": response},
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {**item, "status": "in_progress", "content": []},
        },
        {
            "type": "response.content_part.added",
            "item_id": "i",
            "output_index": 0,
            "content_index": 0,
            "part": {"type": "output_text", "text": "", "annotations": []},
        },
        {"type": "response.output_text.delta", "item_id": "i", "output_index": 0, "content_index": 0, "delta": text},
        {"type": "response.output_text.done", "item_id": "i", "output_index": 0, "content_index": 0, "text": text},
        {
            "type": "response.content_part.done",
            "item_id": "i",
            "output_index": 0,
            "content_index": 0,
            "part": item["content"][0],
        },
        {"type": "response.output_item.done", "output_index": 0, "item": item},
        {"type": "response.completed", "response": done},
    ]
    return [{**event, "sequence_number": number} for number, event in enumerate(events)]


@contextmanager
def provider(serve):
    """A provider; ``serve(api, body)`` returns an error ``(status, message)`` or None for an answer."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            path = self.path.partition("?")[0]
            api = "compact" if path == COMPACT else PATHS[path]
            seen.append((api, body))
            error = serve(api, body)
            if error is None:
                sent = "".join(
                    f"event: {e.get('type', 'message')}\ndata: {json.dumps(e)}\n\n"
                    if api != "chat"
                    else f"data: {json.dumps(e)}\n\n"
                    for e in answer(api)
                )
                raw, kind, status = (
                    (sent + ("data: [DONE]\n\n" if api == "chat" else "")).encode(),
                    "text/event-stream",
                    200,
                )
            else:
                status, message = error
                raw, kind = json.dumps({"error": message}).encode(), "application/json"
                if message == "<html>":
                    raw, kind = b"<html></html>", "text/html; charset=utf-8"
                elif status == 200:
                    raw = b"event: error\ndata: " + json.dumps({"type": "error", "error": message}).encode() + b"\n\n"
                    kind = "text/event-stream"
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", seen
    finally:
        server.shutdown()
        server.server_close()


TOOL = {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}


def ask(url, token, client, model="m", text="ping"):
    body = {"model": model, "stream": True}
    if client == "messages":
        body |= {
            "max_tokens": 100,
            "messages": [{"role": "user", "content": text}],
            "tools": [{"name": "Read", "input_schema": TOOL}],
        }
    else:
        body |= {
            "input": [{"role": "user", "content": [{"type": "input_text", "text": text}]}],
            "tools": [{"type": "function", "name": "read", "parameters": TOOL}],
        }
    connection = HTTPConnection(url.removeprefix("http://").split("/")[0], timeout=20)
    connection.request(
        "POST",
        f"/v1/{client}",
        json.dumps(body),
        {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    response = connection.getresponse()
    result = response.status, response.read().decode()
    connection.close()
    return result


@contextmanager
def gateway(base, upstream, client, log=None, **options):
    translated = upstream != client
    defaults = {
        "client_profile": ("claude" if client == "messages" else "codex") if translated else "strict",
        "messages_usage_policy": "deferred" if translated else "strict",
        "reasoning_output": "omit" if translated else "reject",
        "adapt_requests": True,
        "retry_policy": RetryPolicy(),
        "retry_log": log,
        "default_max_output_tokens": 4096,
    }
    with gateway_session(GatewayConfig(Protocol(upstream), base, "key", "token", **{**defaults, **options})) as session:
        yield getattr(session, "url", session)


ROUTES = [
    (client, upstream, only)
    for client in ("messages", "responses")
    for upstream in PATHS.values()
    for only in PATHS.values()
    if only != upstream
]


@pytest.mark.parametrize(("client", "upstream", "only"), ROUTES)
def test_the_request_goes_to_the_api_the_model_has_and_stays_there(client, upstream, only):
    names = {"chat": "chat_completions"}

    def serve(api, body):
        return None if api == only else (400, KILO.format(names.get(api, api), names.get(only, only)))

    log = []
    with provider(serve) as (base, seen), gateway(base, upstream, client, log.append) as url:
        for _ in range(2):
            status, text = ask(url, "token", client)
            assert status == 200, text
            assert "PONG" in text
    assert [api for api, _ in seen] == [upstream, only, only]
    assert all(body["tools"] for _, body in seen)
    assert log == [f"changed API: the provider does not serve m through {upstream}; trying {only}"]


def test_other_models_keep_the_configured_api():
    def serve(api, body):
        return (
            (400, KILO.format("messages", "chat_completions")) if api == "messages" and body["model"] == "m" else None
        )

    with provider(serve) as (base, seen), gateway(base, "messages", "messages") as url:
        for model in ("m", "other", "m"):
            assert ask(url, "token", "messages", model)[0] == 200
    assert [api for api, _ in seen] == ["messages", "chat", "messages", "chat"]


def test_an_api_the_provider_lacks_is_passed_over():
    def serve(api, body):
        return {
            "chat": (400, "This model is not supported in the v1/chat/completions endpoint"),
            "responses": (404, "not found"),
        }.get(api)

    with provider(serve) as (base, seen), gateway(base, "chat", "messages") as url:
        for _ in range(2):
            assert ask(url, "token", "messages")[0] == 200
    assert [api for api, _ in seen] == ["chat", "responses", "messages", "messages"]


@pytest.mark.parametrize("instead", [(404, "not found"), (400, KILO.format("chat_completions", "messages"))])
def test_without_a_working_api_the_first_refusal_is_reported_at_once(instead):
    def serve(api, body):
        return (400, KILO.format("messages", "chat_completions")) if api == "messages" else instead

    log = []
    with provider(serve) as (base, seen), gateway(base, "messages", "messages", log.append) as url:
        for _ in range(2):
            status, text = ask(url, "token", "messages")
            assert status == 400
            assert "does not support the messages API" in text
    assert [api for api, _ in seen] == ["messages", "chat"] * 2
    assert len([line for line in log if line.startswith("not retried: ")]) == 2


def test_a_failure_of_the_new_api_is_reported_as_it_is():
    def serve(api, body):
        return (400, KILO.format("messages", "chat_completions")) if api == "messages" else (402, "no credit left")

    with provider(serve) as (base, seen), gateway(base, "messages", "messages") as url:
        status, text = ask(url, "token", "messages")
    assert (status, "no credit left" in text) == (402, True)
    assert [api for api, _ in seen] == ["messages", "chat"]


def test_the_api_is_kept_without_adaptation_but_the_refusal_is_not_repeated():
    def serve(api, body):
        return 400, KILO.format("messages", "chat_completions")

    with provider(serve) as (base, seen), gateway(base, "messages", "messages", adapt_requests=False) as url:
        assert ask(url, "token", "messages")[0] == 400
    assert [api for api, _ in seen] == ["messages"]


REFUSED = KILO.format("messages", "chat_completions")
UNNAMED = "This model does not support the messages API"


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("The model does not support Chat Completions API", ("responses", "messages")),
        ("/v1/chat/completions is not supported for this model", ("responses", "messages")),
        ("The chatCompletion operation does not work with the specified model, x.", ("responses", "messages")),
        ("The Chat Completions API is not available for model `x`. Use the Responses API instead.", ("responses",)),
        ("The model does not support chat completions with tools", ()),
        ("The model does not support chat completions when stream is true", ()),
        ("Chat completions do not support images for this model", ()),
        ("chat completions: this model does not support temperature", ()),
    ],
)
def test_more_wordings_of_a_refused_api(message, expected):
    assert other_apis(400, json.dumps({"error": {"message": message}}), "chat") == expected


@pytest.mark.parametrize("status", [400, 403, 404, 405, 422, 500, 501, 503])
def test_the_words_count_whatever_the_status(status):
    with (
        provider(lambda api, body: (status, REFUSED) if api == "messages" else None) as (base, seen),
        gateway(base, "messages", "messages") as url,
    ):
        assert ask(url, "token", "messages")[0] == 200
    assert [api for api, _ in seen] == ["messages", "chat"]


@pytest.mark.parametrize("status", [307, 401, 403, 404, 405])
def test_an_api_that_does_not_take_the_request_never_hides_the_first_refusal(status):
    with (
        provider(lambda api, body: (400, UNNAMED) if api == "messages" else (status, "no")) as (base, _),
        gateway(base, "messages", "messages") as url,
    ):
        code, text = ask(url, "token", "messages")
    assert code == 400
    assert "does not support the messages API" in text


@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_key_at_the_only_api_of_a_model_is_the_reason_given(status):
    """Otherwise the user would look for another API instead of a plan that includes the model."""
    denied = (status, "This model needs a paid plan")
    log = []
    with (
        provider(lambda api, body: (400, REFUSED) if api == "messages" else denied) as (base, seen),
        gateway(base, "messages", "messages", log.append) as url,
    ):
        answers = [ask(url, "token", "messages") for _ in range(2)]
    assert [(code, "needs a paid plan" in text) for code, text in answers] == [(status, True)] * 2
    assert [api for api, _ in seen] == ["messages", "chat"] * 2
    assert ["needs a paid plan" in line for line in log if line.startswith("not retried")] == [True, True]


def test_a_refused_key_everywhere_is_reported_as_such():
    revoked = []

    def serve(api, body):
        return (401, "This key was revoked") if revoked else (400, REFUSED) if api == "messages" else (402, "no credit")

    with provider(serve) as (base, _), gateway(base, "messages", "messages") as url:
        assert ask(url, "token", "messages")[0] == 402
        revoked.append(True)
        status, text = ask(url, "token", "messages")
    assert (status, "was revoked" in text) == (401, True)


def test_a_refusal_inside_a_stream_changes_the_api():
    def serve(api, body):
        return (200, {"message": REFUSED}) if api == "messages" else None

    with provider(serve) as (base, seen), gateway(base, "messages", "messages") as url:
        for _ in range(2):
            assert ask(url, "token", "messages")[0] == 200
    assert [api for api, _ in seen] == ["messages", "chat", "chat"]


def test_the_key_is_sent_the_way_the_other_api_expects():
    config = GatewayConfig(
        Protocol.MESSAGES, "https://x.test/v1", "k", "t", auth_style="x-api-key", adapt_requests=True
    )
    assert config_for_api(config, Protocol.MESSAGES, Protocol.CHAT).auth_style == "bearer"
    config = replace(config, upstream_protocol=Protocol.CHAT)
    assert config_for_api(config, Protocol.RESPONSES, Protocol.RESPONSES).auth_style == "x-api-key"


@pytest.mark.parametrize("client", ["messages", "responses"])
def test_a_request_that_waited_is_converted_again_after_the_api_changed(client):
    """One request waits for a rate limit while another one finds the model's API."""
    busy = [True]

    def serve(api, body):
        if api == client:
            return (429, "slow down") if busy.pop() else (400, KILO.format(client, "chat_completions"))
        return None if body.get("messages") and "stream_options" in body else (400, "not a chat request")

    policy = RetryPolicy(delay_seconds=6, jitter=0)
    with (
        provider(serve) as (base, seen),
        gateway(base, client, client, cli_notices=True, retry_policy=policy) as url,
    ):
        waiting = ask(url, "token", client, text="first")
        busy.append(False)
        assert "PONG" in ask(url, "token", client, text="second")[1]
        answered = ask(url, "token", client, text="first")
    assert "PONG" not in waiting[1]
    assert "PONG" in answered[1], answered
    assert [api for api, _ in seen] == [client, client, "chat", "chat"]


def test_parallel_requests_all_reach_the_api():
    with (
        provider(lambda api, body: (400, REFUSED) if api == "messages" else None) as (base, seen),
        gateway(base, "messages", "messages") as url,
        ThreadPoolExecutor(8) as pool,
    ):
        answers = list(pool.map(lambda n: ask(url, "token", "messages", text=f"n{n}"), range(24)))
    assert {status for status, _ in answers} == {200}
    assert sum(api == "chat" for api, _ in seen) == 24
    assert sum(api == "messages" for api, _ in seen) <= 8


def test_a_model_that_moves_back_is_followed():
    only = ["chat"]
    names = {"chat": "chat_completions"}

    def serve(api, body):
        return None if api == only[0] else (400, KILO.format(names.get(api, api), names.get(only[0], only[0])))

    with provider(serve) as (base, seen), gateway(base, "messages", "messages") as url:
        for only[0] in ("chat", "messages", "responses"):
            assert ask(url, "token", "messages")[0] == 200
    assert [api for api, _ in seen] == ["messages", "chat", "chat", "messages", "messages", "responses"]


def test_an_assumed_api_that_does_not_exist_is_not_kept():
    """The first request meets a rate limit there, so only the next one learns that it does not exist."""
    chat = [(404, "unknown path"), (402, "no credit left")]
    log = []

    def serve(api, body):
        return (400, UNNAMED) if api == "messages" else {"chat": chat[-1:]}.get(api, [None])[0]

    with provider(serve) as (base, seen), gateway(base, "messages", "messages", log.append) as url:
        assert ask(url, "token", "messages")[0] == 402
        chat.pop()
        for _ in range(2):
            assert ask(url, "token", "messages")[0] == 200
    assert [api for api, _ in seen] == ["messages", "chat", "chat", "messages", "responses", "responses"]


def test_a_block_by_the_provider_is_not_mistaken_for_a_missing_api():
    blocked = []

    def serve(api, body):
        return (400, REFUSED) if api == "messages" else (blocked or [None])[0]

    with provider(serve) as (base, seen), gateway(base, "messages", "messages") as url:
        assert ask(url, "token", "messages")[0] == 200
        blocked.append((403, "Your key has no access"))
        status, text = ask(url, "token", "messages")
    assert (status, "no access" in text) == (403, True)
    assert [api for api, _ in seen] == ["messages", "chat", "chat"]


def test_the_report_names_the_refusal_and_not_the_missing_api():
    log = []
    with (
        provider(lambda api, body: (400, REFUSED) if api == "messages" else (404, "unknown path")) as (base, _),
        gateway(base, "messages", "messages", log.append) as url,
    ):
        ask(url, "token", "messages")
    failures = [line for line in log if line.startswith("not retried")]
    assert len(failures) == 1
    assert "does not support the messages API" in failures[0]


@pytest.mark.parametrize(
    "exact",
    [
        {"adapt_requests": False},
        {"capabilities": CapabilityRegistry([])},
        {"provider_profiles": ProviderProfiles([])},
        {
            "upstream_protocol": Protocol.CHAT,
            "upstream_base_url": "https://openrouter.ai/api/v1",
            "openrouter_provider": "x",
        },
    ],
)
def test_settings_checked_for_one_api_keep_it(exact):
    options = {"upstream_protocol": Protocol.MESSAGES, "upstream_base_url": "https://x.test/v1", "adapt_requests": True}
    assert may_change_api(GatewayConfig(**options, upstream_api_key="k", inbound_token="t"), Protocol.MESSAGES)
    config = GatewayConfig(**{**options, **exact}, upstream_api_key="k", inbound_token="t")
    assert not may_change_api(config, Protocol.MESSAGES)


def test_a_web_page_in_place_of_an_api_is_passed_over():
    def serve(api, body):
        return {"messages": (400, UNNAMED), "chat": (200, "<html>")}.get(api)

    with provider(serve) as (base, seen), gateway(base, "messages", "messages") as url:
        assert ask(url, "token", "messages")[0] == 200
    assert [api for api, _ in seen] == ["messages", "chat", "responses"]


@pytest.mark.parametrize("stream", [True, False])
def test_requests_from_other_clients_keep_their_api(stream):
    """A Chat client chose its API itself, and gets the refusal as it is."""
    refusal = KILO.format("chat_completions", "messages")
    with provider(lambda api, body: (400, refusal)) as (base, seen), gateway(base, "chat", "responses") as url:
        connection = HTTPConnection(url.removeprefix("http://").split("/")[0], timeout=20)
        body = {"model": "m", "stream": stream, "messages": [{"role": "user", "content": "ping"}]}
        connection.request("POST", "/v1/chat/completions", json.dumps(body), {"Authorization": "Bearer token"})
        assert connection.getresponse().status == 400
        connection.close()
    assert [api for api, _ in seen] == ["chat"]


def test_compaction_stays_with_the_configured_api():
    refusal = KILO.format("responses", "chat_completions")
    with provider(lambda api, body: (400, refusal)) as (base, seen), gateway(base, "responses", "responses") as url:
        connection = HTTPConnection(url.removeprefix("http://").split("/")[0], timeout=20)
        body = {"model": "m", "input": [{"role": "user", "content": "ping"}]}
        connection.request("POST", "/v1/responses/compact", json.dumps(body), {"Authorization": "Bearer token"})
        assert connection.getresponse().status == 400
        connection.close()
    assert [api for api, _ in seen] == ["compact"]


def test_the_observer_sees_the_api_that_answered():
    seen = []
    with provider(lambda api, body: (400, REFUSED) if api == "messages" else None) as (base, _):
        config = GatewayConfig(Protocol.MESSAGES, base, "key", "token", adapt_requests=True)
        with gateway_session(config, observer=seen.append) as session:
            ask(getattr(session, "url", session), "token", "messages")
    assert [(item.protocol, item.upstream_protocol, item.outcome) for item in seen] == [("messages", "chat", "success")]


@pytest.mark.parametrize("upstream", list(Protocol))
@pytest.mark.parametrize(("client", "profile"), [(Protocol.MESSAGES, "claude"), (Protocol.RESPONSES, "codex")])
def test_a_route_is_configured_like_the_launchers_configure_it(client, profile, upstream):
    base = GatewayConfig(
        Protocol.MESSAGES,
        "https://x.test/v1",
        "k",
        "t",
        adapt_requests=True,
        client_tool_search="function",
        messages_system_models=("m",),
        model_snapshot=ModelSnapshot("https://x.test/v1", Protocol.MESSAGES, (SnapshotModel("m", "m"),)),
    )
    route = config_for_api(base, client, upstream)
    translated = client != upstream
    assert route.model_snapshot is None
    assert route.messages_system_models == ()
    assert route.client_profile == (profile if translated else "strict")
    assert route.tool_names == ("alias" if translated else "reject")
    assert route.client_tool_search == ("function" if translated else "reject")
    assert route.namespace_tools == ("flatten" if translated and profile == "codex" else "reject")
    assert route.messages_usage_policy == ("deferred" if translated else "strict")
    assert route.reasoning_output == ("omit" if translated else "reject")
    assert route.public_reasoning == ({client, upstream} == {Protocol.CHAT, Protocol.RESPONSES})
    assert not may_change_api(base, Protocol.CHAT)


def test_a_moderated_request_is_reported_even_through_an_assumed_api():
    moderated = (403, "Flagged by the content policy")
    with (
        provider(lambda api, body: (400, REFUSED) if api == "messages" else moderated) as (base, _),
        gateway(base, "messages", "messages") as url,
    ):
        status, text = ask(url, "token", "messages")
    assert (status, "content policy" in text) == (403, True)


def test_an_api_is_assumed_until_it_answered():
    apis = ModelApis()
    assert apis.get("m") is None
    apis.assume("m", Protocol.CHAT)
    apis.accepted("m", Protocol.RESPONSES)  # A slow answer of the API that was used before.
    assert apis.is_assumed("m")
    apis.accepted("m", Protocol.CHAT)
    apis.assume("m", Protocol.CHAT)  # A parallel request found the same.
    assert not apis.is_assumed("m")
    apis.forget("m")
    assert apis.get("m") is None
    for unusable in (None, ["m"], {}):
        apis.assume(unusable, Protocol.CHAT)
        assert apis.get(unusable) is None
        assert not apis.is_assumed(unusable)


def test_leaving_out_options_does_not_answer_a_refused_api():
    body = {"model": "m", "max_tokens": 9, "metadata": {}, "messages": [{"role": "user", "content": "hi"}]}
    request = RequestAdapter("messages").start(json.dumps(body).encode())
    assert not request.refused(400, json.dumps({"error": REFUSED}))


def test_the_request_body_is_released_when_the_answer_starts(monkeypatch):
    """A request can be 32 MB, and an answer can take many minutes."""
    kept = []
    stream = GatewayHandler._stream

    def watched(self, *args):
        kept.append(self._body)
        stream(self, *args)

    monkeypatch.setattr(GatewayHandler, "_stream", watched)
    with provider(lambda api, body: None) as (base, _), gateway(base, "chat", "messages") as url:
        assert ask(url, "token", "messages")[0] == 200
    assert kept == [None]
