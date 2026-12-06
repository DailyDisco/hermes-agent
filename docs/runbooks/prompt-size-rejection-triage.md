# Runbook: prompt-size guard rejection triage

Inbound requests whose composed prompt exceeds `gateway.max_prompt_tokens`
(default **500,000**, boundary is strict `>`: exactly-at-limit is allowed) are
rejected **HTTP 413 `code=prompt_too_large` before provider dispatch** on
`/v1/runs`, `/v1/chat/completions`, and `/v1/responses`. Caller-facing chunking
guide: `docs/prompt-size-chunking.md`. Separate outbound-side cron budget gates
(not this inbound guard): `docs/design/prompt-budget-circuit-breaker.md` and
`docs/design/prompt-size-circuit-breaker.md`.

Guard behavior notes that affect triage:

- The guard **fails open**: if the check itself errors, the request proceeds and
  a `prompt-size-guard: check failed open` WARNING is logged instead. Zero
  rejections can therefore undercount pathological prompts in that rare mode.
- Counts are `estimate` (rough pre-flight estimator, CJK-aware ~bytes/4) for
  all inbound HTTP traffic; `exact` only when the request itself carries a
  provider-reported count (internal callers).
- Rejected requests consume **no idempotency key** (`/v1/runs` reserves after
  the guard) and the retry ladder never sees them (`gateway/wake.py` retries
  only 429). A dominant caller produces fast repeated failures, not retry
  storms or upstream token burn.
- The limit resolves per request from config; missing/invalid
  `gateway.max_prompt_tokens` falls back to the default with a warning.

## 1. Where the evidence lives

| Signal | Name | Notes |
|---|---|---|
| Log event | `prompt_size_rejection` | logger `gateway.prompt_size_guard`, WARNING, one single-line JSON record per rejection |
| Metric | `gateway_prompt_rejections_total{caller, model}` | in-process counter, one increment per rejection; **process lifetime** (the daily `metrics_today` reset does not clear it; gateway restart does) |
| Metric exposure | `GET /health/detailed` → `.api_server.prompt_rejections` | rows `[{caller, model, count}]`, highest count first; Bearer auth (`API_SERVER_KEY`); default port 8642 |

Log file: `~/.hermes/logs/gateway.log` (rotated: `gateway.log.1`, ...).
`journalctl -u hermes-gateway` has **no entries** (verified 2026-12-06): the
gateway logs to the file, not journald.

Log record fields (whitelist; ids and counts only, never prompt content):
`event`, `timestamp` (ISO-8601 UTC, ms, `Z`), `route` (`runs` |
`chat_completions` | `responses` | `?`), `prompt_tokens`, `limit`,
`excess_tokens`, `token_source`, `caller`, `model`, `request_id` (always
present; `""` when the route has no id), plus `profile` / `user_agent` when
known. `caller` = first non-empty of `peer_principal`, `remote`, `peer_ip`,
`forwarded_for`, `real_ip` from the request audit context; `"unknown"` when
nothing identifies the client.

## 2. Log queries (copy-pasteable; jq pattern verified against the emitted format)

```bash
# Raw rejection events (current + rotated logs), one JSON object per line:
grep -h '"event":"prompt_size_rejection"' ~/.hermes/logs/gateway.log* | sed 's/^[^{]*//'

# Who is dominating: rejections per caller with worst excess and models touched
grep -h '"event":"prompt_size_rejection"' ~/.hermes/logs/gateway.log* | sed 's/^[^{]*//' \
  | jq -s 'group_by(.caller)
           | map({caller: .[0].caller, rejections: length,
                  max_excess: (map(.excess_tokens) | max),
                  max_prompt_tokens: (map(.prompt_tokens) | max),
                  models: (map(.model) | unique)})
           | sort_by(-.rejections)'

# Correlate one rejected request (join with the caller's error.request_id)
grep -h '"event":"prompt_size_rejection"' ~/.hermes/logs/gateway.log* | sed 's/^[^{]*//' \
  | jq -s 'map(select(.request_id == "run_abc123"))'

# Time window (timestamps are ISO-8601 UTC in the payload, so they string-sort)
grep -h '"event":"prompt_size_rejection"' ~/.hermes/logs/gateway.log* | sed 's/^[^{]*//' \
  | jq -s 'map(select(.timestamp >= "2026-12-06T00:00:00Z"))'
```

`sed 's/^[^{]*//'` strips the `YYYY-MM-DD HH:MM:SS,mmm WARNING
gateway.prompt_size_guard: ` prefix so each line is pure JSON.

Live counter snapshot (no log parsing):

```bash
curl -s -H "Authorization: Bearer ***" \
  http://127.0.0.1:8642/health/detailed | jq '.api_server.prompt_rejections'
```

A Prometheus text renderer exists
(`gateway/prompt_size_guard.py:format_rejection_metrics_prometheus`) but no
scrape endpoint is wired yet; use the snapshot above.

## 3. Interpreting `excess_tokens`

`excess_tokens = max(0, prompt_tokens - limit)`. It says how far over the
caller is, which decides the fix class:

- **Small excess (≲10% of limit)**: trimming, history compaction, or dropping
  one bulky tool result usually suffices. Remember counts are estimates: an
  excess of a few thousand tokens is inside estimator error.
- **Large excess (>50%)**: e.g. the motivating case, ~812K prompts against a
  500K limit (`prompt_tokens / limit ≈ 1.6`). Trimming will not save it; the
  caller needs structural chunking (≥2 chunks: split by message boundary,
  repeat system + shared context per chunk, dedupe). See
  `docs/prompt-size-chunking.md` §4-5.
- **`token_source: "estimate"`** on every inbound line is normal. `"exact"`
  means an internal caller passed a provider-reported count; trust it over
  estimates.

## 4. When a single caller dominates rejections

1. **Identify the job.** From the per-caller query: `caller` (peer IP or
   named principal), `profile` (when present), `route`, and `request_id`
   (`run_*` for `/v1/runs`, `chatcmpl-*` for completions). Map `request_id` to
   the run/completion record to name the actual cron job or client.
2. **Confirm blast radius.** Rejections are fail-fast and cost no provider
   tokens; the caller's job is simply failing repeatedly. Check whether the job
   is still "succeeding" via stale results or partial chunking upstream.
3. **Pick the smallest fix:**
   - **Caller-side (preferred):** point the job owner at
     `docs/prompt-size-chunking.md`; the error body already carries
     `prompt_tokens`, `limit`, `excess_tokens`, so their chunker can size
     itself from the rejection without re-probing.
   - **Context-assembly bug:** runaway append loops or unbounded history show
     up as `excess_tokens` growing across a caller's events (compare
     `prompt_tokens` over time in the raw query). Fix the job, not the limit.
   - **Legitimate large workload:** raise `gateway.max_prompt_tokens` in
     gateway config. This is an infra change: requires owner approval per ops
     rules, and prefer per-job fixes over raising the global door.
4. **Verify recovery.** After the fix, the per-caller query shows no new lines
   for that caller, and `.api_server.prompt_rejections` stops incrementing for
   their `{caller, model}` row (counter is process-lifetime, so compare deltas
   or restart baselines, not absolute values).

## 5. Baseline

As of 2026-12-06 07:06 CST: `grep -c prompt_size_rejection
~/.hermes/logs/gateway.log` = **0**. The guard landed on repo HEAD
(`f94fd7957a1`, 2026-12-06); confirm the running gateway actually includes it
before reading "no rejections" as "no oversized prompts". Pre-guard evidence
that motivated the feature: six jobs exceeding 800K prompt tokens per call
(root card t_231ac8c7).