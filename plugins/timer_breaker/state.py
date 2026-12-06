"""State ring + persistence for the timer circuit breaker (spec Sections 2, 4).

Oneshot model: the on-disk state file is authoritative. The breaker loads it
at the start of every pass, mutates the in-memory copy, and writes it back
atomically (temp file + os.replace) under an flock on <state_dir>/lock so an
overlapping scan pass or a concurrent `ack` cannot interleave writes.

Timestamps are stored as epoch seconds (float); alert/event text renders them
as RFC3339 UTC.
"""

import datetime
import fcntl
import json
import os
import time
from contextlib import contextmanager

STATE_VERSION = 1

OPEN_STATES = ("OPEN", "COOLDOWN")


def default_unit_record():
    return {
        "state": "ACTIVE",
        # journal cursor + dedup (detection half, spec Section 3)
        "cursor": None,
        "seen_invocation_ids": [],
        # failure ring: list of {invocation_id, ts, exit_code, error_line?}
        "failures": [],
        # open-event bookkeeping
        "open_event_id": None,
        "tripped_at": None,
        "resume_at": None,
        "retrip_count": 0,
        "failure_count": 0,
        "window_s": None,
        "threshold": None,
        "first_failure_at": None,
        "last_failure_at": None,
        "last_exit_code": None,
        "last_error_line": None,
        # alert dedup: the open_event_id whose alert/resume notice were emitted
        "alerted_event_id": None,
        "resumed_notified_event_id": None,
        # resume / ack metadata
        "resumed_at": None,
        "resume_kind": None,  # "cooldown" | "manual"
        "ack_by": None,
        "ack_at": None,
        "ack_reason": None,
    }


def iso(epoch_s):
    """Epoch seconds -> RFC3339 UTC (e.g. 2026-12-06T04:10:00Z)."""
    if epoch_s is None:
        return None
    dt = datetime.datetime.fromtimestamp(float(epoch_s), datetime.UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class StateStore:
    def __init__(self, state_dir):
        self.state_dir = os.path.expanduser(state_dir)
        self.state_path = os.path.join(self.state_dir, "state.json")
        self.lock_path = os.path.join(self.state_dir, "lock")
        os.makedirs(self.state_dir, exist_ok=True)

    @contextmanager
    def locked(self):
        """Exclusive flock for the whole read-modify-write cycle."""
        with open(self.lock_path, "a+") as lock_fh:
            fcntl.flock(lock_fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_fh, fcntl.LOCK_UN)

    def load(self):
        """Return the full state dict; a missing or corrupt file starts fresh."""
        if not os.path.isfile(self.state_path):
            return {"version": STATE_VERSION, "units": {}}
        try:
            with open(self.state_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict) or not isinstance(data.get("units"), dict):
                raise ValueError("state.json missing 'units' table")
            data.setdefault("version", STATE_VERSION)
            return data
        except (json.JSONDecodeError, ValueError, OSError):
            # Never crash a pass on a corrupt file: quarantine it and start fresh.
            quarantine = self.state_path + ".corrupt-" + str(int(time.time()))
            try:
                os.replace(self.state_path, quarantine)
            except OSError:
                pass
            return {"version": STATE_VERSION, "units": {}}

    def save(self, data):
        """Atomic write: temp file in the same dir + os.replace."""
        data["version"] = STATE_VERSION
        tmp_path = self.state_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, self.state_path)

    def unit(self, data, unit):
        """Get-or-create a unit record (mutates the in-memory dict only)."""
        record = data["units"].get(unit)
        if record is None:
            record = default_unit_record()
            data["units"][unit] = record
        else:
            # forward-compat: fill keys added after the record was written
            base = default_unit_record()
            for key, value in base.items():
                record.setdefault(key, value)
        return record

    def prune_ring(self, record, window_s, now=None):
        """Drop ring events older than window_s (spec Section 4)."""
        now = now if now is not None else time.time()
        cutoff = now - window_s
        record["failures"] = [
            event for event in record["failures"] if event.get("ts", 0) >= cutoff
        ]
        return record["failures"]