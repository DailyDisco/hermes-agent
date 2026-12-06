"""Per-job prompt-token budget: ledger, 80% warning event, JSONL stream.

Implements the warning half of the prompt-budget circuit breaker design
(docs/design/prompt-budget-circuit-breaker.md): the ledger is per-fire (reset at
run_job entry, never persisted), the basis is provider-reported
``agent.session_prompt_tokens`` once the agent exists, with a heuristic
``len(flattened history) // 4`` fallback tagged ``estimate`` when the provider
count is unavailable. The 80% ``token_budget_warning`` event fires exactly once per
fire, never blocks the fire, and writes to ``cron/events.jsonl`` plus the normal
logger. The forced-summarization step is NOT part of this module (separate task).
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone, UTC
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

DEFAULT_MAX_PROMPT_TOKENS = 500_000
WARN_FRACTION = 0.8
CHARS_PER_TOKEN = 4
EVENT_NAME = "token_budget_warning"


def _utcnow_iso_ms() -> str:
    now = datetime.now(UTC)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def resolve_max_prompt_tokens(job: Any) -> int:
    """Read the per-job cap for this fire. Never raises: a hand-edited or stale record falls
    back to the default with a warning rather than killing the fire."""
    if not isinstance(job, dict):
        return DEFAULT_MAX_PROMPT_TOKENS
    raw = job.get("max_prompt_tokens")
    try:
        from cron.jobs import _normalize_max_prompt_tokens

        return _normalize_max_prompt_tokens(raw)
    except Exception as exc:
        logger.warning(
            "Job %s: invalid max_prompt_tokens %r — using default %d (%s)",
            job.get("id") or "?", raw, DEFAULT_MAX_PROMPT_TOKENS, exc,
        )
        return DEFAULT_MAX_PROMPT_TOKENS


def _flatten_content(msg: Any) -> str:
    if isinstance(msg, dict):
        content = msg.get("content")
    else:
        content = getattr(msg, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or ""))
            else:
                parts.append(str(item))
        return "\n".join(p for p in parts if p)
    if content is None:
        return ""
    try:
        return json.dumps(content)
    except Exception:
        return str(content)


def flatten_history(messages: Any) -> str:
    return "\n\n".join(_flatten_content(m) for m in (messages or []) if m is not None)


def estimate_tokens(messages: Any) -> int:
    """Heuristic fallback: 4 chars per token over the flattened history (matches scout-context-guard)."""
    chars = 0
    for m in messages or []:
        chars += len(_flatten_content(m))
        if isinstance(m, dict):
            tc = m.get("tool_calls")
            if tc:
                try:
                    chars += len(json.dumps(tc))
                except Exception:
                    pass
    return chars // CHARS_PER_TOKEN


class TokenBudgetLedger:
    """Per-fire accumulated-context ledger with a one-shot 80% warning.

    The provider-reported value always wins the fire once available; the
    heuristic estimate is used only when the provider count is unavailable.
    """

    def __init__(self, job_id: str, fire_id: str, max_tokens: int, warn_fraction: float = WARN_FRACTION):
        self.job_id = str(job_id or "")
        self.fire_id = str(fire_id or "")
        self.max_tokens = max_tokens if isinstance(max_tokens, int) and max_tokens > 0 else DEFAULT_MAX_PROMPT_TOKENS
        self.warn_fraction = float(warn_fraction)
        self.warned = False

    @property
    def threshold(self) -> int:
        return int(self.max_tokens * self.warn_fraction)

    def _maybe_emit(self, current_tokens: int, basis: str) -> Optional[dict[str, Any]]:
        if self.warned:
            return None
        if current_tokens is None or current_tokens < self.threshold:
            return None
        self.warned = True
        current = int(current_tokens)
        return {
            "ts": _utcnow_iso_ms(),
            "event": EVENT_NAME,
            "job_id": self.job_id,
            "fire_id": self.fire_id,
            "current_tokens": current,
            "threshold": self.max_tokens,
            "headroom": max(0, self.max_tokens - current),
            "pct": round(current / self.max_tokens, 4),
            "basis": basis,
        }

    def update_provider(self, current_tokens: Any) -> Optional[dict[str, Any]]:
        if isinstance(current_tokens, bool) or not isinstance(current_tokens, (int, float)):
            return None
        return self._maybe_emit(int(current_tokens), "provider")

    def update_estimate(self, messages: Any) -> Optional[dict[str, Any]]:
        return self._maybe_emit(estimate_tokens(messages), "estimate")


def events_path(hermes_home: Optional[Path] = None) -> Path:
    home = hermes_home if hermes_home is not None else _get_default_home()
    return Path(home) / "cron" / "events.jsonl"


def _get_default_home() -> Path:
    try:
        from hermes_constants import get_hermes_home

        return get_hermes_home()
    except Exception:
        return Path(".")


def emit_token_budget_warning(event: dict[str, Any], *, hermes_home: Optional[Path] = None) -> bool:
    """Write one JSONL line to cron/events.jsonl and log the warning. NEVER raises."""
    try:
        path = events_path(hermes_home)
        try:
            from cron.jobs import _ensure_cron_dir

            _ensure_cron_dir(path.parent)
        except Exception:
            path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(event, ensure_ascii=False)
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception as exc:
        logger.warning("token_budget_warning events write failed: %s", exc)
        return False
    logger.warning(
        "token_budget_warning: job %s run %s at %.1f%% of max_prompt_tokens (%s / %s, headroom %s, basis %s)",
        event.get("job_id"), event.get("fire_id"), (event.get("pct") or 0.0) * 100.0,
        event.get("current_tokens"), event.get("threshold"), event.get("headroom"),
        event.get("basis"),
    )
    return True
