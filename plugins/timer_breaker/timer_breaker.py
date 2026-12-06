#!/usr/bin/env python3
"""timer_breaker.py — systemd timer circuit breaker CLI (spec Sections 6, 11).

Subcommands:
  scan                 one detection + trip/resume pass (hermes-timer-breaker.timer)
  ack <unit>           manual resume; records ack_by/ack_at/ack_reason
  resume <unit>        manual resume without ack metadata
  pause <unit>         manual pause (trip actions, no alert)
  status [<unit>]      show state, ring, open_event_id, resume_at, retrip_count

The `scan` pass delegates failure detection to detection.scan_pass (the
detection half of the breaker) and then runs cooldown auto-resume for any
unit whose resume_at has passed. ack/resume/pause act immediately.

Exit codes: 0 = success or documented no-op; 2 = usage; 1 = hard error.
"""

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from actions import (
    ack_unit, pause_unit, resume_due_units, resume_unit,
)
from alert import AlertEmitter
from config import load_config, unit_settings
from state import StateStore, iso
from systemd import default_runner

DEFAULT_STATE_DIR = os.environ.get(
    "TIMER_BREAKER_STATE_DIR", "~/.hermes/state/timer-breaker")


def build_context():
    cfg = load_config()
    state_dir = os.environ.get("TIMER_BREAKER_STATE_DIR", DEFAULT_STATE_DIR)
    store = StateStore(state_dir)
    alert_cfg = dict(cfg.alert)
    for key in ("fallback_file", "events_file"):
        if alert_cfg.get(key) and "~" in str(alert_cfg[key]):
            alert_cfg[key] = os.path.expanduser(alert_cfg[key])
        elif not alert_cfg.get(key):
            alert_cfg[key] = os.path.join(store.state_dir,
                                          "alerts.log" if key == "fallback_file"
                                          else "events.jsonl")
    emitter = AlertEmitter(alert_cfg)
    return cfg, store, emitter


def cmd_scan(args):
    cfg, store, emitter = build_context()
    for warning in cfg.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    runner = default_runner
    now = time.time()

    # Detection + tripping (detection half of the breaker).
    try:
        import detection
    except ImportError:
        detection = None
    if detection is not None and hasattr(detection, "scan_pass"):
        detection.scan_pass(store, cfg, emitter, dry_run=args.dry_run,
                            now=now, runner=runner)
    elif not args.dry_run:
        print("scan: detection module unavailable; only cooldown resume ran")

    # Cooldown auto-resume for units already paused (this task's half).
    resumed = resume_due_units(store, cfg, emitter, now=now, runner=runner)
    for result in resumed:
        if result.get("resumed"):
            print(f"resumed {result.get('open_event_id')} "
                  f"(cooldown, downtime {int(result.get('downtime_s') or 0)}s)")
        elif not result.get("noop"):
            print(f"resume failed: {result.get('message')}", file=sys.stderr)
    return 0


def _print_ack_result(result, unit):
    if result.get("noop"):
        # Spec Section 6: clear no-op message, exit 0.
        print(result.get("message", f"unit {unit} is not open; nothing to ack"))
        return 0
    if result.get("resumed"):
        print(f"acknowledged {unit}: timer resumed, failure ring cleared "
              f"(open_event_id={result.get('open_event_id')}, "
              f"acked by {result.get('ack_by', 'n/a')})")
        return 0
    print(f"ack failed: {result.get('message')}", file=sys.stderr)
    return 1


def cmd_ack(args):
    cfg, store, emitter = build_context()
    result = ack_unit(store, cfg, emitter, args.unit, by=args.by,
                      reason=args.reason)
    if result.get("resumed"):
        result["ack_by"] = args.by or os.environ.get("USER", "unknown")
    return _print_ack_result(result, args.unit)


def cmd_resume(args):
    cfg, store, emitter = build_context()
    result = resume_unit(store, cfg, emitter, args.unit, kind="manual")
    if result.get("resumed"):
        print(f"resumed {args.unit} (open_event_id={result.get('open_event_id')})")
        return 0
    if result.get("noop"):
        print(result.get("message"))
        return 0
    print(f"resume failed: {result.get('message')}", file=sys.stderr)
    return 1


def cmd_pause(args):
    cfg, store, emitter = build_context()
    # Task guardrail: a manual pause must never act on a unit outside the
    # configured allowlist, and must refuse clearly when systemctl is
    # unreachable for the unit's scope.
    from config import unit_settings
    from guards import is_watched, privileges_error
    if not is_watched(cfg, args.unit):
        print(f"refusing: unit {args.unit} is not in the configured allowlist "
              "([watch].units minus [ignore].units)", file=sys.stderr)
        return 2
    refusal = privileges_error(unit_settings(cfg, args.unit).get("scope", "user"))
    if refusal:
        print(refusal, file=sys.stderr)
        return 2
    result = pause_unit(store, cfg, emitter, args.unit)
    if result.get("tripped"):
        print(f"paused {args.unit} (open_event_id={result.get('open_event_id')}, "
              f"auto-resume {result.get('resume_at')})")
        return 0
    if result.get("reason") == "already open":
        print(f"unit {args.unit} is already open "
              f"(open_event_id={result.get('open_event_id')}); nothing to do")
        return 0
    print(f"pause failed: {result.get('error')}", file=sys.stderr)
    return 1


def cmd_status(args):
    cfg, store, _emitter = build_context()
    with store.locked():
        data = store.load()
    units = [args.unit] if args.unit else sorted(data["units"].keys())
    if not units:
        print("no units tracked yet")
        return 0
    for unit in units:
        rec = data["units"].get(unit)
        if rec is None:
            print(f"{unit}: not tracked")
            continue
        settings = unit_settings(cfg, unit)
        print(f"{unit}: state={rec.get('state')} "
              f"open_event_id={rec.get('open_event_id')} "
              f"tripped_at={iso(rec.get('tripped_at'))} "
              f"resume_at={iso(rec.get('resume_at'))} "
              f"retrip_count={rec.get('retrip_count', 0)} "
              f"failures_in_ring={len(rec.get('failures', []))} "
              f"threshold={settings.get('threshold')}/{settings.get('window_s')}s")
        if rec.get("state") in ("OPEN", "COOLDOWN"):
            print(f"  last_error: {(rec.get('last_error_line') or 'n/a')[:200]}")
            print(f"  resume now: {resume_cmd(unit)}")
        if rec.get("ack_at"):
            print(f"  acked by {rec.get('ack_by')} at {iso(rec.get('ack_at'))}"
                  + (f" reason={rec.get('ack_reason')}"
                     if rec.get("ack_reason") else ""))
    if args.json:
        print(json.dumps(data, indent=2, sort_keys=True))
    return 0


def resume_cmd(unit):
    from systemd import resume_command
    return resume_command(unit)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="timer_breaker.py",
        description="systemd timer circuit breaker (see "
                    "docs/design/timer-circuit-breaker.md)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser("scan", help="one detection + cooldown-resume pass")
    p_scan.add_argument("--dry-run", action="store_true",
                        help="log intended actions without running systemctl")
    p_scan.set_defaults(func=cmd_scan)

    p_ack = sub.add_parser("ack", help="manual resume of a paused unit")
    p_ack.add_argument("unit", help="timer unit name, e.g. hermes-client-sla.timer")
    p_ack.add_argument("--by", default=None, help="who acked (default $USER)")
    p_ack.add_argument("--reason", default=None, help="free text stored in state")
    p_ack.set_defaults(func=cmd_ack)

    p_resume = sub.add_parser("resume", help="manual resume without ack metadata")
    p_resume.add_argument("unit")
    p_resume.set_defaults(func=cmd_resume)

    p_pause = sub.add_parser("pause", help="manual pause (no alert)")
    p_pause.add_argument("unit")
    p_pause.set_defaults(func=cmd_pause)

    p_status = sub.add_parser("status", help="show breaker state")
    p_status.add_argument("unit", nargs="?", default=None)
    p_status.add_argument("--json", action="store_true", help="dump state JSON")
    p_status.set_defaults(func=cmd_status)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as error:  # never crash a scheduled pass silently
        print(f"timer_breaker: {type(error).__name__}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())