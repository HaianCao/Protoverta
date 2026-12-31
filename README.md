<div align="center">

<img src="https://raw.githubusercontent.com/HaianCao/Protoverta/main/assets/protoverta_logo.png" alt="Protoverta logo" width="160">

# Protoverta

Universal LLM Protocol Adapter

Chat Completions <-> Messages <-> Responses

One Gateway. Any Protocol. Any Model.

<p>
  <a href="https://haiancao.github.io/Protoverta/"><img alt="Documentation" src="https://img.shields.io/badge/docs-online-2f6f8f?style=flat-square"></a>
  <a href="https://github.com/HaianCao/Protoverta/blob/main/LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/license-MIT-5a4fcf?style=flat-square"></a>
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-3776ab?style=flat-square&logo=python&logoColor=white">
  <img alt="Windows, Linux and macOS" src="https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20%7C%20macOS-0078d4?style=flat-square">
  <img alt="No dependencies" src="https://img.shields.io/badge/dependencies-none-2e7d32?style=flat-square">
  <a href="https://github.com/HaianCao/Protoverta/actions/workflows/ci.yml"><img alt="CI" src="https://img.shields.io/github/actions/workflow/status/HaianCao/Protoverta/ci.yml?branch=main&style=flat-square&label=tests"></a>
  <a href="https://github.com/HaianCao/Protoverta/releases"><img alt="Latest release" src="https://img.shields.io/github/v/release/HaianCao/Protoverta?style=flat-square&label=release"></a>
</p>

</div>

Protoverta converts requests, responses and streams between OpenAI Chat Completions, Anthropic Messages and OpenAI Responses. Use it as a Python library, or run it as a local HTTP gateway in front of any provider.

**To use Codex, Claude Code, Copilot CLI or Antigravity CLI with another provider**, install a launcher. It sets up and runs Protoverta for you:

| Launcher | Runs | Command |
| --- | --- | --- |
| [CodexApter](https://github.com/HaianCao/CodexApter) | OpenAI Codex CLI | `codex-ca` |
| [ClaudApter](https://github.com/HaianCao/ClaudApter) | Claude Code | `claude-ca` |
| [CopilApter](https://github.com/HaianCao/CopilApter) | GitHub Copilot CLI | `copilot-ca` |
| [AntigravApter](https://github.com/HaianCao/AntigravApter) | Google Antigravity CLI | `agy-ca` |

## What it converts

- Text, images, PDFs, function tools and their results, forced tool choice, JSON output formats, sampling settings and usage, in all six directions.
- Complete JSON answers and incremental SSE streams, with framing and lifecycle checked.
- Reasoning between Chat Completions and Responses, when you turn it on.

What cannot keep its meaning is rejected with a clear error, never silently dropped or invented: audio, tools the provider runs itself, signed or encrypted reasoning, and state stored at a provider. The [client profiles](https://haiancao.github.io/Protoverta/compatibility/client-profiles.html) for Codex and Claude Code are more lenient, so that a session does not end over a hint the provider cannot read. Exact rules: [compatibility guides](https://haiancao.github.io/Protoverta/compatibility/index.html).

## Install

Python 3.11 or newer; no dependencies.

```console
python -m pip install protoverta
```

To update, run `python -m pip install --upgrade protoverta`; to remove it, `python -m pip uninstall protoverta`.

## Library

```python
from protoverta import convert_request, convert_response

messages_request = {
    "model": "your-model-id",
    "max_tokens": 256,
    "messages": [{"role": "user", "content": "Hello"}],
}

chat_request = convert_request(messages_request, "messages", "chat")
# messages_response = convert_response(chat_response, "chat", "messages")
```

Protocol names are `chat`, `messages` and `responses`. `ConversionError` means that the request or answer cannot be converted. For streams, feed `StreamTranscoder` the provider's bytes and call `finish()` at the end; see [Using the library](https://haiancao.github.io/Protoverta/library.html).

## Gateway

```powershell
$env:PROTOVERTA_UPSTREAM_KEY = "your-provider-key"
$env:PROTOVERTA_LOCAL_TOKEN = "a-long-random-local-token"
protoverta --upstream-protocol chat --upstream-base-url https://provider.example/v1 --upstream-key-env PROTOVERTA_UPSTREAM_KEY --inbound-token-env PROTOVERTA_LOCAL_TOKEN --port 8765
```

The gateway listens on `127.0.0.1` only and accepts `POST /v1/chat/completions`, `/v1/messages` and `/v1/responses` with `Authorization: Bearer <local token>`. The base URL is the provider's exact API prefix, usually ending in `/v1`.

It can also retry temporary provider errors, leave out request parts a provider refuses, count tokens, limit requests across processes and write diagnostics without any message content. These are off until you turn them on; see [Running the gateway](https://haiancao.github.io/Protoverta/gateway.html).

## Documentation

| | |
|---|---|
| [Getting started](https://haiancao.github.io/Protoverta/getting-started.html) | First conversion and first gateway |
| [Running the gateway](https://haiancao.github.io/Protoverta/gateway.html) | Options, limits, use from Python |
| [HTTP API](https://haiancao.github.io/Protoverta/http-api.html) | Endpoints, headers and error codes |
| [Retries](https://haiancao.github.io/Protoverta/retries.html) | What is sent again, and when |
| [Command reference](https://haiancao.github.io/Protoverta/cli.html) | Every option |
| [Compatibility guides](https://haiancao.github.io/Protoverta/compatibility/index.html) | What each feature converts and rejects |
| [Providers](https://haiancao.github.io/Protoverta/compatibility/providers.html) | How providers differ, and settings for common ones |
| [Python API](https://haiancao.github.io/Protoverta/api/index.html) | Classes and functions |

## Contributing

See [CONTRIBUTING.md](https://github.com/HaianCao/Protoverta/blob/main/CONTRIBUTING.md) for the setup and checks, and [SECURITY.md](https://github.com/HaianCao/Protoverta/blob/main/SECURITY.md) to report a security issue. Never commit API keys or private conversations.

Protoverta is licensed under the [MIT License](https://github.com/HaianCao/Protoverta/blob/main/LICENSE).
