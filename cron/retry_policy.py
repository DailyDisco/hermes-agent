"""Config-driven model attempt ladder and per-failure-class retry policy for cron jobs.

Policy shape (job-level ``retry_policy``, overridable profile-wide via
``cron.model_retry_policy`` in config.yaml):

    {
      "enabled": true,
      "max_attempts": 3,
      "ladder": [{"provider": "gemini", "model": "gemini-4-neon"},
                 {"provider": "qwenlocal", "model": "local-worker"},
                 {"provider": "gemini", "model": "gemini-4-neon"}],
      "backoff_seconds": {"timeout": 10, "malformed_output": 5},
      "trigger_classes": ["provider_unavailable", "rate_limit", "timeout",
                          "context_overflow", "malformed_output"]
    }

Ladder rung 0 documents the primary route (the job's own pinned model/provider);
the mid-run chain the agent walks is ``ladder[1:max_attempts]``. When no ladder is
configured, one is synthesized from the job's pinned route + ``fallback_providers``.

Failure classes group the ``FailoverReason`` values observed in cron logs into the
classes the retry triggers name (context-length overflow, timeout, rate limit,
malformed output, provider-unavailable). ``trigger_classes`` selects which classes
may walk the ladder; ``backoff_seconds`` sets a flat pre-switch delay per class.
The ``rate_limit`` class defaults to 0 because the runtime already arms a
rate-limit cooldown and ``switch_deferred_by_reset`` defers the switch itself.

Revert without a redeploy: set ``retry_policy.enabled=false`` on the job, or
``cron.model_retry_policy.enabled=false`` in config.yaml. With no active policy the
scheduler keeps the legacy ``fallback_providers`` derivation byte-for-byte.

Per-attempt audit: ``ModelAttemptAudit`` writes one JSONL line per failed ladder
rung (``attempt_failed`` / ``chain_exhausted``) and one terminal line per fire
(``run_finished``) to ``<hermes_home>/cron/model_attempt_audit.jsonl`` — a separate
file from ``usage_audit.jsonl`` so the token-ceiling window sum is not double-counted.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger("cron.scheduler")

# Flat pre-switch sleeps are capped so a misconfigured policy cannot stall a fire.
RETRY_BACKOFF_CAP_S = 60.0

# Failure classes seen in cron logs (t_33bc057c evidence: 7x billing 402, interrupted,
# plus the context/timeout/rate-limit/malformed classes the retry triggers name).
FAILURE_CLASS_BY_REASON: dict[str, str] = {
    "billing": "provider_unavailable",
    "auth": "provider_unavailable",
    "auth_permanent": "provider_unavailable",
    "server_error": "provider_unavailable",
    "overloaded": "provider_unavailable",
    "model_not_found": "provider_unavailable",
    "model_entitlement": "provider_unavailable",
    "upstream_blocked": "provider_unavailable",
    "ssl_cert_verification": "provider_unavailable",
    "rate_limit": "rate_limit",
    "upstream_rate_limit": "rate_limit",
    "timeout": "timeout",
    "context_overflow": "context_overflow",
    "payload_too_large": "context_overflow",
    "format_error": "malformed_output",
    "incomplete_response": "malformed_output",
    "unknown": "unknown",
}

KNOWN_CLASSES = frozenset({"provider_unavailable", "rate_limit", "timeout",
                           "context_overflow", "malformed_output", "unknown"})

DEFAULT_MAX_ATTEMPTS = 3

# rate_limit rides the runtime's own cooldown/deferral machinery, hence 0.
DEFAULT_BACKOFF_SECONDS: dict[str, float] = {
    "provider_unavailable": 0,
    "rate_limit": 0,
    "timeout": 10,
    "context_overflow": 0,
    "malformed_output": 5,
}

DEFAULT_TRIGGER_CLASSES: tuple[str, ...] = (
    "provider_unavailable", "rate_limit", "timeout", "context_overflow", "malformed_output",
)

# Recommendation t_33bc057c option (b): gemini first, local-pool retry, gemini escalation.
# Used only as documentation/default reference; live ladders are job config.
RECOMMENDED_LADDER: tuple[dict[str, str], ...] = (
    {"provider": "gemini", "model": "gemini-4-neon"},
    {"provider": "qwenlocal", "model": "local-worker"},
    {"provider": "gemini", "model": "gemini-4-neon"},
)


def class_for_reason(reason: Any) -> Optional[str]:
    """Failure class for a ``FailoverReason`` (or its ``.value`` string); None when unmapped."""
    value = getattr(reason, "value", reason)
    if not isinstance(value, str):
        return None
    return FAILURE_CLASS_BY_REASON.get(value)


def reasons_for_classes(classes: Any) -> frozenset[str]:
    """Reason values whose class is in *classes* — the allowed-reasons set for the agent gate."""
    wanted = {str(c) for c in (classes or ())}
    return frozenset(r for r, c in FAILURE_CLASS_BY_REASON.items() if c in wanted)


def _normalize_ladder(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list):
        raise ValueError("retry_policy.ladder must be a list of provider/model rungs.")
    ladder: list[dict[str, str]] = []
    for rung in value:
        if not isinstance(rung, dict) or not {"provider", "model"} <= set(rung):
            raise ValueError("retry_policy.ladder rungs must contain at least provider and model.")
        provider = str(rung.get("provider") or "").strip()
        model = str(rung.get("model") or "").strip()
        if not provider or not model:
            raise ValueError("retry_policy.ladder provider and model must be nonempty strings.")
        entry: dict[str, str] = {"provider": provider, "model": model}
        if rung.get("base_url"):
            entry["base_url"] = str(rung["base_url"]).strip()
        ladder.append(entry)
    if not ladder:
        raise ValueError("retry_policy.ladder must not be empty.")
    return ladder


def normalize_retry_policy(value: Any) -> Optional[dict[str, Any]]:
    """Validate an authored ``retry_policy``; invalid values fail closed (ValueError).

    None passes through (absent policy = legacy behavior).
    """
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("retry_policy must be an object.")
    known = {"enabled", "max_attempts", "ladder", "backoff_seconds", "trigger_classes"}
    unknown = set(value) - known
    if unknown:
        raise ValueError(f"retry_policy has unknown keys: {sorted(unknown)}.")
    out: dict[str, Any] = {}
    if "enabled" in value:
        if not isinstance(value["enabled"], bool):
            raise ValueError("retry_policy.enabled must be a boolean.")
        out["enabled"] = value["enabled"]
    if "max_attempts" in value:
        try:
            max_attempts = int(value["max_attempts"])
        except (TypeError, ValueError):
            raise ValueError("retry_policy.max_attempts must be an integer.") from None
        if max_attempts < 1:
            raise ValueError("retry_policy.max_attempts must be >= 1.")
        out["max_attempts"] = max_attempts
    if "ladder" in value:
        out["ladder"] = _normalize_ladder(value["ladder"])
    if "backoff_seconds" in value:
        raw = value["backoff_seconds"]
        if not isinstance(raw, dict):
            raise ValueError("retry_policy.backoff_seconds must be an object keyed by failure class.")
        backoff: dict[str, float] = {}
        for cls, secs in raw.items():
            if cls not in KNOWN_CLASSES:
                raise ValueError(f"retry_policy.backoff_seconds has unknown class {cls!r}.")
            if isinstance(secs, bool) or not isinstance(secs, (int, float)) or secs < 0:
                raise ValueError(f"retry_policy.backoff_seconds[{cls!r}] must be a nonnegative number.")
            backoff[cls] = float(secs)
        out["backoff_seconds"] = backoff
    if "trigger_classes" in value:
        classes = value["trigger_classes"]
        if not isinstance(classes, list):
            raise ValueError("retry_policy.trigger_classes must be a list of failure classes.")
        cleaned = [str(c) for c in classes]
        unknown_cls = [c for c in cleaned if c not in KNOWN_CLASSES]
        if unknown_cls:
            raise ValueError(f"retry_policy.trigger_classes has unknown classes: {unknown_cls}.")
        out["trigger_classes"] = cleaned
    return out


def resolve_policy(job: Optional[dict[str, Any]], cfg: Any) -> Optional[dict[str, Any]]:
    """The effective retry policy for *job*, or None for legacy behavior.

    Merge order: defaults <- ``cron.model_retry_policy`` (config.yaml, profile-wide)
    <- ``retry_policy`` (job). A global ``enabled: false`` kills the policy for every
    job; a job-level ``enabled: false`` reverts that job alone. Both leave the legacy
    ``fallback_providers`` derivation in charge.
    """
    cron_cfg = cfg.get("cron") if isinstance(cfg, dict) else None
    global_raw = cron_cfg.get("model_retry_policy") if isinstance(cron_cfg, dict) else None
    if global_raw is not None:
        try:
            global_raw = normalize_retry_policy(global_raw)
        except ValueError as e:
            logger.warning("cron.model_retry_policy invalid (%s); ignoring it", e)
            global_raw = None
    if isinstance(global_raw, dict) and global_raw.get("enabled") is False:
        return None

    job_raw = job.get("retry_policy") if isinstance(job, dict) else None
    if job_raw is not None:
        try:
            job_raw = normalize_retry_policy(job_raw)
        except ValueError as e:
            logger.warning("Job %s retry_policy invalid (%s); using the legacy chain",
                           (job or {}).get("id"), e)
            job_raw = None
    if job_raw is None and not isinstance(global_raw, dict):
        return None  # nothing configured: legacy path

    merged: dict[str, Any] = {}
    for source in (global_raw, job_raw):
        if isinstance(source, dict):
            merged.update(source)
    # Defaults for keys neither source set.
    merged.setdefault("enabled", True)
    merged.setdefault("max_attempts", DEFAULT_MAX_ATTEMPTS)
    merged.setdefault("backoff_seconds", dict(DEFAULT_BACKOFF_SECONDS))
    merged.setdefault("trigger_classes", list(DEFAULT_TRIGGER_CLASSES))
    if merged.get("enabled") is False:
        return None

    # Ladder: configured, else synthesized from the job's pinned route + fallback_providers.
    ladder = merged.get("ladder")
    if not ladder:
        ladder = _synthesized_ladder(job)
    ladder = _normalize_ladder(ladder)
    max_attempts = max(1, int(merged.get("max_attempts") or DEFAULT_MAX_ATTEMPTS))
    chain = [dict(rung) for rung in ladder[1:max_attempts]]

    trigger_classes = [str(c) for c in merged.get("trigger_classes") or DEFAULT_TRIGGER_CLASSES]
    backoff_by_class = dict(DEFAULT_BACKOFF_SECONDS)
    backoff_by_class.update(merged.get("backoff_seconds") or {})
    backoff_by_reason = {
        reason: backoff_by_class[cls]
        for reason, cls in FAILURE_CLASS_BY_REASON.items()
        if cls in backoff_by_class
    }
    return {
        "enabled": True,
        "ladder": ladder,
        "max_attempts": max_attempts,
        "chain": chain,
        "trigger_classes": trigger_classes,
        "allowed_reasons": reasons_for_classes(trigger_classes),
        "backoff_seconds": backoff_by_class,
        "backoff_by_reason": backoff_by_reason,
    }


def _synthesized_ladder(job: Optional[dict[str, Any]]) -> list[dict[str, str]]:
    """Primary route + ``fallback_providers`` as an implicit ladder (ladder-less configs)."""
    ladder: list[dict[str, str]] = []
    if isinstance(job, dict):
        provider = str(job.get("provider") or "").strip()
        model = str(job.get("model") or "").strip()
        if provider and model:
            rung = {"provider": provider, "model": model}
            if job.get("base_url"):
                rung["base_url"] = str(job["base_url"]).strip()
            ladder.append(rung)
    for entry in (job.get("fallback_providers") or []) if isinstance(job, dict) else []:
        if isinstance(entry, dict) and entry.get("provider") and entry.get("model"):
            ladder.append({"provider": str(entry["provider"]), "model": str(entry["model"])})
    return ladder


class ModelAttemptAudit:
    """Per-attempt model audit rows for one cron fire. NEVER raises into the run.

    Rows land in ``<hermes_home>/cron/model_attempt_audit.jsonl`` (deliberately NOT
    ``usage_audit.jsonl``, whose lines the token-ceiling window sums). One line per
    failed ladder rung (event ``attempt_failed`` / ``chain_exhausted``) plus one
    terminal ``run_finished`` line with the final outcome.
    """

    FILENAME = "model_attempt_audit.jsonl"

    def __init__(self, job_id: str, fire_id: str, *, hermes_home: Any = None,
                 writer: Optional[Callable[[dict], None]] = None) -> None:
        self.job_id = job_id
        self.fire_id = fire_id
        self._hermes_home = hermes_home
        self._writer = writer
        self._attempt = 0
        self._attempt_started = time.monotonic()
        self._last_failed_current = False
        self._closed = False

    # -- paths ----------------------------------------------------------------
    def _path(self) -> Path:
        home = self._hermes_home
        if home is None:
            from hermes_constants import get_hermes_home
            home = get_hermes_home()
        return Path(home) / "cron" / self.FILENAME

    @staticmethod
    def _ts() -> str:
        now = datetime.now(UTC)
        return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"

    def _emit(self, row: dict) -> None:
        try:
            if self._writer is not None:
                self._writer(row)
                return
            path = self._path()
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        except Exception as e:  # audit bugs must never break the run
            logger.warning("model_attempt_audit write failed: %s", e)

    # -- agent-side hook ------------------------------------------------------
    def agent_callback(self, event: dict) -> None:
        """Called by the fallback walk on a rung switch or chain exhaustion."""
        try:
            self._attempt += 1
            self._last_failed_current = True
            now = time.monotonic()
            latency_ms = int((now - self._attempt_started) * 1000)
            self._attempt_started = now
            kind = str(event.get("event") or "attempt_failed")
            reason = event.get("reason")
            row = {
                "ts": self._ts(),
                "job_id": self.job_id,
                "fire_id": self.fire_id,
                "attempt": self._attempt,
                "event": "chain_exhausted" if kind == "chain_exhausted" else "attempt_failed",
                "model": event.get("from_model"),
                "provider": event.get("from_provider"),
                "to_model": event.get("to_model"),
                "to_provider": event.get("to_provider"),
                "reason": reason,
                "reason_class": class_for_reason(reason),
                "prompt_tokens": event.get("prompt_tokens"),
                "latency_ms": latency_ms,
                "outcome": "failed",
            }
            self._emit(row)
        except Exception as e:
            logger.debug("model_attempt_audit agent_callback failed: %s", e)

    # -- fire-level terminal row ----------------------------------------------
    def finish(self, result: Any, error: Optional[str], *, model: Any = None,
               provider: Any = None) -> None:
        """Terminal ``run_finished`` row for the fire; call once per run, never raises."""
        try:
            if self._closed:
                return
            self._closed = True
            now = time.monotonic()
            latency_ms = int((now - self._attempt_started) * 1000)
            result = result if isinstance(result, dict) else {}
            # A failed final rung already has its own row (attempt_failed /
            # chain_exhausted): the terminal row then describes that same attempt,
            # not a new one. A successful final rung is the attempt after the last
            # recorded failure.
            attempt = self._attempt
            if not (error and self._last_failed_current):
                attempt += 1
            row = {
                "ts": self._ts(),
                "job_id": self.job_id,
                "fire_id": self.fire_id,
                "attempt": attempt,
                "event": "run_finished",
                "model": model,
                "provider": provider,
                "reason": None,
                "reason_class": None,
                "prompt_tokens": result.get("prompt_tokens"),
                "completion_tokens": result.get("completion_tokens"),
                "total_tokens": result.get("total_tokens"),
                "latency_ms": latency_ms,
                "outcome": "error" if error else "success",
                "error": error,
            }
            self._emit(row)
        except Exception as e:
            logger.debug("model_attempt_audit finish failed: %s", e)