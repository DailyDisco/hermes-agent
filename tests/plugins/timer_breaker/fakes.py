"""Shared fakes: a fake systemd runner, journal-entry builders matching the
live ai-agent journal field shape (systemd 255, verified 2026-12-06), and a
TOML config writer.

Journal field notes (from the real burst window):
* anchor line: SYSLOG_IDENTIFIER=systemd, USER_UNIT=<svc>,
  USER_INVOCATION_ID=<inv>, UNIT_RESULT=<result>,
  MESSAGE="<svc>: Failed with result '<result>'."
* app stderr line: SYSLOG_IDENTIFIER=<app>, USER_UNIT=<svc>,
  _SYSTEMD_INVOCATION_ID=<inv> (same ID space), MESSAGE=<raw stderr line>.
* _SYSTEMD_UNIT is user@1000.service on ALL of them (the manager logs them),
  so detection must match on MESSAGE/USER_UNIT, not _SYSTEMD_UNIT.
"""

import json

BASE_TS = 1_800_000_000.0  # fixed epoch; tests pass `now` explicitly


class FakeSystemd:
    """Injectable runner with the same rc/stdout/stderr contract as
    ``systemd.default_runner``.

    * ``journalctl -u <svc>``: canned entries for that service. The fake
      ignores ``--after-cursor``/``--since`` and always returns everything,
      which is exactly the hostile case InvocationID dedup must survive.
    * ``systemctl show <timer>``: ActiveState/SubState from ``self.timers``.
    * ``systemctl show <service>``: props from ``self.services``.
    * ``systemctl stop/start <unit>``: recorded, flips ``self.timers``.
    """

    def __init__(self, journal=None, timers=None, services=None):
        self.journal = journal or {}
        self.timers = dict(timers or {})
        self.services = dict(services or {})
        self.calls = []

    def __call__(self, cmd):
        self.calls.append(list(cmd))
        if cmd[0] == "journalctl":
            svc = cmd[cmd.index("-u") + 1]
            entries = self.journal.get(svc, [])
            stdout = "\n".join(json.dumps(e) for e in entries)
            return {"rc": 0, "stdout": stdout, "stderr": ""}
        if cmd[0] == "systemctl":
            verb = cmd[2]
            unit = cmd[3]
            if verb == "show":
                if unit.endswith(".timer"):
                    active, sub = self.timers.get(unit, ("active", "waiting"))
                    return {"rc": 0,
                            "stdout": f"ActiveState={active}\nSubState={sub}\n",
                            "stderr": ""}
                props = self.services.get(unit, {})
                out = "\n".join(f"{k}={v}" for k, v in props.items())
                return {"rc": 0, "stdout": out + ("\n" if out else ""), "stderr": ""}
            if verb in ("stop", "start"):
                self.timers[unit] = (
                    ("inactive", "dead") if verb == "stop" else ("active", "waiting")
                )
                return {"rc": 0, "stdout": "", "stderr": ""}
        return {"rc": 1, "stdout": "", "stderr": f"fake-systemd: unhandled {cmd}"}

    def mutating_calls(self):
        """systemctl calls that change unit state (stop/start/mask/kill)."""
        return [
            c for c in self.calls
            if c[0] == "systemctl" and len(c) > 2 and c[2] in ("stop", "start", "mask", "kill")
        ]


def anchor_entry(svc, invocation_id, ts, result="exit-code", cursor=None):
    return {
        "__REALTIME_TIMESTAMP": str(int(ts * 1_000_000)),
        "__CURSOR": cursor or f"s=seq;i={invocation_id};b=boot",
        "USER_UNIT": svc,
        "USER_INVOCATION_ID": invocation_id,
        "UNIT_RESULT": result,
        "SYSLOG_IDENTIFIER": "systemd",
        "_COMM": "systemd",
        "MESSAGE": f"{svc}: Failed with result '{result}'.",
    }


def main_exit_entry(svc, ts, status=1, cursor=None):
    return {
        "__REALTIME_TIMESTAMP": str(int(ts * 1_000_000)),
        "__CURSOR": cursor or f"s=seq;i=me-{ts};b=boot",
        "USER_UNIT": svc,
        "SYSLOG_IDENTIFIER": "systemd",
        "_COMM": "systemd",
        "MESSAGE": f"{svc}: Main process exited, code=exited, status={status}/FAILURE",
    }


def app_stderr_entry(svc, invocation_id, ts, message, cursor=None):
    return {
        "__REALTIME_TIMESTAMP": str(int(ts * 1_000_000)),
        "__CURSOR": cursor or f"s=seq;i=app-{invocation_id};b=boot",
        "USER_UNIT": svc,
        "_SYSTEMD_INVOCATION_ID": invocation_id,
        "SYSLOG_IDENTIFIER": "python3",
        "_TRANSPORT": "stdout",
        "MESSAGE": message,
    }


def noise_entry(svc, ts, message, cursor=None):
    """systemd bookkeeping lines that must never be counted."""
    return {
        "__REALTIME_TIMESTAMP": str(int(ts * 1_000_000)),
        "__CURSOR": cursor or f"s=seq;i=noise-{ts};b=boot",
        "USER_UNIT": svc,
        "SYSLOG_IDENTIFIER": "systemd",
        "MESSAGE": message,
    }


def failure_run(svc, invocation_id, ts,
                message="Traceback (most recent call last):", status=1):
    """One full failed run in live journal order: app stderr, main exit,
    anchor, failed-to-start. Only the anchor may be counted."""
    return [
        app_stderr_entry(svc, invocation_id, ts - 2, message),
        main_exit_entry(svc, ts - 1, status),
        anchor_entry(svc, invocation_id, ts),
        noise_entry(svc, ts + 1, f"Failed to start {svc} - test"),
    ]


def read_state(store):
    """Read state.json from a StateStore (its paths are plain strings)."""
    from pathlib import Path

    return json.loads(Path(store.state_path).read_text(encoding="utf-8"))


def write_config(tmp_path, units=("tb-test.timer",), threshold=5, window_s=600,
                 cooldown_s=1800, sink="none", per_unit=None,
                 ignore=("hermes-timer-breaker.timer",)):
    """Write a spec-Section-8 TOML config under tmp_path; return its path."""
    per_unit = per_unit or {}
    watch = ", ".join(f'"{u}"' for u in units)
    ignore_toml = ", ".join(f'"{u}"' for u in ignore)
    overrides = ""
    for name, fields in per_unit.items():
        rendered = "\n".join(
            f"{k} = {v!r}" if isinstance(v, str) else f"{k} = {v}"
            for k, v in fields.items()
        )
        overrides += f'\n[[unit]]\nname = "{name}"\n{rendered}\n'
    text = f"""[defaults]
threshold = {threshold}
window_s = {window_s}
cooldown_s = {cooldown_s}
scope = "user"

[alert]
sink = "{sink}"
lane = "homelab"
force_now = true
fallback_file = "{tmp_path}/alerts.log"
events_file = "{tmp_path}/events.jsonl"

[watch]
units = [{watch}]

[ignore]
units = [{ignore_toml}]
{overrides}"""
    path = tmp_path / "timer-breaker.toml"
    path.write_text(text, encoding="utf-8")
    return str(path)