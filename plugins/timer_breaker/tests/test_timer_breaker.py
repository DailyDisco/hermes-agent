#!/usr/bin/env python3
"""Acceptance tests for the alert-dedup + ack + cooldown-resume half.

Covers (task t_329e58fa acceptance):
  - one consolidated alert per open event (dedup key unit + open_event_id)
  - ack resumes, clears the failure ring, records who/when/reason
  - cooldown auto-resume works without intervention, one notice
  - second ack on an already-running timer is a no-op with a clear message
  - ack and cooldown cannot race into a double-resume (flock + state guard)
  - alert text carries unit, count, window, first/last ts, last error, resume cmd
  - delivery failure falls back to alerts.log + alert-delivery-failed event
  - state survives a breaker restart; corrupt state is quarantined, not fatal

Run: python3 -m unittest discover -s plugins/timer_breaker/tests -v
No real systemctl or telegram is ever invoked (FakeSystemd runner).
"""

import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout

PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PLUGIN_DIR)

import actions
import alert as alert_mod
from config import Config
from state import StateStore, iso

UNIT = "hermes-client-sla.timer"
T0 = 1796530000.0  # fixed trip time


class FakeSystemd:
    """Injectable runner: fakes systemctl --user and telegram_notify.py."""

    def __init__(self, telegram_rc=0):
        self.calls = []
        self.timer_states = {}
        self.telegram_messages = []
        self.telegram_rc = telegram_rc

    def __call__(self, cmd, timeout=30):
        cmd = list(cmd)
        self.calls.append(cmd)
        joined = " ".join(cmd)
        if "telegram_notify.py" in joined:
            self.telegram_messages.append(cmd[-1])
            if self.telegram_rc == 0:
                return {"rc": 0, "stdout": "sent", "stderr": ""}
            return {"rc": self.telegram_rc, "stdout": "", "stderr": "boom"}
        if cmd[0] == "systemctl":
            action = cmd[2]
            unit = cmd[3]
            if action in ("stop", "start"):
                self.timer_states[unit] = ("inactive" if action == "stop"
                                           else "active")
                return {"rc": 0, "stdout": "", "stderr": ""}
            if action == "show":
                state = self.timer_states.get(unit, "active")
                sub = "dead" if state == "inactive" else "waiting"
                return {"rc": 0,
                        "stdout": f"ActiveState={state}\nSubState={sub}\n",
                        "stderr": ""}
        return {"rc": 0, "stdout": "", "stderr": ""}

    def count(self, action, unit=None):
        n = 0
        for cmd in self.calls:
            if cmd[0] == "systemctl" and cmd[2] == action:
                if unit is None or cmd[3] == unit:
                    n += 1
        return n


def make_env(tmp, telegram_rc=0, runner=None):
    """(cfg, store, emitter, runner, alert_cfg) wired to a temp state dir."""
    store = StateStore(tmp)
    cfg = Config()  # pure defaults: 5/600/1800, sink telegram
    alert_cfg = {
        "sink": "telegram",
        "lane": "homelab",
        "force_now": True,
        "fallback_file": os.path.join(tmp, "alerts.log"),
        "events_file": os.path.join(tmp, "events.jsonl"),
    }
    runner = runner if runner is not None else FakeSystemd(telegram_rc=telegram_rc)
    emitter = alert_mod.AlertEmitter(alert_cfg, runner=runner,
                                     now_fn=lambda: T0 + 60)
    return cfg, store, emitter, runner, alert_cfg


SNAPSHOT = {
    "failure_count": 5,
    "window_s": 600,
    "threshold": 5,
    "first_failure_at": T0 - 300,
    "last_failure_at": T0 - 10,
    "last_exit_code": 1,
    "last_error_line": "FileNotFoundError: src/views/company.js missing",
}


def read_jsonl(path):
    if not os.path.isfile(path):
        return []
    with open(path, "r", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


class TripAlertTests(unittest.TestCase):
    def test_trip_stops_timer_and_emits_one_complete_alert(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, store, emitter, runner, _ = make_env(tmp)
            result = actions.trip_unit(store, cfg, emitter, UNIT,
                                       snapshot=SNAPSHOT, now=T0, runner=runner)
            self.assertTrue(result["tripped"])
            # pause mechanics: systemctl --user stop, service never touched
            self.assertEqual(runner.count("stop", UNIT), 1)
            self.assertFalse([c for c in runner.calls
                              if c[0] == "systemctl" and "reset-failed" in c])
            # state recorded
            with store.locked():
                rec = store.load()["units"][UNIT]
            self.assertEqual(rec["state"], "OPEN")
            self.assertEqual(rec["open_event_id"], f"{UNIT}-{int(T0)}")
            self.assertAlmostEqual(rec["resume_at"], T0 + cfg.defaults["cooldown_s"])
            # exactly one telegram alert
            self.assertEqual(len(runner.telegram_messages), 1)
            text = runner.telegram_messages[0]
            # alert shape (spec Section 7): every required field present
            for fragment in (
                f"unit:          {UNIT}",
                f"open_event_id: {UNIT}-{int(T0)}",
                "failures:      5 in 600s window (threshold 5/600s)",
                f"first failure: {iso(T0 - 300)}",
                f"last failure:  {iso(T0 - 10)}",
                "last error:    FileNotFoundError: src/views/company.js missing",
                "auto-resume:", "(cooldown 1800s)",
                f"resume now:    /home/day/.hermes/automation-venv/bin/python "
                f"/home/day/.hermes/scripts/timer_breaker.py ack {UNIT}",
            ):
                self.assertIn(fragment, text)

    def test_repeated_detection_passes_do_not_realert(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, store, emitter, runner, _ = make_env(tmp)
            actions.trip_unit(store, cfg, emitter, UNIT, snapshot=SNAPSHOT,
                              now=T0, runner=runner)
            # trip_unit emitted the one alert for this open event
            self.assertEqual(len(runner.telegram_messages), 1)
            # simulate more scan passes re-emitting for the same open event
            with store.locked():
                data = store.load()
                rec = data["units"][UNIT]
                settings = cfg.defaults
                first = emitter.emit_trip_alert(UNIT, rec, settings)
                second = emitter.emit_trip_alert(UNIT, rec, settings)
                store.save(data)
            self.assertTrue(first["deduped"])
            self.assertTrue(second["deduped"])
            self.assertEqual(len(runner.telegram_messages), 1)
            # a re-trip (new open_event_id) clears the marker and alerts again
            rec["open_event_id"] = f"{UNIT}-{int(T0) + 999}"
            rec["alerted_event_id"] = None
            third = emitter.emit_trip_alert(UNIT, rec, settings)
            self.assertFalse(third["deduped"])
            self.assertEqual(len(runner.telegram_messages), 2)

    def test_retrip_after_resume_creates_new_event_id_and_new_alert(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, store, emitter, runner, _ = make_env(tmp)
            first = actions.trip_unit(store, cfg, emitter, UNIT,
                                      snapshot=SNAPSHOT, now=T0, runner=runner)
            actions.resume_unit(store, cfg, emitter, UNIT, kind="manual",
                                now=T0 + 100, runner=runner)
            second = actions.trip_unit(store, cfg, emitter, UNIT,
                                       snapshot=SNAPSHOT, now=T0 + 200,
                                       runner=runner)
            self.assertNotEqual(first["open_event_id"], second["open_event_id"])
            self.assertEqual(second["retrip_count"], 1)
            # 1 trip alert + 1 resumed notice + 1 new trip alert
            self.assertEqual(len(runner.telegram_messages), 3)
            self.assertIn("resumed", runner.telegram_messages[1])


class AckTests(unittest.TestCase):
    def _open_unit(self, tmp, runner):
        cfg, store, emitter, _, _ = make_env(tmp, runner=runner)
        actions.trip_unit(store, cfg, emitter, UNIT, snapshot=SNAPSHOT,
                          now=T0, runner=runner)
        return cfg, store, emitter

    def test_ack_resumes_clears_state_and_records_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = FakeSystemd()
            cfg, store, emitter = self._open_unit(tmp, runner)
            result = actions.ack_unit(store, cfg, emitter, UNIT,
                                      by="diego", reason="fixed upstream",
                                      now=T0 + 500, runner=runner)
            self.assertTrue(result["resumed"])
            self.assertEqual(runner.timer_states.get(UNIT), "active")
            self.assertEqual(runner.count("start", UNIT), 1)
            with store.locked():
                rec = store.load()["units"][UNIT]
            self.assertEqual(rec["state"], "ACTIVE")
            self.assertEqual(rec["failures"], [])  # ring cleared
            self.assertEqual(rec["resume_kind"], "manual")
            self.assertEqual(rec["ack_by"], "diego")
            self.assertEqual(rec["ack_at"], T0 + 500)
            self.assertEqual(rec["ack_reason"], "fixed upstream")
            # exactly one resumed notice
            notices = [m for m in runner.telegram_messages if "resumed" in m]
            self.assertEqual(len(notices), 1)
            self.assertIn("acked by:      diego (fixed upstream)", notices[0])
            # events.jsonl: open + resumed with ack metadata
            events = read_jsonl(os.path.join(tmp, "events.jsonl"))
            kinds = [e["event"] for e in events]
            self.assertEqual(kinds, ["timer_breaker_open", "timer_breaker_resumed"])
            resumed_evt = events[1]
            self.assertEqual(resumed_evt["resume_kind"], "manual")
            self.assertEqual(resumed_evt["ack_by"], "diego")
            self.assertEqual(resumed_evt["ack_reason"], "fixed upstream")

    def test_second_ack_on_running_timer_is_noop_with_clear_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = FakeSystemd()
            cfg, store, emitter = self._open_unit(tmp, runner)
            actions.ack_unit(store, cfg, emitter, UNIT, now=T0 + 500,
                             runner=runner)
            messages_before = len(runner.telegram_messages)
            starts_before = runner.count("start", UNIT)
            result = actions.ack_unit(store, cfg, emitter, UNIT,
                                      now=T0 + 600, runner=runner)
            self.assertFalse(result["resumed"])
            self.assertTrue(result["noop"])
            self.assertEqual(result["message"],
                             f"unit {UNIT} is not open; nothing to ack")
            # no state change, no systemctl, no alert
            self.assertEqual(runner.count("start", UNIT), starts_before)
            self.assertEqual(len(runner.telegram_messages), messages_before)
            with store.locked():
                rec = store.load()["units"][UNIT]
            self.assertEqual(rec["state"], "ACTIVE")

    def test_ack_and_cooldown_cannot_race_into_double_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = FakeSystemd()
            cfg, store, emitter = self._open_unit(tmp, runner)
            results = {}

            def do_ack():
                results["ack"] = actions.ack_unit(
                    store, cfg, emitter, UNIT, now=T0 + 500, runner=runner)

            def do_cooldown():
                results["cooldown"] = actions.resume_due_units(
                    store, cfg, emitter, now=T0 + 99999, runner=runner)

            threads = [threading.Thread(target=do_ack),
                       threading.Thread(target=do_cooldown)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)
            resumed_count = sum(
                1 for r in [results.get("ack")]
                if r and r.get("resumed"))
            resumed_count += sum(
                1 for r in results.get("cooldown", []) if r.get("resumed"))
            self.assertEqual(resumed_count, 1)  # exactly one winner
            notices = [m for m in runner.telegram_messages if "resumed" in m]
            self.assertEqual(len(notices), 1)  # one notice per open event
            self.assertEqual(runner.count("start", UNIT), 1)
            with store.locked():
                rec = store.load()["units"][UNIT]
            self.assertEqual(rec["state"], "ACTIVE")


class CooldownResumeTests(unittest.TestCase):
    def test_cooldown_resume_without_intervention(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, store, emitter, runner, _ = make_env(tmp)
            actions.trip_unit(store, cfg, emitter, UNIT, snapshot=SNAPSHOT,
                              now=T0, runner=runner)
            # not yet due: nothing happens
            self.assertEqual(
                actions.resume_due_units(store, cfg, emitter,
                                         now=T0 + 1799, runner=runner), [])
            self.assertEqual(runner.timer_states.get(UNIT), "inactive")
            # past resume_at: auto-resume fires
            results = actions.resume_due_units(store, cfg, emitter,
                                               now=T0 + 1801, runner=runner)
            self.assertEqual(len(results), 1)
            self.assertTrue(results[0]["resumed"])
            self.assertEqual(results[0]["resume_kind"], "cooldown")
            self.assertEqual(runner.timer_states.get(UNIT), "active")
            with store.locked():
                rec = store.load()["units"][UNIT]
            self.assertEqual(rec["state"], "ACTIVE")
            self.assertEqual(rec["failures"], [])
            self.assertEqual(rec["resume_kind"], "cooldown")
            self.assertIsNone(rec["ack_by"])  # no ack metadata for cooldown
            # a second pass finds nothing due (notice dedup + state guard)
            self.assertEqual(
                actions.resume_due_units(store, cfg, emitter,
                                         now=T0 + 5000, runner=runner), [])
            notices = [m for m in runner.telegram_messages if "resumed" in m]
            self.assertEqual(len(notices), 1)
            self.assertIn("resume_kind:   cooldown", notices[0])


class DeliveryFailureTests(unittest.TestCase):
    def test_telegram_failure_falls_back_to_alerts_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, store, emitter, runner, _ = make_env(
                tmp, telegram_rc=1)
            actions.trip_unit(store, cfg, emitter, UNIT, snapshot=SNAPSHOT,
                              now=T0, runner=runner)
            fallback = os.path.join(tmp, "alerts.log")
            self.assertTrue(os.path.isfile(fallback))
            with open(fallback, "r", encoding="utf-8") as fh:
                content = fh.read()
            self.assertIn(f"unit:          {UNIT}", content)
            self.assertIn("resume now:", content)
            events = read_jsonl(os.path.join(tmp, "events.jsonl"))
            kinds = [e["event"] for e in events]
            self.assertIn("alert-delivery-failed", kinds)
            self.assertIn("timer_breaker_open", kinds)
            # still deduped: a repeated pass does not retry forever
            with store.locked():
                rec = store.load()["units"][UNIT]
            self.assertEqual(rec["alerted_event_id"], rec["open_event_id"])

    def test_file_sink_writes_without_telegram(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, store, emitter, runner, _ = make_env(tmp)
            emitter.cfg["sink"] = "file"
            actions.trip_unit(store, cfg, emitter, UNIT, snapshot=SNAPSHOT,
                              now=T0, runner=runner)
            self.assertEqual(runner.telegram_messages, [])
            self.assertTrue(os.path.isfile(os.path.join(tmp, "alerts.log")))


class StatePersistenceTests(unittest.TestCase):
    def test_state_survives_breaker_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, store, emitter, runner, _ = make_env(tmp)
            trip = actions.trip_unit(store, cfg, emitter, UNIT,
                                     snapshot=SNAPSHOT, now=T0, runner=runner)
            # brand-new store instance = fresh oneshot process
            store2 = StateStore(tmp)
            with store2.locked():
                data = store2.load()
            rec = data["units"][UNIT]
            self.assertEqual(rec["open_event_id"], trip["open_event_id"])
            self.assertEqual(rec["state"], "OPEN")
            self.assertEqual(rec["alerted_event_id"], rec["open_event_id"])
            self.assertAlmostEqual(rec["resume_at"],
                                   T0 + cfg.defaults["cooldown_s"])

    def test_corrupt_state_is_quarantined_not_fatal(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(tmp)
            with open(store.state_path, "w", encoding="utf-8") as fh:
                fh.write("{not json")
            with store.locked():
                data = store.load()
            self.assertEqual(data["units"], {})
            quarantined = [f for f in os.listdir(tmp)
                           if f.startswith("state.json.corrupt-")]
            self.assertEqual(len(quarantined), 1)


class CliTests(unittest.TestCase):
    def _cli_env(self, tmp):
        config_path = os.path.join(tmp, "timer-breaker.toml")
        with open(config_path, "w", encoding="utf-8") as fh:
            fh.write(
                "[alert]\n"
                'sink = "file"\n'
                f'fallback_file = "{os.path.join(tmp, "alerts.log")}"\n'
                f'events_file = "{os.path.join(tmp, "events.jsonl")}"\n')
        os.environ["TIMER_BREAKER_STATE_DIR"] = tmp
        os.environ["TIMER_BREAKER_CONFIG"] = config_path
        return config_path

    def test_cli_ack_on_untracked_unit_is_noop_exit0(self):
        import timer_breaker
        with tempfile.TemporaryDirectory() as tmp:
            self._cli_env(tmp)
            out = io.StringIO()
            with redirect_stdout(out):
                rc = timer_breaker.main(["ack", UNIT])
            self.assertEqual(rc, 0)
            self.assertIn(f"unit {UNIT} is not open; nothing to ack",
                          out.getvalue())
            # no state written for the untracked unit
            store = StateStore(tmp)
            with store.locked():
                data = store.load()
            self.assertNotIn(UNIT, data["units"])

    def test_cli_status_reports_open_unit_with_resume_command(self):
        import timer_breaker
        with tempfile.TemporaryDirectory() as tmp:
            self._cli_env(tmp)
            # seed an OPEN record through the library with a fake runner
            store = StateStore(tmp)
            from config import load_config
            cfg = load_config(os.environ["TIMER_BREAKER_CONFIG"])
            runner = FakeSystemd()
            alert_cfg = {"sink": "file",
                         "fallback_file": os.path.join(tmp, "alerts.log"),
                         "events_file": os.path.join(tmp, "events.jsonl")}
            emitter = alert_mod.AlertEmitter(alert_cfg, runner=runner)
            actions.trip_unit(store, cfg, emitter, UNIT, snapshot=SNAPSHOT,
                              now=T0, runner=runner)
            out = io.StringIO()
            with redirect_stdout(out):
                rc = timer_breaker.main(["status", UNIT])
            self.assertEqual(rc, 0)
            text = out.getvalue()
            self.assertIn("state=OPEN", text)
            self.assertIn(f"open_event_id={UNIT}-{int(T0)}", text)
            self.assertIn(f"ack {UNIT}", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)