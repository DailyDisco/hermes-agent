# Caller guide: the `prompt_too_large` rejection and how to chunk

The gateway runs a pre-flight prompt-size guard on every inbound API request
(`/v1/runs`, `/v1/chat/completions`, `/v1/responses`). If the composed prompt
exceeds the configured limit, the request is rejected with **HTTP 413
`code=prompt_too_large` before any provider dispatch**. No upstream call is
made, so retrying the same oversized prompt fails identically and fast.

Operator-side triage for these rejections lives in
`docs/runbooks/prompt-size-rejection-triage.md`.

## 1. What gets measured

- The guard measures the **composed message list**: your `messages` array plus
  the optional `system` text (layered on top as a system message).
- Tool/function **definitions are not counted** by the guard.
- The limit is `gateway.max_prompt_tokens` (default **500,000 tokens**),
  resolved per request from config. Missing or invalid values fall back to the
  default.
- Boundary is strict `>`: a prompt of exactly the limit is **allowed**; only
  `limit + 1` and above is rejected.

## 2. Reading the 413 error body

```json
{
  "error": {
    "code": "prompt_too_large",
    "message": "Prompt too large: 812,340 estimate tokens exceed the limit of 500,000. Chunk the prompt and retry.",
    "prompt_tokens": 812340,
    "limit": 500000,
    "excess_tokens": 312340,
    "token_source": "estimate",
    "hint": "chunk the prompt and retry",
    "request_id": "run_abc123"
  }
}
```

| Field | Meaning |
|---|---|
| `prompt_tokens` | The guard's measured size of the composed prompt. |
| `limit` | The effective limit for this request (default 500000). |
| `excess_tokens` | `prompt_tokens - limit` (never negative). How far over you are. |
| `token_source` | `"estimate"` or `"exact"`. See the caveat below. |
| `request_id` | Correlates this error with the gateway's `prompt_size_rejection` log event. Present for `/v1/runs` (`run_*`) and `/v1/chat/completions` (`chatcmpl-*`); **omitted** for `/v1/responses` without a durable `Idempotency-Key`. |

**Estimate caveat:** inbound HTTP requests never carry a provider-reported
token count pre-dispatch, so you will always see `token_source: "estimate"`.
The estimator is a rough pre-flight measure (CJK-aware, ~`bytes/4` for text,
flat per-image cost), not a tokenizer. Treat counts as approximate: if you are
within ~10% of the limit, assume you are over until proven otherwise.
`"exact"` only occurs for internal callers that pass a provider-reported count
on the request itself.

## 3. Retry semantics (what the gateway will and won't do for you)

- **413 is terminal for that request.** The gateway does not retry it, and the
  internal cron/wake path retries only HTTP 429; any other >=400 raises
  immediately. Chunking is the only recovery.
- **Rejected `/v1/runs` requests consume no idempotency key** (the guard fires
  before the idempotency reserve), so you may re-POST the same request with the
  same `Idempotency-Key` after chunking without collision.
- There is no backoff requirement: the rejection costs no provider tokens.

## 4. Computing a safe chunk size

1. **Measure your fixed overhead**: the system prompt plus any shared context
   you will repeat in every chunk (task instructions, retrieved reference
   material, schemas). Rough estimate: `len(text) / 4` for ASCII text, more for
   CJK.
2. **Subtract from the limit and keep a margin** for estimate error:

   ```text
   per_chunk_budget = (limit - overhead) * 0.85      # 15% margin recommended
   ```

   Example with defaults: `limit = 500,000`, overhead `25,000` →
   `(500,000 - 25,000) * 0.85 ≈ 403,750`. Round down to a clean number
   (400,000) and target that per chunk.
3. **Sanity-check with the error you already got**: `excess_tokens` tells you
   how many tokens you must remove. If `prompt_tokens / limit ≈ 1.6`, you need
   at least 2 chunks; halve your content, don't trim 20%.

If a single message's content alone exceeds `per_chunk_budget` (e.g. one huge
document), split that content itself at paragraph/section boundaries before
packing.

## 5. Recommended chunking strategy

1. **Split only at message boundaries.** Never cut a message in half; pack
   whole messages (user/assistant/tool) into chunks until `per_chunk_budget`
   is reached, then start the next chunk.
2. **Repeat the fixed head in every chunk.** Every chunk request carries the
   same system prompt and shared context, so each chunk is independently
   interpretable.
3. **Vary only the chunk-specific slice.** The part that changes per chunk is
   the payload being processed (a history window, a batch of documents, a set
   of rows). Chunk-specific content must not appear in other chunks.
4. **Dedupe.** Do not re-send prior chunks' payload inside later chunks. If you
   add a small overlap for continuity (last N messages of the previous chunk),
   count that overlap toward `per_chunk_budget`.
5. **Process sequentially and aggregate.** Each chunk is a separate request;
   combine the results client-side.

```python
LIMIT = 500_000  # gateway.max_prompt_tokens default; read error.limit for the live value
head = [system_message] + shared_context_messages   # repeated in every chunk
budget = int((LIMIT - est_tokens(head)) * 0.85)     # per-chunk payload budget

chunks, current, size = [], [], 0
for msg in payload_messages:                        # split at message boundaries only
    t = est_tokens([msg])
    if current and size + t > budget:
        chunks.append(current); current, size = [], 0
    current.append(msg); size += t
if current:
    chunks.append(current)

for chunk in chunks:
    post({"system": system_text, "messages": head + chunk})  # same head every time
```

## 6. When one prompt legitimately needs more than the limit

The limit is an operator config (`gateway.max_prompt_tokens`), not something a
caller can override per request. If your workload genuinely requires prompts
above the limit, raise it with the gateway operator rather than working around
the guard; the guard fails open only on internal evaluation errors, never for
oversized prompts.