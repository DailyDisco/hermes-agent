"""Persistence + dry-run acceptance tests (task scope): restart from the
state file does not re-open or lose state, and dry-run logs intended actions
without running systemctl or persisting anything.
"""

import json
import logging

import pytest

import detection
from alert import AlertEmitter
from config import load_config
from state import StateStore, default_unit_record
from tests.plugins.timer_breaker.fakes import (
    BASE_TS,
    FakeSystemd,
    failure_run,
    read_state,
    write_config,
)

SVC = "tb-test.service"
UNIT = "tb-test.timer"


def make_emitter(tmp_path):
    return AlertEmitter(
        {
            "sink": "none",
            "events_file": str(tmp_path / "events.jsonl"),
            "fallback_file": str(tmp_path / "alerts.log"),
        }
    )


def _five_failures(step=60, start=BASE_TS):
    return [run for i in range(5) for run in failure_run(SVC, f"inv-{i}", start + i * step)]


@pytest.fixture
def log_lines():
    records = []

    class Collector(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    handler = Collector()
    detection.logger.addHandler(handler)
    yield records
    detection.logger.removeHandler(handler)


def _trip_once(tmp_path, now=BASE_TS + 300):
    """Run one passing scan that trips; return (store, events, log lines fn)."""
    cfg_path = write_config(tmp_path, cooldown_s=1800)
    store = StateStore(tmp_path / "state")
    fs = FakeSystemd(journal={SVC: _five_failures()},
                     timers={UNIT: ("active", "waiting")})
    detection.scan_pass(store, load_config(cfg_path), make_emitter(tmp_path),
                        now=now, runner=fs)
    return store, fs


def test_state_file_records_trip_evidence(tmp_path):
    store, fs = _trip_once(tmp_path)
    assert fs.mutating_calls() == [["systemctl", "--user", "stop", UNIT]]
    data = read_state(store)
    rec = data["units"][UNIT]
    # Task scope: unit, opened_at, failure_count, window, last error recorded.
    assert rec["state"] == "OPEN"
    assert rec["open_event_id"] == f"{UNIT}-{int(BASE_TS + 300)}"
    assert rec["tripped_at"] == BASE_TS + 300
    assert rec["failure_count"] == 5
    assert rec["window_s"] == 600
    assert rec["threshold"] == 5
    assert rec["first_failure_at"] == BASE_TS
    assert rec["last_failure_at"] == BASE_TS + 240
    assert rec["last_exit_code"] == 1
    assert "Traceback" in rec["last_error_line"]
    assert rec["resume_at"] == BASE_TS + 300 + 1800
    assert rec["cursor"]  # journal cursor persisted for the next pass


def test_restart_from_state_file_does_not_reopen_or_lose_state(tmp_path):
    """Oneshot model: a fresh process (fresh StateStore over the same dir)
    reloads ring/cursor/state/open_event_id and must not re-trip or re-alert
    while the circuit stays open."""
    _, fs1 = _trip_once(tmp_path)
    assert len(fs1.mutating_calls()) == 1

    # "Daemon restart": brand-new store instance, same state dir. Timer still
    # stopped; cooldown (1800s) not yet due.
    store2 = StateStore(tmp_path / "state")
    fs2 = FakeSystemd(journal={SVC: _five_failures()},
                      timers={UNIT: ("inactive", "dead")})
    detection.scan_pass(store2, load_config(write_config(tmp_path, cooldown_s=1800)),
                        make_emitter(tmp_path), now=BASE_TS + 310, runner=fs2)

    rec = read_state(store2)["units"][UNIT]
    assert rec["state"] == "OPEN"
    assert rec["open_event_id"] == f"{UNIT}-{int(BASE_TS + 300)}"
    assert len(rec["failures"]) == 5          # ring survived
    assert rec["cursor"]                      # cursor survived
    assert rec["failure_count"] == 5
    assert fs2.mutating_calls() == []         # no second stop
    events = [
        json.loads(line)
        for line in (tmp_path / "events.jsonl").read_text().splitlines()
        if line.strip()
    ]
    assert sum(e["event"] == "timer_breaker_open" for e in events) == 1  # no re-alert


def test_restart_with_timer_restarted_drift_restops(tmp_path, log_lines):
    """Spec Section 2 drift correction: state OPEN but timer active again ->
    re-stop, keep the same open_event_id, no new alert."""
    store1, _ = _trip_once(tmp_path)
    open_event_id = read_state(store1)["units"][UNIT]["open_event_id"]

    store2 = StateStore(tmp_path / "state")
    fs2 = FakeSystemd(journal={}, timers={UNIT: ("active", "waiting")})
    detection.scan_pass(store2, load_config(write_config(tmp_path, cooldown_s=1800)),
                        make_emitter(tmp_path), now=BASE_TS + 310, runner=fs2)

    assert fs2.mutating_calls() == [["systemctl", "--user", "stop", UNIT]]
    rec = read_state(store2)["units"][UNIT]
    assert rec["open_event_id"] == open_event_id  # same open event, not a new one
    assert any("event=drift-correction" in line for line in log_lines)


def test_dry_run_logs_intent_without_systemctl_or_state(tmp_path, log_lines):
    cfg_path = write_config(tmp_path)
    store = StateStore(tmp_path / "state")
    fs = FakeSystemd(journal={SVC: _five_failures()},
                     timers={UNIT: ("active", "waiting")})
    result = detection.scan_pass(store, load_config(cfg_path),
                                 make_emitter(tmp_path), dry_run=True,
                                 now=BASE_TS + 300, runner=fs)

    assert result["trips"] == []
    assert fs.mutating_calls() == []                        # no stop/start run
    assert not (tmp_path / "state" / "state.json").exists()  # nothing persisted
    assert any(c[0] == "journalctl" for c in fs.calls)      # read-only detection ran
    assert any("event=dry-run" in line and "would_action=trip" in line
               for line in log_lines)
    assert not (tmp_path / "events.jsonl").exists()          # no alert side effects


def test_dry_run_drift_restop_is_logged_only(tmp_path, log_lines):
    store = StateStore(tmp_path / "state")
    with store.locked():
        data = store.load()
        rec = default_unit_record()
        rec.update(state="OPEN", open_event_id=f"{UNIT}-1",
                   resume_at=BASE_TS + 99999, tripped_at=BASE_TS)
        data["units"][UNIT] = rec
        store.save(data)

    fs = FakeSystemd(journal={}, timers={UNIT: ("active", "waiting")})
    detection.scan_pass(store, load_config(write_config(tmp_path)),
                        make_emitter(tmp_path), dry_run=True,
                        now=BASE_TS + 10, runner=fs)
    assert fs.mutating_calls() == []
    assert any("drift-re-stop" in line for line in log_lines)