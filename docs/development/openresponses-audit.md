# Official OpenResponses schema audit

Protoverta does **not** currently claim full OpenResponses schema compliance.
Protocol-subset interoperability through the official SDK parsers is separate.

The official runner and its Zod validators were pinned to
`openresponses/openresponses@8907bc3b7c4300ff5c21fd647cfde9929243afa1`.
`check_openresponses.py` checks the checkout revision and tracked cleanliness,
records the bundled runner hash, and runs six unmodified official test cases
through the local gateway for Chat and Messages upstreams. Upstream transport is
a synthetic fixture; no provider, image URL, tool or coding CLI is contacted.
The Messages target needs an explicit output cap, so these routes use the Codex
client profile with an explicit 128-token default. No other protocol semantics
are relaxed. The runner receives a synthetic local key only.

## Reproduce outside the repository

1. Clone the official repository into a disposable directory and check out the
   exact revision above. Review the suite before running it.
2. In a separate disposable tools directory install **only**
   `esbuild@0.25.12 zod@3.25.76` using npm `--ignore-scripts --no-audit --no-fund`.
   The tested Node runtime was 24.13.1. No Astro install/build is required.
3. Bundle without patching official source:

   ```text
   node scripts/build_openresponses_runner.cjs SUITE TOOLS_DIRECTORY OUTPUT.mjs
   python scripts/check_openresponses.py --suite SUITE --runner OUTPUT.mjs --report REPORT.json
   ```

The report includes the exact selected IDs: basic-response, streaming-response,
system-prompt, tool-calling, image-input and multi-turn. Skipped/missing selected
cases fail. The runner is trusted test tooling: a source revision check does not
prove that an arbitrary operator-supplied bundle was built from that source.
Keep its hash with the test record. No foreign source/validator is vendored.

## Result (2026-11-04)

**0 passed, 12 failed**: six cases on each of two scripted upstreams. The remaining 78 findings are fields the schema requires but neither the client nor the provider supplied:

| Field | Cases with a finding |
|---|---:|
| `temperature`, `top_p` | 12 each |
| `frequency_penalty`, `presence_penalty`, `top_logprobs` | 12 each |
| `service_tier` | 12 |
| `usage` (Messages reports no reasoning-token subtotal) | 6 |

Protoverta reports these values when the request sets them or the provider states them, and otherwise leaves them out. Filling in defaults would pass the audit by inventing facts, so it is not done. A client that needs the full schema should use a provider with a native Responses API.

WebSocket state/reconnect, hosted operations, phase semantics and opaque compaction
are not certified by this selected suite. Exclusion is not a pass and does not
remove the existing explicit unsupported behavior. This audit reports schema
findings before some downstream semantic validators can run; separate semantic
and SDK gates remain necessary.

Sources: [official runner and schema](https://github.com/openresponses/openresponses/tree/8907bc3b7c4300ff5c21fd647cfde9929243afa1),
[specification](https://www.openresponses.org/specification).
