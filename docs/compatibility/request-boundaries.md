# Checks on requests and connections

The gateway is made for programs on the same computer. It listens on `127.0.0.1` only; do not put it behind a public proxy.

## Connections

- A request must state its `Content-Length`. Chunked uploads and repeated length headers are refused.
- The total time limit starts when the connection opens and includes reading the request, so a client that sends very slowly cannot hold a slot for long. A body that takes too long gets 408.
- When too many connections are open, further ones may be closed without an answer.
- Each connection serves one request.

If you run `make_handler` in a server of your own, that server must limit its connections itself.

## JSON

Numbers must be finite and text must be valid Unicode, also inside schemas and object keys. `NaN`, `Infinity`, overflowing numbers and unpaired surrogates are refused, never replaced:

- in a request: 422, before anything is sent;
- in a provider's answer: 502, or a failed stream.

This applies to same-API routes too. In the library, translated conversions check it; copying a body to the same API does not.

## Token usage

Some Chat providers report usage with every chunk, some at the end, some twice. The last report counts. Cache or reasoning counts that are larger than their total are left out.

## Setup pages of the launchers

The setup pages of CodexApter and ClaudApter have their own small server. It accepts at most 16 connections and allows 10 seconds for the headers and 30 seconds for the whole request. Requests without the page's token, or from another origin, get 403.
