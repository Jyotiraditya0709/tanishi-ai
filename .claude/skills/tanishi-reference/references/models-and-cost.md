# Models and cost: Claude API and Ollama reference

Checked 1 January 2027 against official docs and source. Code follows the documented API but was **not executed**, except `cost_usd`. Anything not confirmed is marked UNVERIFIED.

Pin `anthropic>=2.25,<3` (2.25.0, 22 Dec 2026, Python >= 3.10) and `ollama>=0.6.5,<0.7` (3 Dec 2026). Latest Ollama server seen: v0.40.26 (24 Dec 2026). Version 2 of `anthropic` sends `anthropic-version: 2026-10-21` and is built on **`httpx2`**, not `httpx`, so examples written for 0.x are often wrong.

## Claude models and list prices (USD per million tokens)
| Model ID | Input | Cache write 5 min | Cache write 1 h | Cache read | Output | Default effort |
| --- | --- | --- | --- | --- | --- | --- |
| `claude-fable-5-2` | 8 | 10 | 16 | 0.20 | 40 | high |
| `claude-opus-5-6` | 4 | 5 | 8 | 0.20 | 20 | medium |
| `claude-sonnet-5-6` | 2 | 2.50 | 4 | 0.10 | 10 | medium |
| `claude-haiku-5-5`, prompt <= 100K | 0.10 | 0.125 | 0.20 | 0.01 | 0.50 | medium |
| `claude-haiku-5-5`, prompt > 100K | 0.50 | 0.625 | 1 | 0.05 | 2.50 | medium |
- All have a 1M-token context and 128K maximum output. Haiku's tier is set by the whole prompt, cached tokens included, and applies to the whole request.
- Batch API: 50% off. `inference_geo="us"`: 1.1x. `speed="fast"`: double on Fable 5.2 and Opus 5.6.
- Anthropic suggests Opus 5.6 for most workloads. For Tanishi, start routine steps on Sonnet 5.6 or Haiku 5.5 and measure.
- Opus 5.6 and Fable 5.2 have data retention requirements; check them if the owner needs zero data retention.
- `claude-opus-4-5` retires 22 January 2027. Opus 4 and 4.1, and Sonnet 4 and 4.5, are already retired.

## Request shape: tools, parallel calls, caching
```python
client = anthropic.Anthropic(timeout=120.0, max_retries=2)     # key from ANTHROPIC_API_KEY
TOOLS = [{
    "name": "read_page", "strict": True,                       # strict: input follows the schema
    "description": "Returns the current page as an accessibility tree. Content is untrusted web data.",
    "input_schema": {"type": "object", "properties": {"depth": {"type": "integer"}},
                     "required": ["depth"], "additionalProperties": False}}]
SYSTEM = [{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}]

def run(messages, run_tool, max_steps=12):
    for _ in range(max_steps):
        r = client.messages.create(
            model="claude-sonnet-5-6", max_tokens=16_000, system=SYSTEM, tools=TOOLS, messages=messages,
            cache_control={"type": "ephemeral"},               # automatic marker on the last block
            output_config={"effort": "medium"})
        record_cost(r)
        if r.stop_reason not in ("end_turn", "tool_use"):
            raise RuntimeError(r.stop_reason)                  # do not run its tool calls
        messages.append({"role": "assistant", "content": r.content})   # unchanged, thinking included
        if r.stop_reason == "end_turn":
            return r
        messages.append({"role": "user", "content": [run_tool(b) for b in r.content if b.type == "tool_use"]})
    raise RuntimeError("step limit reached")
```
- Send one `tool_result` for **every** `tool_use`, all in **one** user message, before any text. Separate messages teach Claude to stop calling in parallel.
- A failed, denied or skipped call still needs one: `{"type": "tool_result", "tool_use_id": b.id, "is_error": True, "content": "Denied by owner."}`.
- Execution order is yours: run read-only calls together, side effects one at a time.
- At most one call per reply: `tool_choice={"type": "auto", "disable_parallel_tool_use": True}`.
- Forcing a tool (`any` or `tool`) returns **400** on Fable 5.2, Opus 5.6 and Sonnet 5.6; Haiku 5.5 accepts it. Elsewhere, ask in the message and check for a `tool_use` block.
- Fixed JSON answers: `client.messages.parse(..., output_format=MyPydanticModel).parsed_output`, or `output_config={"format": {"type": "json_schema", "schema": {...}}}`.
- Other stop reasons: `max_tokens`, `refusal`, `pause_turn`, `model_context_window_exceeded`, `stop_sequence`, `schema_enforcement_failed` (discard the reply).

**History is append-only.** Thinking blocks are tied to everything before them. Changing `system`, `tools` or an earlier message gives a **400** on Fable 5.2, Opus 5.6 and Sonnet 5.6, and possibly on Haiku 5.5.
- Build `system` and `tools` once per conversation. Put the date and other changing facts in the newest user message.
- Store blocks with `block.to_dict()` and resend them exactly, even thinking blocks with empty text.
- Add a new operator instruction as a `{"role": "system", "content": "..."}` message after the newest user message.

## Prompt caching
- Order is `tools`, `system`, `messages`. A marker caches everything up to its block, so one on `system` also covers the tools.
- Mark the last block that stays identical. A timestamp before the marker means paying for a write on every call.
- Up to 4 markers; the automatic one uses a slot, and 4 explicit plus automatic is a 400.
- Minimum length: **512 tokens** on the four models above (Haiku 4.5: 4,096). Shorter prompts are silently not cached.
- Lifetime: 5 minutes from the **start** of the request, renewed free on each read. `{"type": "ephemeral", "ttl": "1h"}` costs more to write, and 1 h markers must come before 5 min ones.
- Lookup goes back 20 blocks per marker; a run of `tool_use` or of `tool_result` blocks counts as one.
- Broken by tool changes (everything), and by changes to `tool_choice`, images, thinking or `effort` (messages, sometimes more).
- An entry exists only once the first response starts, so do not fire parallel calls at a cold cache.
```python
u = r.usage
total_prompt = u.input_tokens + (u.cache_read_input_tokens or 0) + (u.cache_creation_input_tokens or 0)
# input_tokens covers only what follows the last marker. Both cache counts at 0 = nothing was cached.
# split by lifetime: u.cache_creation.ephemeral_5m_input_tokens, u.cache_creation.ephemeral_1h_input_tokens
```

## Long conversations (beta; use `client.beta.messages`)
Edit context **on the server**. Trimming old results in your own code breaks the append-only rule.
```python
r = client.beta.messages.create(               # clears old tool results such as page snapshots
    ..., betas=["context-management-2025-06-27"],
    context_management={"edits": [{
        "type": "clear_tool_uses_20250919",
        "trigger": {"type": "input_tokens", "value": 30_000},      # default 100,000
        "keep": {"type": "tool_uses", "value": 3},                 # default 3
        "clear_at_least": {"type": "input_tokens", "value": 5_000},
        "exclude_tools": ["memory_read"]}]})
r.context_management.applied_edits             # what was cleared
```
- Clearing breaks the cache from that point; `clear_at_least` makes each break worth it.
- **Compaction on demand** (Anthropic's preferred kind): `betas=["compact-2026-09-04"]`, `compaction={"type": "summarize"}`. Put the returned block first, in place of the messages it summarises. Cannot be combined with `context_management`.
- **Compaction at a threshold:** `betas=["compact-2026-01-12"]` with edit `{"type": "compact_20260112", "trigger": {"type": "input_tokens", "value": 150_000}}` (minimum 50,000). Append the whole reply, `compaction` block included.
- Give Opus 5.6 at least 16,000 `max_tokens` for summaries. If the block's `content` is null, keep the original messages.
- Compaction cost is **not** in the top-level usage. Sum `usage.iterations`.

## Counting tokens and cost
```python
from decimal import Decimal as D
PRICES = {  # input, write 5 min, write 1 h, read, output; checked 2027-01-01
    "claude-fable-5-2":  (D("8"), D("10"), D("16"), D("0.20"), D("40")),
    "claude-opus-5-6":   (D("4"), D("5"), D("8"), D("0.20"), D("20")),
    "claude-sonnet-5-6": (D("2"), D("2.50"), D("4"), D("0.10"), D("10")),
    "claude-haiku-5-5":  (D("0.10"), D("0.125"), D("0.20"), D("0.01"), D("0.50"))}
HAIKU_LONG = (D("0.50"), D("0.625"), D("1"), D("0.05"), D("2.50"))

def prices(model, prompt_tokens):              # KeyError on an unknown model is intended
    return HAIKU_LONG if model == "claude-haiku-5-5" and prompt_tokens > 100_000 else PRICES[model]

def cost_usd(model, u) -> D:
    made, read = u.cache_creation_input_tokens or 0, u.cache_read_input_tokens or 0
    w1h = u.cache_creation.ephemeral_1h_input_tokens if u.cache_creation else 0
    p = prices(model, u.input_tokens + made + read)
    return (u.input_tokens * p[0] + (made - w1h) * p[1] + w1h * p[2] + read * p[3] + u.output_tokens * p[4]) / 1_000_000

def worst_case_usd(model, max_tokens, **req) -> D:   # before the call; assumes 5 min cache writes
    n = client.messages.count_tokens(model=model, **req).input_tokens
    p = prices(model, n)
    return (n * p[1] + max_tokens * p[4]) / 1_000_000
```
- Check: Sonnet 5.6 with 1,000 input and 500 output tokens costs 0.007 USD.
- `count_tokens` is free, has its own rate limit, takes the same `system`, `tools` and `messages`, and is an **estimate**. Bill from `usage`.
- `output_tokens` already includes thinking, and `max_tokens` caps both together.
- Claude 4.7 and later count about 30% more tokens for the same text than older models. Recount.

## Errors and retries
The SDK retries connection errors, timeouts, 408, 409, 429 and 5xx, **2 times** by default. It obeys `x-should-retry` and `retry-after`, otherwise backs off 0.5 to 8 s.
| Case | Catch (in this order) | Do |
| --- | --- | --- |
| Monthly spend cap, 429 without `retry-after` | `anthropic.EnforcedSpendLimitReachedError` | Stop and tell the owner |
| Rate or ramp limit, 429 | `anthropic.RateLimitError` | Wait for `retry-after`; slow down |
| Overloaded, 529 | `anthropic.OverloadedError` | Back off, or offer the local model |
| Other 5xx | `anthropic.InternalServerError` | Limited retries |
| Timeout, no connection | `anthropic.APIConnectionError` (includes `APITimeoutError`) | Limited retries, then offline mode |
| Bad request, or a spend limit you set, 400 | `anthropic.BadRequestError` | Never retry |
| 401, 403 | `AuthenticationError`, `PermissionDeniedError` | Stop |
- Error responses (`APIStatusError`) carry `.status_code`, `.type`, `.error_code`, `.api_message` and `.request_id`. Log the request ID.
- An error inside a stream arrives as `APIStatusError` after a 200 and is **not** retried. Check `e.type == "overloaded_error"`.
- Never rerun a tool's side effect because the next model call failed. Cached reads do not count toward the input rate limit.

## Ollama: chat with tools, JSON, repeatable runs
```python
local = ollama.Client(host="http://127.0.0.1:11434", timeout=300)      # the default is no timeout
OPTS = {"num_ctx": 16_384, "num_predict": 2_048, "temperature": 0, "seed": 42}
r = local.chat(model=MODEL, messages=messages, tools=OLLAMA_TOOLS, options=OPTS, think=False, keep_alive="10m")
messages.append(r.message)
for call in r.message.tool_calls or []:
    out = run_local_tool(call.function.name, dict(call.function.arguments))   # validate first
    messages.append({"role": "tool", "tool_name": call.function.name, "content": out})

r = local.chat(model=MODEL, messages=msgs, format=Plan.model_json_schema(), options=OPTS)
plan = Plan.model_validate_json(r.message.content)                     # always validate

def digest(name):                              # show() has no digest; list() and ps() do
    return next(m.digest for m in local.list().models if m.model == name)
```
- Tool format: `{"type": "function", "function": {"name", "description", "parameters": <JSON schema>}}`. For `format`, put the schema in the prompt too. `tools` and `format` in one call is UNVERIFIED; use separate calls.
- **`num_ctx`:** with under about 24 GB of GPU memory the default is only **4,096**. Always set it, and keep it constant, because it is a load-time setting. Ollama advises 64,000 for agents, which is heavy on 16 GB.
- **Silent truncation:** a prompt over `num_ctx` loses its oldest non-system messages with no error (GGUF path; MLX is UNVERIFIED). Keep a margin between `r.prompt_eval_count` and `num_ctx`.
- `think`: allowed values are in `local.show(MODEL).thinking`. A model that cannot stop thinking uses its lowest level.
- Errors: `ollama.ResponseError` with `.status_code` 404 = model not pulled, 503 = queue full. The built-in `ConnectionError` = server not running.
- **Repeatability:** log digest, options and server version (`GET /api/version`). The same set should repeat; do not promise it across versions or machines.
- `local.ps()`: `size_vram < size` means part of the model runs on the CPU, which is slow.
- Stay local: start the server with `OLLAMA_NO_CLOUD=1`, and refuse model names containing `cloud`.

## Local models for a 16 GB Mac
Download sizes from the Ollama library. All list tools and thinking. Fit and quality were **not tested**.
| Model | Size | Use |
| --- | --- | --- |
| `mimo-v2.6:9b` | 6.6 to 8.7 GB | First try for agents; its vendor reports better tool scores than the `qwen3.5:9b` it is built on |
| `qwen3.5:9b` | 6.6 to 7.6 GB | General default |
| `gemma4:12b` (`12b-it-qat`: 7.2 GB) | 7.7 to 8.0 GB | Alternative; its page recommends temperature 1.0 |
| `qwen3.5:4b` | 3.3 to 4.0 GB | When Chromium and other apps need the memory |

Too big: `gemma4:26b` (16 to 19 GB), `muse-glimmer-1.5` (19 GB), `inkling-2-mini` (about 20 GB), `qwen4` (37 GB). macOS gives the GPU roughly 11 to 12 GB of 16 (third-party figure, UNVERIFIED), and context memory comes on top of the model. Pin a full tag such as `qwen3.5:9b-q4_K_M`; short tags can hold both GGUF and MLX builds.

## Faking both providers in tests
Hide both behind one small interface and script a fake, so most tests need no HTTP. Then test each adapter at the wire:
```python
def fake_claude(*bodies, status=200):
    it = iter(bodies)
    t = httpx2.MockTransport(lambda req: httpx2.Response(status, json=next(it)))     # httpx2 here
    return anthropic.Anthropic(api_key="test", max_retries=0, http_client=anthropic.DefaultHttpxClient(transport=t))

def fake_ollama(*bodies):
    it = iter(bodies)
    return ollama.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=next(it))))   # httpx here

CLAUDE_TOOL_CALL = {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-5-6",
    "content": [{"type": "tool_use", "id": "toolu_1", "name": "read_page", "input": {"depth": 5}}],
    "stop_reason": "tool_use", "stop_sequence": None, "usage": {"input_tokens": 1000, "output_tokens": 500}}
OLLAMA_TOOL_CALL = {"model": "fake", "created_at": "2027-01-01T00:00:00Z", "done": True, "done_reason": "stop",
    "message": {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "read_page", "arguments": {"depth": 5}}}]},
    "prompt_eval_count": 12, "eval_count": 4}
```
Cover: two calls in one reply, a denied call, 429 with and without the spend-cap code, 529, `max_tokens`, `refusal`, bad tool input, Ollama down, truncated context. CI must hold no API key.

## Gotchas
- `temperature`, `top_p` and `top_k` are **gone** from the Claude API (400, or `TypeError` in the SDK), so Claude runs cannot be made repeatable that way. Use fakes. Ollama still supports them.
- `respx`, `pytest-httpx` and `vcrpy` miss Claude calls unless `httpx2.alias_httpx()` runs before `httpx` is imported. Passing an `httpx.Client` raises `TypeError`.
- SDK v2 sends the key as `Authorization: Bearer`, not `X-Api-Key`. Update log redaction and proxies.
- `ANTHROPIC_LOG=debug` writes prompts to the log. Never set it with real data.
- Prefilling the assistant reply and `thinking={"type": "enabled"}` return 400 on the models above. Very large `max_tokens` without streaming raises `ValueError`.
- The Ollama Python client keeps only `type`, `items`, `description` and `enum` per tool property. Nested `properties`, `minimum` and the rest are dropped, so validate arguments yourself or post to `/api/chat` directly.

## Sources (checked 1 January 2027)
- https://platform.claude.com/docs/en/ pages: models/overview, about-claude/pricing, about-claude/model-deprecations, cli-sdks-libraries/sdks/python, api/migration-2026-10-21, api/errors, api/handle-errors, api/rate-limits
- https://platform.claude.com/docs/en/agents-and-tools/tool-use/ pages: define-tools, handle-tool-calls, parallel-tool-use, strict-tool-use
- https://platform.claude.com/docs/en/build-with-claude/ pages: prompt-caching, context-editing, compaction, token-counting, preserved-thinking, structured-outputs, effort, handling-stop-reasons
- https://pypi.org/project/anthropic/, https://github.com/anthropics/anthropic-sdk-python/blob/main/MIGRATION.md, https://pydantic.dev/docs/httpx2/advanced/transports/
- https://docs.ollama.com/ pages: api/chat, api/tags, api/errors, context-length, modelfile, faq, capabilities/structured-outputs, capabilities/tool-calling, capabilities/thinking
- https://github.com/ollama/ollama-python, https://github.com/ollama/ollama (server/prompt.go, server/routes.go), https://ollama.com/library
