# OpenResponses audit

[OpenResponses](https://www.openresponses.org/specification) is an open specification of the Responses API with an official test suite. Protoverta does **not** meet its full schema: some fields it requires are known to neither the client nor the provider.

`scripts/check_openresponses.py` runs six official test cases, unchanged, through a local gateway in front of a scripted Chat and a scripted Messages provider. The suite is fixed to `openresponses/openresponses@8907bc3b7c4300ff5c21fd647cfde9929243afa1`.

## Running it

1. Clone the official repository into a disposable directory and check out the
   exact revision above. Review the suite before running it.
2. In a separate disposable tools directory install **only**
   `esbuild@0.25.12 zod@3.25.76` using npm `--ignore-scripts --no-audit --no-fund`.
   Node 24 works.
3. Bundle without patching official source:

   ```text
   node scripts/build_openresponses_runner.cjs SUITE TOOLS_DIRECTORY OUTPUT.mjs
   python scripts/check_openresponses.py --suite SUITE --runner OUTPUT.mjs --report REPORT.json
   ```

The six cases are basic-response, streaming-response, system-prompt, tool-calling, image-input and multi-turn. A missing or skipped case counts as failed.

## Result

**0 passed, 12 failed**: six cases on each of two scripted upstreams. The remaining 78 findings are fields the schema requires but neither the client nor the provider supplied:

| Field | Cases with a finding |
|---|---:|
| `temperature`, `top_p` | 12 each |
| `frequency_penalty`, `presence_penalty`, `top_logprobs` | 12 each |
| `service_tier` | 12 |
| `usage` (Messages reports no reasoning-token subtotal) | 6 |

Protoverta reports these values when the request sets them or the provider states them, and otherwise leaves them out. Filling in defaults would pass the audit by inventing facts, so it is not done. A client that needs the full schema should use a provider with a native Responses API.

Sources: [official runner and schema](https://github.com/openresponses/openresponses/tree/8907bc3b7c4300ff5c21fd647cfde9929243afa1),
[specification](https://www.openresponses.org/specification).
