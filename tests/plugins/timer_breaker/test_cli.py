"""CLI wiring + resume/ack integration tests: the `scan` subcommand drives
detection end to end, ack on an ACTIVE unit is a clear no-op, and cooldown
auto-resume fires exactly once per open event.
"""

import json

import pytest

import timer_breaker as cli
from actions import ack_unit, resume_due_units
from alert import AlertEmitter
from config import load_config
from state import StateStore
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


def test_cli_scan_end_to_end_trips(tmp_path, monkeypatch):
    cfg_path = write_config(tmp_path)
    monkeypatch.setenv("TIMER_BREAKER_CONFIG", cfg_path)
    monkeypatch.setenv("TIMER_BREAKER_STATE_DIR", str(tmp_path / "state"))
    fs = FakeSystemd(journal={SVC: _five_failures()},
                     timers={UNIT: ("active", "waiting")})
    monkeypatch.setattr(cli, "default_runner", fs)

    rc = cli.main(["scan"])
    assert rc == 0
    assert fs.mutating_calls() == [["systemctl", "--user", "stop", UNIT]]
    rec = json.loads((tmp_path / "state" / "state.json").read_text())["units"][UNIT]
    assert rec["state"] == "OPEN"
    events = [
        json.loads(line)
        for line in (tmp_path / "events.jsonl").read_text().splitlines()
        if line.strip()
    ]
    assert sum(e["event"] == "timer_breaker_open" for e in events) == 1


def test_cli_scan_dry_run_flag(tmp_path, monkeypatch):
    cfg_path = write_config(tmp_path)
    monkeypatch.setenv("TIMER_BREAKER_CONFIG", cfg_path)
    monkeypatch.setenv("TIMER_BREAKER_STATE_DIR", str(tmp_path / "state"))
    fs = FakeSystemd(journal={SVC: _five_failures()},
                     timers={UNIT: ("active", "waiting")})
    monkeypatch.setattr(cli, "default_runner", fs)

    rc = cli.main(["scan", "--dry-run"])
    assert rc == 0
    assert fs.mutating_calls() == []
    assert not (tmp_path / "state" / "state.json").exists()


def test_cli_pause_refuses_unwatched_unit(tmp_path, monkeypatch):
    """Task guardrail: manual pause never acts outside the allowlist."""
    cfg_path = write_config(tmp_path, units=("watched-other.timer",))
    monkeypatch.setenv("TIMER_BREAKER_CONFIG", cfg_path)
    monkeypatch.setenv("TIMER_BREAKER_STATE_DIR", str(tmp_path / "state"))
    fs = FakeSystemd(timers={UNIT: ("active", "waiting")})
    monkeypatch.setattr("systemd.default_runner", fs)

    rc = cli.main(["pause", UNIT])  # tb-test.timer is NOT in [watch]
    assert rc == 2
    assert fs.mutating_calls() == []


def test_cli_pause_trips_watched_unit_without_alert(tmp_path, monkeypatch):
    cfg_path = write_config(tmp_path, units=(UNIT,), sink="file")
    monkeypatch.setenv("TIMER_BREAKER_CONFIG", cfg_path)
    monkeypatch.setenv("TIMER_BREAKER_STATE_DIR", str(tmp_path / "state"))
    fs = FakeSystemd(timers={UNIT: ("active", "waiting")})
    monkeypatch.setattr("systemd.default_runner", fs)

    rc = cli.main(["pause", UNIT])
    assert rc == 0
    assert fs.mutating_calls() == [["systemctl", "--user", "stop", UNIT]]
    rec = read_state(StateStore(tmp_path / "state"))["units"][UNIT]
    assert rec["state"] == "OPEN"
    assert not (tmp_path / "alerts.log").exists()   # manual pause: no alert


def test_ack_on_active_unit_is_clear_noop(tmp_path):
    store = StateStore(tmp_path / "state")
    with store.locked():
        data = store.load()
        data["units"][UNIT] = {"state": "ACTIVE"}
        store.save(data)
    cfg = load_config(write_config(tmp_path))
    fs = FakeSystemd(timers={UNIT: ("active", "waiting")})

    result = ack_unit(store, cfg, make_emitter(tmp_path), UNIT,
                      by="tester", now=BASE_TS, runner=fs)
    assert result["noop"] is True
    assert "not open" in result["message"]
    assert fs.mutating_calls() == []  # no systemctl at all


def test_ack_resumes_paused_unit_and_records_metadata(tmp_path):
    cfg_path = write_config(tmp_path, cooldown_s=1800)
    cfg = load_config(cfg_path)
    store = StateStore(tmp_path / "state")
    with store.locked():
        data = store.load()
        rec = data["units"][UNIT] = {
            "state": "OPEN",
            "open_event_id": f"{UNIT}-100",
            "tripped_at": BASE_TS,
            "resume_at": BASE_TS + 1800,
            "failures": [{"invocation_id": "x", "ts": BASE_TS - 10,
                          "exit_code": 1, "error_line": "boom"}],
        }
        store.save(data)

    fs = FakeSystemd(timers={UNIT: ("inactive", "dead")})
    result = ack_unit(store, cfg, make_emitter(tmp_path), UNIT, by="diego",
                      reason="fixed upstream", now=BASE_TS + 100, runner=fs)
    assert result["resumed"] is True
    assert fs.mutating_calls() == [["systemctl", "--user", "start", UNIT]]

    rec = read_state(store)["units"][UNIT]
    assert rec["state"] == "ACTIVE"
    assert rec["failures"] == []          # ring cleared
    assert rec["ack_by"] == "diego"
    assert rec["ack_reason"] == "fixed upstream"
    assert rec["resume_kind"] == "manual"

    # Second ack: already ACTIVE -> same clear no-op (sibling acceptance case).
    result2 = ack_unit(store, cfg, make_emitter(tmp_path), UNIT,
                       now=BASE_TS + 200, runner=FakeSystemd())
    assert result2["noop"] is True
    assert "not open" in result2["message"]


def test_cooldown_auto_resume_fires_once(tmp_path):
    cfg_path = write_config(tmp_path, cooldown_s=1800)
    cfg = load_config(cfg_path)
    store = StateStore(tmp_path / "state")
    with store.locked():
        data = store.load()
        data["units"][UNIT] = {
            "state": "COOLDOWN",
            "open_event_id": f"{UNIT}-200",
            "tripped_at": BASE_TS,
            "resume_at": BASE_TS + 1800,
            "failures": [{"invocation_id": "x", "ts": BASE_TS - 10,
                          "exit_code": 1, "error_line": "boom"}],
        }
        store.save(data)

    fs = FakeSystemd(timers={UNIT: ("inactive", "dead")})
    emitter = make_emitter(tmp_path)
    results = resume_due_units(store, cfg, emitter, now=BASE_TS + 1801, runner=fs)
    assert len(results) == 1
    assert results[0]["resumed"] is True
    assert fs.mutating_calls() == [["systemctl", "--user", "start", UNIT]]

    # Nothing due afterwards: no double-resume, no second notice.
    results2 = resume_due_units(store, cfg, emitter, now=BASE_TS + 1900, runner=fs)
    assert results2 == []
    events = [
        json.loads(line)
        for line in (tmp_path / "events.jsonl").read_text().splitlines()
        if line.strip()
    ]
    resumes = [e for e in events if e["event"] == "timer_breaker_resumed"]
    assert len(resumes) == 1
    assert resumes[0]["resume_kind"] == "cooldown"


def test_not_due_yet_is_left_alone(tmp_path):
    cfg_path = write_config(tmp_path, cooldown_s=1800)
    cfg = load_config(cfg_path)
    store = StateStore(tmp_path / "state")
    with store.locked():
        data = store.load()
        data["units"][UNIT] = {
            "state": "COOLDOWN",
            "open_event_id": f"{UNIT}-300",
            "tripped_at": BASE_TS,
            "resume_at": BASE_TS + 1800,
            "failures": [],
        }
        store.save(data)
    fs = FakeSystemd(timers={UNIT: ("inactive", "dead")})
    results = resume_due_units(store, cfg, make_emitter(tmp_path),
                               now=BASE_TS + 1799, runner=fs)
    assert results == []
    assert fs.mutating_calls() == []