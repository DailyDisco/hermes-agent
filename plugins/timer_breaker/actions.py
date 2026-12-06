"""State-transition actions: trip (pause), manual ack/resume, cooldown resume.

Every transition runs under the store's flock and re-reads state after
acquiring it, so an `ack` and a cooldown auto-resume cannot race into a
double-resume: the winner flips the unit to ACTIVE, the loser sees ACTIVE
and no-ops (spec Section 6 idempotency requirements).

Timestamps in state are epoch seconds; alert/event text renders RFC3339 UTC.
"""

import os
import time

from alert import AlertEmitter
from state import OPEN_STATES, default_unit_record, iso
from systemd import start_timer, stop_timer, timer_active


def new_open_event_id(unit, now):
    """Dedup key base: unit + trip epoch (spec Section 2)."""
    return f"{unit}-{int(now)}"


def _downtime_s(rec, now):
    tripped_at = rec.get("tripped_at")
    if tripped_at is None:
        return None
    return max(0.0, now - float(tripped_at))


def trip_unit(store, cfg, emitter, unit, *, snapshot, now=None, runner=None,
              alert=True):
    """ACTIVE -> OPEN: stop the timer, record the open event, emit ONE alert.

    `snapshot` supplies the failure-window evidence the detection half
    collected: failure_count, window_s, threshold, first_failure_at,
    last_failure_at, last_exit_code, last_error_line (epoch seconds / scalars).

    If the unit is already OPEN/COOLDOWN this is drift correction: re-stop
    the timer, keep the same open_event_id, emit no new alert.
    Returns a result dict; state is saved before returning.
    """
    now = now if now is not None else time.time()
    settings = _settings(cfg, unit)
    runner = runner or _runner()
    with store.locked():
        data = store.load()
        rec = store.unit(data, unit)
        if rec["state"] in OPEN_STATES:
            stop_timer(runner, unit, settings.get("scope", "user"))
            store.save(data)
            return {"tripped": False, "reason": "already open",
                    "open_event_id": rec["open_event_id"], "state": rec["state"]}
        stop = stop_timer(runner, unit, settings.get("scope", "user"))
        if stop["rc"] != 0:
            return {"tripped": False,
                    "error": f"systemctl stop failed rc={stop['rc']}: "
                             f"{stop['stderr'].strip()[:200]}"}
        # A trip after a previous open/resume cycle is a re-trip (spec Section 2).
        if rec.get("open_event_id"):
            rec["retrip_count"] = int(rec.get("retrip_count") or 0) + 1
        event_id = new_open_event_id(unit, now)
        rec.update({
            "state": "OPEN",
            "open_event_id": event_id,
            "tripped_at": now,
            "resume_at": now + settings["cooldown_s"],
            "failure_count": snapshot.get("failure_count", 0),
            "window_s": snapshot.get("window_s", settings.get("window_s")),
            "threshold": snapshot.get("threshold", settings.get("threshold")),
            "first_failure_at": snapshot.get("first_failure_at"),
            "last_failure_at": snapshot.get("last_failure_at"),
            "last_exit_code": snapshot.get("last_exit_code"),
            "last_error_line": snapshot.get("last_error_line"),
            # fresh alert/notice dedup for the new open event
            "alerted_event_id": None,
            "resumed_notified_event_id": None,
            "resumed_at": None,
            "resume_kind": None,
            "ack_by": None,
            "ack_at": None,
            "ack_reason": None,
        })
        store.save(data)
        result = {"tripped": True, "open_event_id": event_id,
                  "tripped_at": iso(now), "resume_at": iso(rec["resume_at"]),
                  "retrip_count": rec["retrip_count"]}
        if alert and emitter is not None:
            result["alert"] = emitter.emit_trip_alert(unit, rec, settings)
            store.save(data)  # persist the dedup marker
    return result


def pause_unit(store, cfg, emitter, unit, *, now=None, runner=None):
    """Manual pause: same actions as a trip, but no alert (spec Section 6)."""
    return trip_unit(store, cfg, emitter, unit, snapshot={}, now=now,
                     runner=runner, alert=False)


def resume_unit(store, cfg, emitter, unit, *, kind, by=None, reason=None,
                now=None, runner=None):
    """OPEN/COOLDOWN -> ACTIVE: start the timer, clear the ring, ONE notice.

    kind is "manual" (ack, records ack_by/ack_at/ack_reason) or "cooldown".
    On a unit that is not open this is a clear no-op: exit-style message,
    no state change, no systemctl call, no alert (spec Section 6).
    """
    now = now if now is not None else time.time()
    settings = _settings(cfg, unit)
    runner = runner or _runner()
    with store.locked():
        data = store.load()
        rec = data["units"].get(unit) or default_unit_record()
        if rec.get("state") not in OPEN_STATES:
            verb = "ack" if kind == "manual" else "resume"
            return {"resumed": False, "noop": True,
                    "message": f"unit {unit} is not open; nothing to {verb}"}
        event_id = rec.get("open_event_id")
        start = start_timer(runner, unit, settings.get("scope", "user"))
        if start["rc"] != 0 or not timer_active(runner, unit,
                                                settings.get("scope", "user")):
            return {"resumed": False, "noop": False,
                    "message": f"failed to start {unit}.timer "
                               f"(rc={start['rc']}: {start['stderr'].strip()[:200]})"}
        downtime = _downtime_s(rec, now)
        rec.update({
            "state": "ACTIVE",
            "failures": [],  # clear the failure ring (spec Section 2)
            "resumed_at": now,
            "resume_kind": kind,
        })
        if kind == "manual":
            rec["ack_by"] = by or os.environ.get("USER", "unknown")
            rec["ack_at"] = now
            rec["ack_reason"] = reason
        store.save(data)
        result = {"resumed": True, "noop": False, "open_event_id": event_id,
                  "resume_kind": kind, "downtime_s": downtime,
                  "resumed_at": iso(now)}
        if emitter is not None:
            result["notice"] = emitter.emit_resume_notice(
                unit, rec, kind, by=rec.get("ack_by"), reason=reason,
                downtime_s=downtime)
            store.save(data)  # persist the notice dedup marker
    return result


def ack_unit(store, cfg, emitter, unit, *, by=None, reason=None, now=None,
             runner=None):
    """CLI `ack`: manual resume with ack metadata."""
    return resume_unit(store, cfg, emitter, unit, kind="manual", by=by,
                       reason=reason, now=now, runner=runner)


def resume_due_units(store, cfg, emitter, *, now=None, runner=None):
    """Cooldown auto-resume: every OPEN/COOLDOWN unit past its resume_at.

    Runs without intervention (spec Section 2 COOLDOWN -> ACTIVE edge).
    Each unit is resumed through resume_unit, so the flock + state guard
    guarantees one notice per open event even if this runs repeatedly.
    """
    now = now if now is not None else time.time()
    runner = runner or _runner()
    with store.locked():
        data = store.load()
        due = []
        for unit, rec in data["units"].items():
            resume_at = rec.get("resume_at")
            if (rec.get("state") in OPEN_STATES and resume_at is not None
                    and float(resume_at) <= now):
                due.append(unit)
    results = []
    for unit in sorted(due):
        results.append(resume_unit(store, cfg, emitter, unit, kind="cooldown",
                                   now=now, runner=runner))
    return results


def _settings(cfg, unit):
    from config import unit_settings
    return unit_settings(cfg, unit)


def _runner():
    from systemd import default_runner
    return default_runner