# Provider check records

Dated results of real runs, kept for maintainers. For how to use a provider, see
[Providers](../compatibility/providers.md).

Evidence date: **2026-11-06**. Clients: Claude Code **2.1.318** (ClaudApter) and
Codex CLI **0.167.0** (CodexApter), Protoverta built from source. "Tool loop"
means a real model call, a real client tool execution and a second model call
that must use the tool result. Provider behaviour changes without notice;
re-check with the live probes below before relying on a row.

Each provider section has
the same headings: endpoints, tested models, recommended settings, limits.

## Summary matrix

| Provider | Model | Upstream protocol | Claude Code (ClaudApter) | Codex (CodexApter) |
| --- | --- | --- | --- | --- |
| OpenRouter | `stealth/crouton-alpha` | Chat | Tool loop passed | Tool loop passed |
| OpenRouter | `nvidia/nemotron-3-ultra-550b-a55b:free` | Responses / Messages | Tool loop passed (Responses) | Tool loop passed (Messages) |
| NVIDIA NIM | `z-ai/glm-5.3-flash` | Chat | Tool loop passed | Gateway tool loop passed |
| NVIDIA NIM | `deepseek-ai/deepseek-v4.1-flash` | Chat | Tool loop passed | Works with effort `low`/`high`; `medium` rejected by provider |
| NVIDIA NIM | `minimaxai/minimax-m3.1-flash` | Chat | Gateway tool loop passed | Tool loop passed |
| TokenHarbor | `deepseek-v4.1-flash:free` | Chat, Responses, Messages | Tool loop passed on all three | Tool loop passed on all three |
| AgentRouter | `gpt-5.6-sol` | Responses (direct only) | Not usable through the gateway | Direct mode: tool loop passes (2026-11-07) |
| AgentRouter | `gpt-6.3-astra` | Responses (direct only) | Not usable | Direct mode: 11-turn conversation passed (2026-12-25) |
| NVIDIA NIM | `nvidia/nemotron-3.5-super-vl-120b-a12b` | Chat | 10 of 11 turns; one wrong answer by the model (2026-12-25) | 11-turn conversation passed (2026-12-25) |
| NVIDIA NIM | `nvidia/nemotron-3.5-lightning-30b-a3b`, `qwen/qwen4-35b-a3b`, `poolside/laguna-xs-2.1`, `thinkingmachines/inkling-2-small` | Chat | Tool loop passed (2026-12-25) | Tool loop passed (2026-12-25) |
| Kilo Gateway | `nvidia/nemotron-3.5-super-vl:free` | Chat, Responses, Messages | Tool loop passed on all three (2026-12-25) | Tool loop passed on all three (2026-12-25) |
| ChatflowsAI, OmniAI | none yet | Responses only | Provider had no capacity (2026-12-25) | Provider had no capacity (2026-12-25) |
| OpenMinds | none yet | Not known | Service paused (2026-12-25) | Service paused (2026-12-25) |

"Gateway tool loop passed" rows were verified with a scripted client of the
same wire shape (two-turn tool loop through the real provider), not the CLI.

All translated rows use the launchers' automatic reasoning policy (see
[reasoning](../compatibility/reasoning.md)): the model keeps its default reasoning and reasoning
output the client cannot represent is omitted, never fabricated.

## Behaviour that applies to every provider

- **Reasoning is usually on and often cannot be turned off.** A "reasoning off"
  request is not portable: some models reject it (HTTP 400), others ignore it.
  The automatic policy therefore does not send one. Choose an explicit
  `disabled` reasoning policy only for a model known to honour it.
- **Hidden reasoning still costs tokens.** Omitted reasoning is billed by the
  provider and counted in output usage, but is not shown in Claude Code.
- **Context window and output size are not discovered.** Claude Code and Codex
  assume their own sizes for unknown model IDs. Set the provider's model limits
  in the setup page (ClaudApter: context window and max output; CodexApter:
  context window; Messages providers in CodexApter also have an output limit,
  default 16384).
- **Errors from the provider are passed through.** If the provider reports an
  error inside an HTTP 200 stream, the client receives the provider's message
  with its 4xx status (non-retryable) instead of a generic stream error.
- **Strict stream contract.** Non-standard Chat streams are rejected; see
  [errors](../compatibility/errors.md).
- **Claude Code auto mode works behind the gateway (2.1.319, live).** The
  2.1.319 changelog says auto mode asks or denies calls its server-side review
  cannot check behind gateways. A live check on 2026-11-07 (OpenRouter,
  `nvidia/nemotron-3-ultra-550b-a55b:free`) found otherwise: a `Bash` file
  write ran in auto mode both directly and through the gateway's Messages→Chat
  route with ClaudApter's settings, and was refused in the default mode. How
  Claude Code reviewed the call is not visible; recheck after CLI updates.

## OpenRouter

- **Endpoints:** `https://openrouter.ai/api/v1` with `/chat/completions`,
  `/responses` and `/messages`. Bearer authentication.
- **Tested models:** `stealth/crouton-alpha` (Chat), `nvidia/nemotron-3-ultra-550b-a55b:free`
  (Chat, Responses, Messages).
- **Recommended:** ClaudApter → protocol `messages` (native) or `responses`/`chat`
  in gateway mode with automatic reasoning. CodexApter → `responses` (native) or
  `chat`/`messages` in gateway mode with automatic reasoning.
- **Limits:**
  - `stealth/crouton-alpha` has **mandatory reasoning**: `reasoning_effort: none`
    and `reasoning: {enabled: false}` both return HTTP 400 "Reasoning is
    mandatory for this endpoint and cannot be disabled". Do not select the
    `disabled` or `openrouter_disabled` policy for it.
  - Chat streams carry reasoning as `reasoning` plus structured
    `reasoning_details`; the details may contain provider-specific or encrypted
    data and are always omitted on translated routes. Unsigned `reasoning` text
    is kept for Codex as Responses `reasoning_text`.
  - OpenRouter repeats the finished choice in a usage postlude; this is
    accepted. See also [OpenRouter conformance](../compatibility/openrouter.md).
  - Free (`:free`) models are rate limited by OpenRouter; expect HTTP 429 with
    `Retry-After` under load.

## Z.AI (api.z.ai)

- **Endpoints:** Messages at `https://api.z.ai/api/anthropic`, Chat Completions at
  `https://api.z.ai/api/paas/v4`. There is no Responses endpoint.
- **Free models:** `glm-4.5-flash` and `glm-4.7-flash`. The model list omits both,
  so type the ID. `glm-5.3-flash` is paid.
- **Recommended:** ClaudApter with `messages`, CodexApter with `chat` in gateway mode.
- **Limits:**
  - On 2026-12-25 `glm-4.7-flash` refused 18 of 24 small requests as overloaded
    (code 1305); `glm-4.5-flash` accepted all 12.
  - The Messages endpoint refuses `tool_reference` blocks with "Invalid API
    parameter" (code 1210), so keep Claude Code's tool search off. ClaudApter
    does this by default after 0.3.1.

## Kilo Gateway (ai-gateway.kilo.ai)

- **Endpoints:** `https://ai-gateway.kilo.ai/api/v1` serves Chat Completions,
  Responses and Messages. Models ending in `:free` work without an account; as
  the launchers need a key, enter any word, such as `anonymous`.
- **Limits:** free models share an allowance per IP address, whose size Kilo does
  not publish. Some free models log prompts; do not send private code.

## NVIDIA NIM (integrate.api.nvidia.com)

- **Endpoints:** `https://integrate.api.nvidia.com/v1` serves Chat Completions
  for every chat model. Some models also answer Responses, and none that were
  tried answer Messages (2026-12-25). Bearer authentication.
- **Tested models:** `minimaxai/minimax-m3.1-flash`,
  `deepseek-ai/deepseek-v4.1-flash`, `z-ai/glm-5.3-flash`.
- **Recommended:** gateway mode, protocol `chat`, automatic reasoning.
- **Limits:**
  - About 40 requests per minute per account (user-reported), so run few
    sessions at once.
  - `minimaxai/minimax-m3.1-flash`, `moonshotai/kimi-k3.1-pro` and
    `stepfun-ai/step-5-preview` did not answer within 45 seconds on 2026-12-25.
  - Codex in Direct mode with protocol `responses` fails with "Unsupported
    Responses tools type 'web_search'": NVIDIA accepts function tools only.
    Use the recommended settings instead.
  - `minimax-m3.1-flash` and `glm-5.3-flash` **ignore** `reasoning_effort: none`
    and still stream `reasoning_content`.
  - `deepseek-v4.1-flash` honours `none`, `low` and `high` but answers
    `reasoning_effort: medium` with HTTP 200 followed by an error event
    ("Invalid request"). In Codex choose `low` or `high` effort for this model;
    with `medium` the request fails with that message (HTTP 400). A capability
    registry record can declare the allowed efforts to reject `medium` before
    any provider call.
  - NVIDIA screens content. A conversation it refuses fails with HTTP 422
    "input rejected by content safety screening"; rephrase, or use another
    model (seen once with `nemotron-3.5-super-vl-120b-a12b`, 2026-12-25).
  - Free endpoints are rate limited per model; HTTP 429 ("Too Many Requests")
    was observed after a few quick requests to `minimax-m3.1-flash`.
  - Image inputs follow each model's own support; only text and tools were
    tested here.

## TokenHarbor

- **Endpoints:** `https://tokenharbor.ai/v1` serves Chat Completions,
  Responses and Messages (all three checked on 2026-11-07). Bearer
  authentication.
- **Tested model:** `deepseek-v4.1-flash:free`. On 2026-12-25 every client API
  was converted to every provider API with it, `mimo-v2.5:free` and
  `mimo-v2.6-flash:free` (nine pairs, streamed and whole, with a tool call and its
  result).
- **Not recommended:** `mimo-v2.6-flash:free` for long sessions. It sometimes
  ends a turn after thinking only, or prints fragments such as `<think>` or
  `</parameter>`, also in Direct mode where nothing is converted.
- **Recommended:** gateway mode with any of the three protocols, automatic
  reasoning. Live two-tool loops pass for Claude Code on Chat, Responses and
  Messages, and for Codex on Chat, Responses and Messages.
- **Limits:**
  - Chat streams `reasoning_content`; honours `reasoning_effort: none`. Standard
    OpenAI stream shape with final usage and `[DONE]`.
  - Responses streams omit the `logprobs` field on text parts and on the final
    text events. When logprobs were not requested, the absent field
    is read as empty, so no data is lost.
    Requesting logprobs from the Responses endpoint still fails, because none
    are returned there.
  - Free models answer HTTP 403 "Please confirm free-model data sharing in your
    dashboard" until the account owner agrees to that on the TokenHarbor
    website. The key itself is fine.
  - The reported model name drops the `:free` suffix (`deepseek-v4.1-flash`);
    this is accepted.

## AgentRouter

- **Endpoint:** `https://agentrouter.org/v1` (Responses and Chat).
- **Tested model:** `gpt-5.6-sol`.
- **Limits:**
  - AgentRouter accepts only its supported official clients. Any other client
    (including the Protoverta gateway) receives HTTP 401 "unauthorized client
    detected". The gateway does not imitate another client, so **gateway mode,
    Chat Completions and ClaudApter cannot be used with AgentRouter**.
  - **Supported setup:** CodexApter, protocol `responses`, execution mode
    `direct` (Codex talks to AgentRouter itself). On 2026-11-07, `codex-ca exec`
    with Codex 0.167.0 completed a tool round trip twice (9 s each; the
    session rollout records the tool call and its output before the answer).
  - **Models depend on the key's group.** HTTP 503 "当前分组 X 下对于模型 Y
    无可用渠道" means that group X cannot use model Y on this endpoint. On
    2026-12-25 a `core1` key could use only `gpt-6.3-astra` with Codex: the
    Gemini models listed for `core1` have no Responses channel, and no `core1`
    model speaks Messages, so Claude Code cannot use such a key.
  - **Retries can land on another backend.** In one longer run, after Codex's
    stream reconnect ("Reconnecting... 1/5") AgentRouter answered "The
    requested item was created under a different Azure OpenAI resource" and the
    turn failed. Requests that refer to earlier response items only work on
    the backend that created them, and AgentRouter does not keep a session on
    one backend. Re-run the prompt; this cannot be fixed on the client side.

## ChatflowsAI and OmniAI

- **Endpoints:** `https://ai.chatflowsai.com/v1` and `https://sub.omniai.cc/v1`,
  **Responses only**. Chat Completions is switched off, and Messages is refused
  for the tested keys. Bearer authentication; the model list works.
- **Recommended:** CodexApter with protocol `responses`, or ClaudApter with
  protocol `responses` through the gateway.
- **Limits (2026-12-25):**
  - Every generation answered HTTP 503 "Service temporarily unavailable", also
    for Codex itself in Direct mode, so no tool loop could be checked.
  - The limit on requests per minute is very low: the second or third request
    already got HTTP 429. Codex then shows only the 429 and hides the 503.

## OpenMinds

- **Endpoint:** `https://openminds.one/v1`.
- On 2026-12-25 every request answered HTTP 503 `service_paused`: the operator
  announced a return at the start of the next month and said balances are kept.
  Check again then.

## Live re-check (2026-11-07)

Claude Code **2.1.319**
(ClaudApter) and Codex CLI **0.167.0** (CodexApter). Two-tool loops, automatic
reasoning policy.

| Client | Route | Provider | Model | Result |
|---|---|---|---|---|
| Claude Code | Messages→Chat | OpenRouter | `stealth/crouton-alpha` | pass (37 s) |
| Claude Code | Messages→Chat | OpenRouter | `nvidia/nemotron-3-ultra-550b-a55b:free` | pass (8 s) |
| Claude Code | Messages→Responses | OpenRouter | `nvidia/nemotron-3-ultra-550b-a55b:free` | pass (6 s) |
| Claude Code | Messages→Chat | NVIDIA NIM | `minimaxai/minimax-m3.1-flash` | pass on retry (122 s); first run hit the 240 s client limit |
| Claude Code | Messages→Chat | NVIDIA NIM | `deepseek-ai/deepseek-v4.1-flash` | pass (188 s) |
| Claude Code | Messages→Chat | NVIDIA NIM | `z-ai/glm-5.3-flash` | pass (24 s) |
| Codex | Responses→Chat | OpenRouter | `stealth/crouton-alpha` | pass (18 s) |
| Codex | Responses→Messages | OpenRouter | `nvidia/nemotron-3-ultra-550b-a55b:free` | pass (18 s) |
| Codex | Responses→Chat | NVIDIA NIM | `minimaxai/minimax-m3.1-flash` | pass (161 s) |
| Codex | Responses→Chat | NVIDIA NIM | `deepseek-ai/deepseek-v4.1-flash` | pass (150 s) |
| Codex | Responses→Chat | NVIDIA NIM | `z-ai/glm-5.3-flash` | pass (7 s) |
| Codex | Responses, direct | AgentRouter | `gpt-5.6-sol` | pass, 2 of 2 (9 s each) |
| Claude Code | Messages→Chat | TokenHarbor | `deepseek-v4.1-flash:free` | pass (22 s) |
| Claude Code | Messages (native) | TokenHarbor | `deepseek-v4.1-flash:free` | pass (19 s) |
| Claude Code | Messages→Responses | TokenHarbor | `deepseek-v4.1-flash:free` | pass, 2 of 2 |
| Codex | Responses→Chat | TokenHarbor | `deepseek-v4.1-flash:free` | pass (20 s) |
| Codex | Responses (native) | TokenHarbor | `deepseek-v4.1-flash:free` | pass (19 s) |
| Codex | Responses→Messages | TokenHarbor | `deepseek-v4.1-flash:free` | pass (20 s) |

NIM's free tier was much slower than the day before (minimax and deepseek took
two to three minutes per loop). Give long-running clients a generous timeout;
the gateway's own defaults (300 s idle, 3600 s total) already allow this.

## Token logprobs (live, 2026-11-06)

Requested text logprobs (`include: ["message.output_text.logprobs"]`, two
alternatives) through a Chat upstream are **not certified for any tested
provider**; the gateway rejects data it cannot verify rather than repairing it.

| Provider / model | Observation | Result |
| --- | --- | --- |
| TokenHarbor `deepseek-v4.1-flash:free` | Returns logprobs, but alternative-token `bytes` are Unicode code points (`[22909, 30340]` for 好的), not UTF-8 bytes | Rejected: invalid byte arrays |
| NVIDIA NIM `deepseek-ai/deepseek-v4.1-flash` | No progress for 90 s when logprobs are requested (JSON and SSE) | `progress_timeout` |
| NVIDIA NIM `minimaxai/minimax-m3.1-flash` | No first byte within the probe's 15 s I/O timeout | Not established |
| OpenRouter `stealth/crouton-alpha` | HTTP 400 for the logprob request | Unsupported |
| OpenRouter `nemotron`, NIM `glm` (2026-11-04) | No records / reasoning-only records | Not certified |

Use `scripts/probe_logprobs.py --allow-live --timeout 90 --upstream-reasoning disabled`
to re-check a provider.

## Images in tool results

One live SSE sample passed Responses → Chat through NVIDIA NIM
`minimaxai/minimax-m3.1-flash`, with public reasoning enabled. The probe generated
a 32×32 red-left/blue-right PNG and required both colors in the correct order in
the answer. It did not send a user image. This verifies that sample/route, not
all image formats/models or all six live routes. Reproduce with
`scripts/probe_images.py --allow-live` and explicit source/upstream/model/key
environment options.

## Re-checking a provider

```powershell
# Real CLI tool loop through the source launcher (may incur API charges)
python scripts/probe_clients.py --allow-live --tool-loop --source-reasoning auto `
  --client claude --upstream chat --model MODEL_ID `
  --key-env KEY_VARIABLE --base-url https://provider.example/v1 `
  --adapter-source ../free-claude-cli
```

Use `--client codex --adapter-source ../free-codex-cli` for Codex. Results are
evidence for that provider, model, protocol, client version and date only.
