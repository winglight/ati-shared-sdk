# Qwen provider adapter (2026-10-10)

## Root cause and observed settings

The admin Test connection endpoint calls the shared `LlmService.test_prompt`.
Every OpenAI-compatible provider except GLM previously entered the Responses
adapter, which rejected any explicit thinking setting, including `disabled`,
before making an HTTP request. The error therefore said nothing about provider
balance or the model's actual thinking capability.

Read-only admin inspection found `qwen3.7-flash` and `qwen3.8-flash`, using an
Alibaba workspace `/compatible-mode/v1` base URL, nonstreaming, explicit thinking
`disabled`, JSON object output and 4096 output tokens. No credentials or provider
settings were changed. No paid request, credit purchase or live connectivity
verification was performed for this change.

## Protocol contract

- Recognize Alibaba's documented regional/workspace hosts and a Qwen model;
  a Qwen label on an arbitrary proxy does not establish its request dialect.
- For the base URL with JSON output, select Chat Completions and preserve
  `response_format: {type: json_object}`, `enable_thinking: false/true`, model,
  stream and configured token settings. `default` omits the thinking parameter.
- Explicit `/chat/completions` stays Chat. Explicit `/responses` with JSON output
  fails before dispatch rather than silently dropping the structured-output
  requirement. The Responses documentation does not list `text.format` and says
  unlisted parameters are ignored.
- Text mode can use Responses, with the documented top-level `enable_thinking`
  boolean. This setting is still documented, although Alibaba recommends
  `reasoning.effort`; the current ATI configuration exposes an on/off/default
  switch, not effort levels.
- The connection-test prompt contains the required JSON keyword when JSON object
  mode is configured. This does not change the persisted prompt or settings.
- Qwen HTTP errors, including 400/404, do not trigger protocol fallback or a second
  generation. A model/region/balance error is not endpoint-discovery evidence.
- Partial and nonstreaming read failures have an unknown generation outcome and
  are not replayed for Qwen. Complete stream termination is still required.

Model availability, region, permission, balance and support for an individual
parameter remain subject to the provider response. This adapter does not claim
that every model with a Qwen prefix supports every mode. A successful text/JSON
probe is not proof that the provider performed reasoning.

## Diagnostics and deployment boundary

Connection and capability tests retain `ok: false` and HTTP status for rejected
requests, including insufficient balance. Safe diagnostics preserve a bounded
provider error code such as `Arrearage`, distinguish balance/quota exhaustion,
and avoid echoing arbitrary upstream bodies, URLs or credentials. Typed Chat
429/503 errors and incomplete output receive safe fixed messages.

Cloud's existing provider-request schema and mapping already preserve the
settings and stored key. No Cloud or trading application source change is needed.
The shared SDK version must be updated for every running direct consumer using
this adapter; local tests do not update production containers.

## Verification

- Main SDK baseline `5aac37a7865a63fb394b34a02aa607a65ceb44d5`: all source blobs
  verified before editing. Full baseline: 1083 passed, 36 failed.
- Changed SDK: 1124 passed, the same 36 existing failures; no new failure nodes.
- 41 new credential-free MockTransport cases cover both observed model IDs,
  all thinking switch values, JSON/Responses request bodies, streams, explicit
  endpoints, provider errors, secret redaction and interrupted-request replay.
- Independent review: all LLM tests passed (193); independent error-body and
  interrupted-nonstream counterexamples verified the fixes.
- Latest Cloud/trading direct SDK consumer checks: 15 passed. An isolated
  current-main Cloud request-schema/handler-to-SDK test also passed, retaining
  the saved fixture key privately and returning `Arrearage` as failure. This
  isolated boundary check is not a full Cloud service-import/integration test.
- No live Qwen success or production deployment is claimed. Without usable quota,
  correct request dispatch and a genuine provider rejection are the acceptance
  boundary; successful text/reasoning output still needs a funded authorized run.

## Official sources

- [Responses API](https://help.aliyun.com/en/model-studio/qwen-api-via-openai-responses)
- [Deep thinking / Chat Completions](https://help.aliyun.com/en/model-studio/deep-thinking)
- [Structured output](https://help.aliyun.com/en/model-studio/qwen-structured-output)
- [Chat API parameters](https://help.aliyun.com/en/model-studio/qwen-api-via-openai-chat-completions)
