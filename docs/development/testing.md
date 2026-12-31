# Testing

Everything here runs without API keys and without touching your installed CLIs or settings, unless it says otherwise. Install the extras you need in a separate environment, for example `python -m pip install -e ".[test,typing]"`.

## Everyday checks

```console
python -m pytest
python -m ruff check src tests sdk_tests scripts fuzz_tests
python -m ruff format --check src tests sdk_tests scripts fuzz_tests
python scripts/check_types.py
```

`check_types.py` runs strict mypy on the whole package, then checks that a small correct program passes and an incorrect one fails.

| More checks | Extra | Command |
| --- | --- | --- |
| Official OpenAI and Anthropic SDKs as clients ([details](conformance.md)) | `sdk-test` | `python scripts/check_sdk.py` |
| Generated streams (Hypothesis) | `fuzz-test` | `python scripts/check_fuzz.py` |
| Branch coverage of all three projects | `coverage-test` | `python scripts/check_coverage.py --codex-source ../free-codex-cli --claude-source ../free-claude-cli` |
| Modules the launchers share are identical | – | `python scripts/check_launcher_sync.py --codex-source ../free-codex-cli --claude-source ../free-claude-cli --copilot-source ../free-copilot-cli --antigravity-source ../free-antigravity-cli` |

## With the real CLIs

These start the installed Codex or Claude Code against a scripted local provider, with temporary settings and read-only tools:

```console
python scripts/smoke_clients.py --client codex --upstream chat --tool-loop
python scripts/smoke_clients.py --client claude --upstream responses --tool-loop
python scripts/smoke_tool_search.py --upstream chat --adapter-source ../free-codex-cli
```

Add `--adapter-source PATH` to go through a launcher's source, or `--installed-adapter` for the installed one. The [list of scripts](https://github.com/HaianCao/Protoverta/blob/main/scripts/README.md) has more, for example for resuming, subagents and parallel sessions.

On Windows a CLI can exit while programs it started still hold its output open. The scripts report that separately from a CLI that hangs, and end only the processes they started.

## Setup pages

```console
python scripts/browser_setup_smoke.py --source ../free-codex-cli --package codexapter --screenshots EMPTY_DIRECTORY
```

Needs the `browser-test` extra and Playwright's Chromium. It drives a launcher's setup page on desktop and phone sizes in both themes, with made-up provider data. `--launch-fixture` also covers the hand-over from the page to the CLI.

## Load and installation

```console
python scripts/soak_local.py --sustained --seconds 1800 --requests 5000 --concurrency 2 --interval 1 --measure-resources --report NEW_FILE.json
python scripts/smoke_windows_install.py --wheel PATH_TO_CORE_WHEEL
```

The first (extra `soak-test`) runs two gateways under load, including cancelled requests and broken streams. It fails if memory, threads, handles or connections grow beyond its limits. Without `--sustained` it may stop early, once it has sent all requests. The second installs, updates and removes a launcher in temporary folders.

## Real providers

Scripts named `probe_*` call a real provider. They need `--allow-live` and the name of an environment variable with a key, and may cost money. Use only made-up prompts.

This runs Claude Code against a Chat Completions model, including a tool call:

```bash
python scripts/probe_clients.py --allow-live --tool-loop --source-reasoning auto \
  --client claude --upstream chat --model MODEL_ID --key-env KEY_VARIABLE \
  --base-url https://provider.example/v1 --adapter-source ../free-claude-cli
```

For Codex, use `--client codex --adapter-source ../free-codex-cli`.
