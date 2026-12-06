"""Detection-half unit tests: anchor-only counting, InvocationID dedup,
cursor persistence, cross-check union, allowlist gating, privilege refusal
(spec Sections 3, 4, 8 and the task guardrails).
"""

import json
import logging

import pytest

import detection
import guards
from alert import AlertEmitter
from config import load_config
from state import StateStore, default_unit_record
from tests.plugins.timer_breaker.fakes import (
    BASE_TS,
    FakeSystemd,
    anchor_entry,
    app_stderr_entry,
    failure_run,
    main_exit_entry,
    noise_entry,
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


@pytest.fixture
def log_lines():
    """Capture detection.logger output (structured one-liners)."""
    records = []

    class Collector(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    handler = Collector()
    detection.logger.addHandler(handler)
    yield records
    detection.logger.removeHandler(handler)


# -- parsing (spec 3.1/3.2) --------------------------------------------------


def test_single_failure_run_counts_once():
    entries = failure_run(SVC, "inv-1", BASE_TS + 10)
    events, cursor = detection.parse_journal_entries(
        "\n".join(json.dumps(e) for e in entries), SVC
    )
    assert len(events) == 1
    assert events[0]["invocation_id"] == "inv-1"
    assert events[0]["exit_code"] == 1
    assert "Traceback" in events[0]["error_line"]
    assert cursor  # last processed __CURSOR captured for persistence


def test_sibling_lines_are_never_counted():
    entries = [
        noise_entry(SVC, BASE_TS, f"{SVC}: Consumed 1.193s CPU time."),
        noise_entry(SVC, BASE_TS + 1, f"Failed to start {SVC} - test"),
        main_exit_entry(SVC, BASE_TS + 2),
        anchor_entry(SVC, "inv-1", BASE_TS + 3),
    ]
    events, _ = detection.parse_journal_entries(
        "\n".join(json.dumps(e) for e in entries), SVC
    )
    # Only the canonical anchor line counts as the failure event.
    assert len(events) == 1
    assert events[0]["invocation_id"] == "inv-1"


def test_app_stderr_without_invocation_id_still_captured_as_error_line():
    entries = [
        app_stderr_entry(SVC, "inv-1", BASE_TS, "FileNotFoundError: src/views/company.js"),
        anchor_entry(SVC, "inv-1", BASE_TS + 1),
    ]
    events, _ = detection.parse_journal_entries(
        "\n".join(json.dumps(e) for e in entries), SVC
    )
    assert len(events) == 1
    assert events[0]["error_line"] == "FileNotFoundError: src/views/company.js"


# -- scan_pass window behaviour (spec Section 4) ------------------------------


def _five_failures(step=60, start=BASE_TS):
    return [run for i in range(5) for run in failure_run(SVC, f"inv-{i}", start + i * step)]


def test_exactly_five_trips_four_do_not(tmp_path, log_lines):
    cfg_path = write_config(tmp_path)  # defaults: threshold 5 / window 600
    store = StateStore(tmp_path / "state")
    cfg = load_config(cfg_path)

    # Four failures: below threshold, no systemctl mutation.
    four = [run for i in range(4) for run in failure_run(SVC, f"inv-{i}", BASE_TS + 60 * i)]
    fs = FakeSystemd(journal={SVC: four},
                     timers={UNIT: ("active", "waiting")})
    result = detection.scan_pass(store, cfg, make_emitter(tmp_path),
                                 now=BASE_TS + 300, runner=fs)
    assert result["trips"] == []
    assert fs.mutating_calls() == []
    data = read_state(store)
    assert data["units"][UNIT]["state"] == "ACTIVE"
    assert len(data["units"][UNIT]["failures"]) == 4

    # Fifth failure arrives: exactly-at-threshold trips.
    fs2 = FakeSystemd(journal={SVC: _five_failures()},
                      timers={UNIT: ("active", "waiting")})
    result2 = detection.scan_pass(store, cfg, make_emitter(tmp_path),
                                  now=BASE_TS + 300, runner=fs2)
    assert len(result2["trips"]) == 1
    assert result2["trips"][0]["tripped"] is True
    assert fs2.mutating_calls() == [["systemctl", "--user", "stop", UNIT]]
    data = read_state(store)
    rec = data["units"][UNIT]
    assert rec["state"] == "OPEN"
    assert rec["failure_count"] == 5
    assert rec["window_s"] == 600
    assert rec["open_event_id"] == f"{UNIT}-{int(BASE_TS + 300)}"
    # Structured logging: exactly one transition line, no per-failure spam.
    trip_lines = [l for l in log_lines if "event=trip " in l]
    assert len(trip_lines) == 1
    added_lines = [l for l in log_lines if "event=failures-added" in l]
    assert all("unit=" in l for l in added_lines)  # aggregate lines, not per-failure


def test_window_rollover_drops_old_failures(tmp_path):
    # 5 failures spaced 300s apart (span 1200s), window 600s: at `now` only
    # the last 3 are in-window -> no trip and the ring is pruned to 3.
    cfg_path = write_config(tmp_path, window_s=600)
    store = StateStore(tmp_path / "state")
    fs = FakeSystemd(journal={SVC: _five_failures(step=300)},
                     timers={UNIT: ("active", "waiting")})
    detection.scan_pass(store, load_config(cfg_path), make_emitter(tmp_path),
                        now=BASE_TS + 1200, runner=fs)
    data = read_state(store)
    rec = data["units"][UNIT]
    assert len(rec["failures"]) == 3
    assert rec["state"] == "ACTIVE"
    assert fs.mutating_calls() == []


def test_restart_does_not_recount_same_journal(tmp_path):
    """Cursor + InvocationID dedup: a second pass over the same journal
    (as a restarted breaker with a stale cursor would see) adds nothing."""
    cfg_path = write_config(tmp_path, threshold=99)  # never trips
    store = StateStore(tmp_path / "state")
    cfg = load_config(cfg_path)
    fs = FakeSystemd(journal={SVC: _five_failures()},
                     timers={UNIT: ("active", "waiting")})
    detection.scan_pass(store, cfg, make_emitter(tmp_path),
                        now=BASE_TS + 300, runner=fs)
    first = read_state(store)["units"][UNIT]
    assert len(first["failures"]) == 5
    assert first["cursor"]

    # Second pass: fake returns ALL entries again (hostile cursor loss).
    detection.scan_pass(store, cfg, make_emitter(tmp_path),
                        now=BASE_TS + 330, runner=fs)
    second = read_state(store)["units"][UNIT]
    assert len(second["failures"]) == 5  # deduped, not 10


def test_cross_check_union_counts_unanchored_failure(tmp_path, log_lines):
    """Spec 3.3: Result=failed + unseen InvocationID + live journal -> one
    synthetic event and a detection-discrepancy line, never silent."""
    cfg_path = write_config(tmp_path, threshold=99)
    store = StateStore(tmp_path / "state")
    # Journal is active (a start line) but the anchor line was lost to rotation.
    fs = FakeSystemd(
        journal={SVC: [noise_entry(SVC, BASE_TS, f"Starting {SVC} - test")]},
        timers={UNIT: ("active", "waiting")},
        services={SVC: {"InvocationID": "aaa111", "Result": "failed"}},
    )
    detection.scan_pass(store, load_config(cfg_path), make_emitter(tmp_path),
                        now=BASE_TS + 10, runner=fs)
    data = read_state(store)
    rec = data["units"][UNIT]
    assert len(rec["failures"]) == 1
    assert rec["failures"][0]["invocation_id"] == "aaa111"
    assert any("event=detection-discrepancy" in l for l in log_lines)


def test_cross_check_ignores_stale_failed_state_without_journal_activity(tmp_path):
    """A stale Result=failed (unit failed days ago, journal quiet this
    window) must NOT be counted."""
    cfg_path = write_config(tmp_path, threshold=99)
    store = StateStore(tmp_path / "state")
    fs = FakeSystemd(
        journal={SVC: []},  # no journal activity at all
        timers={UNIT: ("active", "waiting")},
        services={SVC: {"InvocationID": "stale1", "Result": "failed"}},
    )
    detection.scan_pass(store, load_config(cfg_path), make_emitter(tmp_path),
                        now=BASE_TS + 10, runner=fs)
    data = read_state(store)
    assert data["units"][UNIT]["failures"] == []


# -- guardrails (task scope) ---------------------------------------------------


def test_only_allowlisted_units_are_scanned(tmp_path):
    cfg_path = write_config(tmp_path, units=(UNIT, "hermes-timer-breaker.timer"))
    store = StateStore(tmp_path / "state")
    journal = {
        SVC: _five_failures(),
        "hermes-timer-breaker.service": _five_failures(),
        "other.service": _five_failures(),
    }
    fs = FakeSystemd(journal=journal,
                     timers={UNIT: ("active", "waiting"),
                             "hermes-timer-breaker.timer": ("active", "waiting")})
    detection.scan_pass(store, load_config(cfg_path), make_emitter(tmp_path),
                        now=BASE_TS + 300, runner=fs)
    queried = {c[c.index("-u") + 1] for c in fs.calls if c[0] == "journalctl"}
    assert queried == {SVC}  # [ignore] unit and unknown units never scanned
    data = read_state(store)
    assert set(data["units"]) == {UNIT}


def test_refuses_without_root_or_user_bus(monkeypatch, tmp_path):
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setattr("os.geteuid", lambda: 1000)

    error = guards.privileges_error("user")
    assert error and "refusing to run" in error
    error_system = guards.privileges_error("system")
    assert "root" in error_system

    cfg_path = write_config(tmp_path)
    store = StateStore(tmp_path / "state")
    fs = FakeSystemd(journal={SVC: _five_failures()})
    result = detection.scan_pass(store, load_config(cfg_path),
                                 make_emitter(tmp_path), runner=fs)
    assert result["refused"]
    assert fs.calls == []  # refused before touching journal or systemctl


def test_service_unit_name_mapping():
    assert detection.service_unit_for("hermes-client-sla.timer") == "hermes-client-sla.service"
    assert detection.service_unit_for("a.service") == "a.service"
    assert detection.service_unit_for("plain") == "plain.service"


def test_build_scan_command_shapes():
    cmd = detection.build_scan_command("a.service", "user", cursor="s=xyz")
    assert cmd[:4] == ["journalctl", "--user", "-u", "a.service"]
    assert "--after-cursor" in cmd and "s=xyz" in cmd
    cmd2 = detection.build_scan_command("a.service", "system", since="2026-12-06 04:00:00")
    assert "--system" in cmd2 and "--since" in cmd2