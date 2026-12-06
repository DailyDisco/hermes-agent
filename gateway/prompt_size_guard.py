"""Pre-flight prompt-size guard for inbound gateway API requests.

Request-side counterpart of the cron budget gate (docs/design/prompt-budget-circuit-breaker.md
and docs/design/prompt-size-circuit-breaker.md): an inbound request whose composed prompt
exceeds the configured limit is rejected with a structured error BEFORE provider dispatch,
so no upstream API call is made for it and the caller is forced to chunk.

Token counting reuses the gateway's existing accounting sources — never a second tokenizer:

- ``exact``: a provider-reported prompt-token count carried on the request itself — the same
  source ``agent/turn_usage.py`` folds into the session billing totals. Inbound HTTP requests
  never carry one pre-dispatch, so this only fires for internal callers that pass it.
- ``estimate``: ``agent.model_metadata.estimate_messages_tokens_rough`` — the same pre-flight
  estimator the context compressor's preflight walk uses (CJK-aware, ceil(bytes/4), calibrated
  against cl100k/o200k/Qwen2.5). The result is always tagged with its source so a consumer
  never mistakes an estimate for a provider count.

The check is exposed as a pure function ``(request, limit) -> {allowed, prompt_tokens, limit,
source}`` (unit-testable, no I/O beyond the estimator). ``guard_inbound_request`` resolves the
configured limit (``gateway.max_prompt_tokens``, default 500000) and runs the check without
raising: a guard that cannot evaluate fails open (the request proceeds) rather than taking the
request down. Boundary is ``>``: a prompt exactly at the limit is allowed.

Every rejection emits one machine-parseable JSON log record (``event=prompt_size_rejection``:
timestamp, route, request/job id, caller identity, model, token count, limit, excess, source)
and increments the ``gateway_prompt_rejections_total`` counter labeled by caller and model, so
rejection volume per caller is findable in a single log query and graphable from the counter
snapshot (``rejection_metric_snapshot``) or Prometheus text
(``format_rejection_metrics_prometheus``). Ids and counts only — never prompt content.

Request shape (mapping or object with the same attribute names):

- ``messages``: OpenAI-style message dicts composing the prompt (history + this turn).
- ``system``: optional system text layered on top of ``messages``.
- ``prompt_tokens`` / ``usage.prompt_tokens`` / ``exact_prompt_tokens``: optional
  provider-reported exact count; when present and positive it wins over the estimate.
"""
from __future__ import annotations

import json
import logging
import threading
from datetime import UTC, datetime
from typing import Any, Optional

logger = logging.getLogger(__name__)

DEFAULT_MAX_PROMPT_TOKENS = 500_000

# ── Rejection telemetry ──────────────────────────────────────────────────────
# One counter, labeled by caller and model, incremented exactly once per rejection
# (the only increment site is guard_inbound_request's rejection branch). The JSON
# log line is the durable, queryable record; the registry backs the snapshot and
# the Prometheus text renderer. Both live in-process: the gateway has no external
# metrics pipeline, and /health/detailed serves the snapshot to dashboards.

REJECTION_METRIC_NAME = "gateway_prompt_rejections_total"

_rejection_counts: dict[tuple[str, str], int] = {}
_rejection_counts_lock = threading.Lock()


def _utc_timestamp() -> str:
    """ISO-8601 UTC with millisecond precision: string-sortable and parseable by any
    log query, so a time window plus ``event=prompt_size_rejection`` is one filter."""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def caller_identity(audit: Optional[dict[str, Any]]) -> str:
    """Caller/client identity from ``_request_audit_context`` metadata: the first
    non-empty identity wins — named portal principal first, then the direct peer,
    then forwarding headers. ``"unknown"`` when nothing identifies the client."""
    if not audit:
        return "unknown"
    for key in ("peer_principal", "remote", "peer_ip", "forwarded_for", "real_ip"):
        value = audit.get(key)
        if value:
            return str(value)
    return "unknown"


def rejection_context(audit: Optional[dict[str, Any]], *, request_id: Any = "",
                      model: Any = "", profile: Any = "") -> dict[str, str]:
    """The context fields one guard rejection rides on: caller derived from the audit
    metadata, plus the request/job id, model and profile. Route handlers build this
    from ``self._request_audit_context(request)``; ids and identity only."""
    audit = audit or {}
    return {
        "request_id": str(request_id or ""),
        "caller": caller_identity(audit),
        "model": str(model or "") or "unknown",
        "profile": str(profile or ""),
        "user_agent": str(audit.get("user_agent", "") or ""),
    }


def record_rejection(*, route: str = "", prompt_tokens: int = 0, limit: int = 0,
                     source: str = "", context: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Emit one structured rejection event: a single-line JSON log record plus one
    increment of ``gateway_prompt_rejections_total{caller, model}``.

    Called exactly once per rejection, from :func:`guard_inbound_request`. The log
    payload is a whitelist (event, timestamp, route, counts, source, caller, model,
    request_id, profile, user_agent): unknown context keys are dropped, so prompt
    content cannot reach the line even if a caller passes it. Never raises —
    telemetry failure must not touch the request path. Returns the emitted payload.
    """
    try:
        prompt_tokens_n, limit_n = int(prompt_tokens), int(limit)
    except (TypeError, ValueError):
        prompt_tokens_n, limit_n = 0, 0
    payload: dict[str, Any] = {
        "event": "prompt_size_rejection",
        "timestamp": _utc_timestamp(),
        "route": route or "?",
        "prompt_tokens": prompt_tokens_n,
        "limit": limit_n,
        "excess_tokens": max(0, prompt_tokens_n - limit_n),
        "token_source": source,
    }
    ctx = context or {}
    caller = str(ctx.get("caller") or "unknown")
    model = str(ctx.get("model") or "unknown")
    payload["caller"] = caller
    payload["model"] = model
    # request_id is always present ("" when the route has no id yet) so every event
    # line carries the same key set; profile/user_agent ride along only when known.
    payload["request_id"] = str(ctx.get("request_id") or "")
    for key in ("profile", "user_agent"):
        if ctx.get(key):
            payload[key] = str(ctx[key])
    try:
        logger.warning(json.dumps(payload, separators=(",", ":"), sort_keys=True))
    except Exception:
        pass
    try:
        with _rejection_counts_lock:
            _rejection_counts[(caller, model)] = _rejection_counts.get((caller, model), 0) + 1
    except Exception:
        pass
    return payload


def rejection_metric_snapshot() -> list[dict[str, Any]]:
    """``gateway_prompt_rejections_total`` as labeled rows, highest count first:
    ``[{"caller": ..., "model": ..., "count": ...}, ...]``. Empty when no rejection
    has occurred."""
    with _rejection_counts_lock:
        items = list(_rejection_counts.items())
    rows = [{"caller": caller, "model": model, "count": count}
            for (caller, model), count in items]
    rows.sort(key=lambda row: (-row["count"], row["caller"], row["model"]))
    return rows


def format_rejection_metrics_prometheus() -> str:
    """The counter registry in Prometheus text exposition format (scrape-ready if a
    pull endpoint is ever added). Label values are backslash/quote-escaped."""
    def _esc(value: str) -> str:
        return value.replace("\\", "\\\\").replace('"', '\\"')

    lines = [
        f"# HELP {REJECTION_METRIC_NAME} Inbound requests rejected by the prompt-size guard.",
        f"# TYPE {REJECTION_METRIC_NAME} counter",
    ]
    for row in rejection_metric_snapshot():
        lines.append(
            f'{REJECTION_METRIC_NAME}{{caller="{_esc(row["caller"])}",'
            f' model="{_esc(row["model"])}"}} {row["count"]}')
    return "\n".join(lines) + "\n"


def normalize_max_prompt_tokens(value: Any) -> int:
    """Validate a configured prompt-size limit. Mirrors ``cron.jobs._normalize_max_prompt_tokens``:
    absent means the global default; a bool is never a token count; ints must be positive; a string
    that parses as an exact integer is coerced then validated; anything else raises."""
    if value is None:
        return DEFAULT_MAX_PROMPT_TOKENS
    if isinstance(value, bool):
        raise ValueError(
            f"max_prompt_tokens must be a positive integer of tokens, not a boolean ({value!r}).")
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return DEFAULT_MAX_PROMPT_TOKENS
        if not text.lstrip("+-").isdigit():
            raise ValueError(
                f"max_prompt_tokens must be a positive integer of tokens, not {value!r}.")
        value = int(text)
    if isinstance(value, float):
        raise ValueError(
            f"max_prompt_tokens must be a positive integer of tokens, not {value!r}.")
    if not isinstance(value, int):
        raise ValueError(
            f"max_prompt_tokens must be a positive integer of tokens, not {value!r}.")
    if value <= 0:
        raise ValueError(
            f"max_prompt_tokens must be a positive integer of tokens, not {value!r}.")
    return value


def resolve_max_prompt_tokens(config: Optional[dict[str, Any]] = None) -> int:
    """Read ``gateway.max_prompt_tokens`` (default 500000). Never raises: an unreadable or
    invalid value falls back to the default with a warning rather than rejecting requests
    at the door with the wrong budget."""
    if config is None:
        try:
            from hermes_cli.config import load_config

            config = load_config()
        except Exception as exc:
            logger.warning(
                "prompt-size-guard: config unreadable (%s); using default max_prompt_tokens %d",
                exc, DEFAULT_MAX_PROMPT_TOKENS)
            return DEFAULT_MAX_PROMPT_TOKENS
    raw: Any = None
    try:
        from hermes_cli.config import cfg_get

        raw = cfg_get(config, "gateway", "max_prompt_tokens")
        return normalize_max_prompt_tokens(raw)
    except Exception as exc:
        logger.warning(
            "prompt-size-guard: invalid gateway.max_prompt_tokens %r — using default %d (%s)",
            raw, DEFAULT_MAX_PROMPT_TOKENS, exc)
        return DEFAULT_MAX_PROMPT_TOKENS


def _request_get(request: Any, key: str, default: Any = None) -> Any:
    if isinstance(request, dict):
        return request.get(key, default)
    return getattr(request, key, default)


def _exact_prompt_tokens(request: Any) -> Optional[int]:
    """Provider-reported prompt-token count when the request carries one (the billing-accounting
    source); ``None`` when no exact count is available pre-dispatch."""
    candidates: list[Any] = []
    usage = _request_get(request, "usage")
    if isinstance(usage, dict):
        candidates.append(usage.get("prompt_tokens"))
    for key in ("prompt_tokens", "exact_prompt_tokens"):
        candidates.append(_request_get(request, key))
    for value in candidates:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if value > 0:
            return int(value)
    return None


def _compose_messages(request: Any) -> list[Any]:
    """The message list the request composes: optional system text on top of ``messages``."""
    messages = _request_get(request, "messages")
    composed = list(messages) if isinstance(messages, (list, tuple)) else []
    system = _request_get(request, "system")
    if isinstance(system, str) and system.strip():
        composed.insert(0, {"role": "system", "content": system})
    return composed


def estimate_request_tokens(request: Any) -> int:
    """Estimate the request's prompt tokens with the existing pre-flight estimator
    (``agent.model_metadata.estimate_messages_tokens_rough``); no second tokenizer."""
    from agent.model_metadata import estimate_messages_tokens_rough

    return estimate_messages_tokens_rough(_compose_messages(request))


def check_prompt_size(request: Any, limit: Any) -> dict[str, Any]:
    """Pure pre-flight check: ``(request, limit)`` -> ``{allowed, prompt_tokens, limit, source}``.

    ``source`` is ``"exact"`` when the request carries a provider-reported prompt-token count and
    ``"estimate"`` when the existing rough estimator measured it. Boundary: ``prompt_tokens``
    exactly at ``limit`` is allowed; only ``> limit`` is rejected. ``limit`` is normalized
    (``None`` -> the 500000 default; invalid values raise ``ValueError`` — production callers
    resolve the limit through :func:`resolve_max_prompt_tokens`, which never produces one).
    """
    limit_n = normalize_max_prompt_tokens(limit)
    exact = _exact_prompt_tokens(request)
    if exact is not None:
        prompt_tokens, source = exact, "exact"
    else:
        prompt_tokens, source = estimate_request_tokens(request), "estimate"
    return {
        "allowed": prompt_tokens <= limit_n,
        "prompt_tokens": prompt_tokens,
        "limit": limit_n,
        "source": source,
    }


def guard_inbound_request(request: Any, *, limit: Optional[int] = None,
                          route: str = "", context: Optional[dict[str, Any]] = None) -> Optional[dict[str, Any]]:
    """Config-driven guard for one inbound request. Resolves ``gateway.max_prompt_tokens`` when
    ``limit`` is not given, runs :func:`check_prompt_size`, and on rejection emits the structured
    telemetry event (:func:`record_rejection`: one JSON log line + one counter increment).

    ``context`` (normally :func:`rejection_context` output) carries the caller identity,
    request/job id, model and profile that ride on the event; unknown keys are dropped.

    Never raises: returns ``None`` (fail open — the request proceeds as before) when the guard
    itself cannot evaluate, so a guard bug never changes request behavior.
    """
    try:
        effective_limit = resolve_max_prompt_tokens() if limit is None else limit
        result = check_prompt_size(request, effective_limit)
    except Exception as exc:
        logger.warning(
            "prompt-size-guard: check failed open on route %s (%s)", route or "?", exc)
        return None
    if not result["allowed"]:
        record_rejection(
            route=route,
            prompt_tokens=result["prompt_tokens"],
            limit=result["limit"],
            source=result["source"],
            context=context,
        )
    return result