"""Per-job token ceiling: rolling 7-day usage cap with auto-pause + one alert per window.

Implements the design spec (token-ceiling-design.md): a per-job ``token_ceiling`` block in
jobs.json (``tokens_per_week``, ``window="week"``, ``action="pause"|"alert"``), counted from
``cron/usage_audit.jsonl`` over a rolling 7-day window ending at the check time. When the window
sum reaches the ceiling the job is paused (``enabled=false``, ``state="paused"``,
``paused_reason="token_ceiling_exceeded"``) and one ntfy alert fires per window per job via the
existing alert bridge (``alert_policy.send_text``).

Never raises: a hand-edited or stale record falls back to no ceiling with a warning, and an
alert failure is logged, never propagated.
"""
from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timedelta, timezone, UTC
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

WINDOW_DAYS = 7
SUPPORTED_WINDOWS = ("week",)
SUPPORTED_ACTIONS = ("pause", "alert")
PAUSED_REASON = "token_ceiling_exceeded"
ALERT_LANE = "token-ceiling"


def _get_default_home() -> Path:
    try:
        from hermes_constants import get_hermes_home

        return get_hermes_home()
    except Exception:
        return Path(".")


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _parse_ts(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def resolve_ceiling(job: Any) -> Optional[dict[str, Any]]:
    """Parse and validate the per-job ``token_ceiling`` block. Returns None (no ceiling) on any
    invalid shape, with a warning — never raises."""
    if not isinstance(job, dict):
        return None
    raw = job.get("token_ceiling")
    if raw is None:
        return None
    job_id = job.get("id") or "?"
    if not isinstance(raw, dict):
        logger.warning("Job %s: token_ceiling must be an object, got %r — ignoring", job_id, raw)
        return None
    tokens = raw.get("tokens_per_week")
    if isinstance(tokens, bool):
        logger.warning("Job %s: tokens_per_week must be a positive integer, got bool %r — ignoring", job_id, tokens)
        return None
    if isinstance(tokens, str):
        text = tokens.strip()
        if not text.lstrip("+-").isdigit():
            logger.warning("Job %s: tokens_per_week must be a positive integer, got %r — ignoring", job_id, tokens)
            return None
        tokens = int(text)
    if isinstance(tokens, float):
        logger.warning("Job %s: tokens_per_week must be an integer, got float %r — ignoring", job_id, tokens)
        return None
    if not isinstance(tokens, int) or tokens <= 0:
        logger.warning("Job %s: tokens_per_week must be a positive integer, got %r — ignoring", job_id, tokens)
        return None
    window = raw.get("window", "week")
    if not isinstance(window, str) or window.strip().lower() not in SUPPORTED_WINDOWS:
        logger.warning("Job %s: unsupported token_ceiling window %r — ignoring", job_id, window)
        return None
    window = window.strip().lower()
    action = raw.get("action", "pause")
    if not isinstance(action, str) or action.strip().lower() not in SUPPORTED_ACTIONS:
        logger.warning("Job %s: unsupported token_ceiling action %r — ignoring", job_id, action)
        return None
    action = action.strip().lower()
    return {"tokens_per_week": tokens, "window": window, "action": action}


def _usage_audit_path(hermes_home: Optional[Path]) -> Path:
    home = hermes_home if hermes_home is not None else _get_default_home()
    return Path(home) / "cron" / "usage_audit.jsonl"


def _line_tokens(record: dict) -> int:
    total = record.get("total_tokens")
    if isinstance(total, bool):
        total = None
    if isinstance(total, (int, float)):
        return int(total)
    prompt = record.get("prompt_tokens")
    completion = record.get("completion_tokens")
    if isinstance(prompt, bool):
        prompt = None
    if isinstance(completion, bool):
        completion = None
    if isinstance(prompt, (int, float)) or isinstance(completion, (int, float)):
        return int((prompt or 0) + (completion or 0))
    return 0


def window_usage(job_id: str, now: Optional[datetime] = None, hermes_home: Optional[Path] = None) -> int:
    """Sum total_tokens for *job_id* over the rolling 7-day window ending at *now*."""
    if not job_id:
        return 0
    now = now or _utcnow()
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    window_start = now - timedelta(days=WINDOW_DAYS)
    path = _usage_audit_path(hermes_home)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0
    total = 0
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        if record.get("job_id") != job_id:
            continue
        ts = _parse_ts(record.get("ts"))
        if ts is None:
            continue
        if ts < window_start or ts > now:
            continue
        total += _line_tokens(record)
    return total


def _alerts_marker_path(hermes_home: Optional[Path]) -> Path:
    home = hermes_home if hermes_home is not None else _get_default_home()
    return Path(home) / "cron" / "state" / "token_ceiling_alerts.json"


def _read_marker(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_marker(path: Path, job_id: str, window_start: datetime, alerted_at: datetime) -> None:
    try:
        data = _read_marker(path)
        data[job_id] = {
            "window_start": window_start.strftime("%Y-%m-%dT%H:%M:%S.") + f"{window_start.microsecond // 1000:03d}Z",
            "alerted_at": alerted_at.strftime("%Y-%m-%dT%H:%M:%S.") + f"{alerted_at.microsecond // 1000:03d}Z",
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
        tmp.replace(path)
    except Exception as exc:
        logger.warning("token_ceiling: alert marker write failed: %s", exc)


def _alert_already_sent(path: Path, job_id: str, now: datetime) -> bool:
    marker = _read_marker(path).get(job_id)
    if not isinstance(marker, dict):
        return False
    alerted_at = _parse_ts(marker.get("alerted_at"))
    if alerted_at is None:
        return False
    window_start = now - timedelta(days=WINDOW_DAYS)
    return alerted_at >= window_start


def _send_alert(job: dict, used: int, ceiling: int, hermes_home: Optional[Path]) -> bool:
    """Send one ntfy alert via the existing alert bridge. Returns True on send success."""
    job_id = job.get("id") or "?"
    job_name = job.get("name") or job_id
    text = (
        f"Token ceiling exceeded: {job_name} ({job_id}) - {used} / {ceiling} tokens "
        f"in last {WINDOW_DAYS} days. Job paused."
    )
    try:
        home = hermes_home if hermes_home is not None else _get_default_home()
        scripts_dir = Path(home) / "scripts"
        if str(scripts_dir) not in sys.path:
            sys.path.insert(0, str(scripts_dir))
        import alert_policy  # type: ignore

        return bool(alert_policy.send_text(ALERT_LANE, text))
    except Exception as exc:
        logger.warning("token_ceiling: alert send failed for job %s: %s", job_id, exc)
        return False


def check_and_act(job: dict, hermes_home: Optional[Path] = None, now: Optional[datetime] = None) -> dict[str, Any]:
    """Pre-fire gate / post-fire accounting. Never raises.

    Returns a dict with ``action``: ``none`` (no ceiling or under ceiling), ``script_skip``
    (script job), ``already_paused`` (idempotent), ``paused`` (paused + alerted), or
    ``alerted`` (alert-only action).
    """
    result: dict[str, Any] = {"action": "none", "used": 0, "ceiling": None}
    try:
        ceiling = resolve_ceiling(job)
        if ceiling is None:
            return result
        if job.get("no_agent"):
            result["action"] = "script_skip"
            return result
        now = now or _utcnow()
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        job_id = str(job.get("id") or "")
        used = window_usage(job_id, now=now, hermes_home=hermes_home)
        result["used"] = used
        result["ceiling"] = ceiling["tokens_per_week"]
        if used < ceiling["tokens_per_week"]:
            return result

        # Idempotence: already paused by this ceiling -> no re-pause, no re-alert.
        if (
            job.get("enabled") is False
            and str(job.get("paused_reason") or "").strip() == PAUSED_REASON
        ):
            result["action"] = "already_paused"
            return result

        marker_path = _alerts_marker_path(hermes_home)
        alert_sent = False
        if not _alert_already_sent(marker_path, job_id, now):
            alert_sent = _send_alert(job, used, ceiling["tokens_per_week"], hermes_home)
            if alert_sent:
                _write_marker(marker_path, job_id, now - timedelta(days=WINDOW_DAYS), now)

        if ceiling["action"] == "pause":
            try:
                from cron.jobs import update_job

                update_job(job_id, {
                    "enabled": False,
                    "state": "paused",
                    "paused_at": now.strftime("%Y-%m-%dT%H:%M:%S"),
                    "paused_reason": PAUSED_REASON,
                })
                result["action"] = "paused"
            except Exception as exc:
                logger.warning("token_ceiling: pause failed for job %s: %s", job.get("id"), exc)
                result["action"] = "alert_only_pause_failed"
        else:
            result["action"] = "alerted"
        result["alert_sent"] = alert_sent
        return result
    except Exception as exc:
        logger.warning("token_ceiling: check_and_act failed for job %s: %s", job.get("id") if isinstance(job, dict) else "?", exc)
        return result
