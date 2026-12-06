"""Alert emission with per-open-event dedup (spec Section 7).

Exactly one consolidated alert per open event and one resumed notice per
open event. The dedup keys live in the unit's state record
(`alerted_event_id` / `resumed_notified_event_id`, compared against
`open_event_id`), so repeated detection passes while the circuit stays open
cannot re-alert.

Delivery: telegram via telegram_notify.py (existing sink, lane + --now from
config); on delivery failure the text is appended to the fallback file
(alerts.log) and an `alert-delivery-failed` event is logged. An alert is
never silently dropped. Structured events (timer_breaker_open /
timer_breaker_resumed) are appended to events.jsonl regardless of sink.
"""

import json
import os
import time

from state import iso
from systemd import default_runner, resume_command, telegram_command

ERROR_LINE_MAX = 200


def _append_jsonl(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, sort_keys=True) + "\n")


def _append_text(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(text.rstrip("\n") + "\n")


def format_trip_alert(unit, rec, settings):
    """Consolidated alert text, one per open event (spec Section 7 shape)."""
    last_error = (rec.get("last_error_line") or "")[:ERROR_LINE_MAX]
    lines = [
        f"TIMER CIRCUIT BREAKER: {unit} paused after repeated failures",
        f"unit:          {unit}",
        f"open_event_id: {rec.get('open_event_id')}",
        f"failures:      {rec.get('failure_count')} in "
        f"{settings.get('window_s')}s window "
        f"(threshold {settings.get('threshold')}/{settings.get('window_s')}s)",
        f"first failure: {iso(rec.get('first_failure_at')) or 'unknown'}"
        + (f" (exit-code {rec.get('last_exit_code')})"
           if rec.get("first_failure_at") else ""),
        f"last failure:  {iso(rec.get('last_failure_at')) or 'unknown'}"
        + (f" (exit-code {rec.get('last_exit_code')})"
           if rec.get("last_failure_at") else ""),
        f"last error:    {last_error or 'n/a'}",
        f"paused at:     {iso(rec.get('tripped_at'))}  "
        f"(systemctl --user stop {unit})",
        f"auto-resume:   {iso(rec.get('resume_at'))}  "
        f"(cooldown {settings.get('cooldown_s')}s)",
        f"retrip_count:  {rec.get('retrip_count', 0)}",
        f"resume now:    {resume_command(unit)}",
    ]
    return "\n".join(lines)


def format_resume_notice(unit, rec, kind, by=None, reason=None, downtime_s=None):
    lines = [
        f"TIMER CIRCUIT BREAKER: {unit} resumed",
        f"unit:          {unit}",
        f"open_event_id: {rec.get('open_event_id')}",
        f"resume_kind:   {kind}",
    ]
    if kind == "manual":
        lines.append(f"acked by:      {by or 'unknown'}"
                     + (f" ({reason})" if reason else ""))
    if downtime_s is not None:
        lines.append(f"downtime:      {int(downtime_s)}s")
    lines.append(f"resumed at:   {iso(rec.get('resumed_at'))}")
    return "\n".join(lines)


class AlertEmitter:
    def __init__(self, alert_cfg, runner=None, now_fn=None):
        self.cfg = alert_cfg or {}
        self.runner = runner or default_runner
        self.now_fn = now_fn or time.time
        self.events_file = self.cfg.get("events_file")
        self.fallback_file = self.cfg.get("fallback_file")

    # -- delivery -----------------------------------------------------------

    def _deliver_text(self, text):
        """Send text per sink config. Returns 'telegram' | 'file' | 'none' | 'failed'."""
        sink = self.cfg.get("sink", "telegram")
        if sink == "none":
            return "none"
        if sink == "file":
            _append_text(self.fallback_file, text)
            return "file"
        cmd = telegram_command(
            self.cfg.get("lane", "homelab"), text,
            force_now=self.cfg.get("force_now", True))
        res = self.runner(cmd)
        if res["rc"] == 0:
            return "telegram"
        # Delivery failed: fallback file + logged event, never silently dropped.
        _append_text(self.fallback_file, text)
        if self.events_file:
            _append_jsonl(self.events_file, {
                "ts": iso(self.now_fn()),
                "event": "alert-delivery-failed",
                "sink": "telegram",
                "rc": res["rc"],
                "stderr": (res.get("stderr") or "")[:300],
            })
        return "failed"

    # -- public API (caller holds the store lock and saves state after) -----

    def emit_trip_alert(self, unit, rec, settings):
        """One consolidated alert per open_event_id. Mutates rec's dedup field."""
        event_id = rec.get("open_event_id")
        if not event_id:
            return {"emitted": False, "reason": "no open_event_id", "delivered": None}
        if rec.get("alerted_event_id") == event_id:
            return {"emitted": True, "deduped": True, "delivered": None}
        text = format_trip_alert(unit, rec, settings)
        delivered = self._deliver_text(text)
        rec["alerted_event_id"] = event_id
        if self.events_file:
            _append_jsonl(self.events_file, {
                "ts": iso(self.now_fn()),
                "event": "timer_breaker_open",
                "unit": unit,
                "scope": settings.get("scope", "user"),
                "open_event_id": event_id,
                "failure_count": rec.get("failure_count"),
                "window_s": settings.get("window_s"),
                "threshold": settings.get("threshold"),
                "first_failure_at": iso(rec.get("first_failure_at")),
                "last_failure_at": iso(rec.get("last_failure_at")),
                "last_exit_code": rec.get("last_exit_code"),
                "last_error_line": (rec.get("last_error_line") or "")[:ERROR_LINE_MAX],
                "retrip_count": rec.get("retrip_count", 0),
                "cooldown_s": settings.get("cooldown_s"),
                "resume_at": iso(rec.get("resume_at")),
                "resume_command": resume_command(unit),
                "delivered_via": delivered,
            })
        return {"emitted": True, "deduped": False, "delivered": delivered}

    def emit_resume_notice(self, unit, rec, kind, by=None, reason=None,
                           downtime_s=None):
        """One resumed notice per open_event_id. Mutates rec's dedup field."""
        event_id = rec.get("open_event_id")
        if rec.get("resumed_notified_event_id") == event_id and event_id:
            return {"emitted": True, "deduped": True, "delivered": None}
        text = format_resume_notice(unit, rec, kind, by=by, reason=reason,
                                    downtime_s=downtime_s)
        delivered = self._deliver_text(text)
        rec["resumed_notified_event_id"] = event_id
        if self.events_file:
            payload = {
                "ts": iso(self.now_fn()),
                "event": "timer_breaker_resumed",
                "unit": unit,
                "open_event_id": event_id,
                "resume_kind": kind,
                "downtime_s": int(downtime_s) if downtime_s is not None else None,
                "delivered_via": delivered,
            }
            if kind == "manual":
                payload["ack_by"] = by
                payload["ack_reason"] = reason
            _append_jsonl(self.events_file, payload)
        return {"emitted": True, "deduped": False, "delivered": delivered}