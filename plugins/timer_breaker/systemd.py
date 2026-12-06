"""systemctl / telegram_notify command wrappers (spec Sections 5, 6, 10, 11).

All side effects go through an injectable `runner(cmd, timeout) -> dict`
with keys rc/stdout/stderr, so tests can fake systemd and telegram delivery.
The default runner shells out via subprocess.
"""

import os
import subprocess

AUTOMATION_PY = "/home/day/.hermes/automation-venv/bin/python"
TELEGRAM_NOTIFY = os.path.expanduser("~/.hermes/scripts/telegram_notify.py")
TIMER_BREAKER_CLI = os.path.expanduser("~/.hermes/scripts/timer_breaker.py")


def default_runner(cmd, timeout=30):
    """Run a command list; never raises on non-zero rc."""
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, check=False)
        return {"rc": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}
    except (OSError, subprocess.TimeoutExpired) as error:
        return {"rc": -1, "stdout": "", "stderr": f"{type(error).__name__}: {error}"}


def scope_flag(scope):
    return ["--system"] if scope == "system" else ["--user"]


def parse_show(output):
    """Parse `systemctl show` KEY=VALUE lines into a dict."""
    result = {}
    for line in output.splitlines():
        if "=" in line:
            key, _, value = line.partition("=")
            result[key.strip()] = value.strip()
    return result


def timer_state(runner, unit, scope="user"):
    """ActiveState/SubState of a timer unit (spec Section 5 authoritative signal)."""
    cmd = ["systemctl"] + scope_flag(scope) + [
        "show", unit, "-p", "ActiveState", "-p", "SubState"]
    res = runner(cmd)
    if res["rc"] != 0:
        return None
    return parse_show(res["stdout"])


def timer_active(runner, unit, scope="user"):
    state = timer_state(runner, unit, scope)
    return bool(state) and state.get("ActiveState") == "active"


def stop_timer(runner, unit, scope="user"):
    """Pause: runtime-only stop, is-enabled unchanged (spec Section 5)."""
    return runner(["systemctl"] + scope_flag(scope) + ["stop", unit])


def start_timer(runner, unit, scope="user"):
    """Resume: start re-arms the timer (no-op if already active)."""
    return runner(["systemctl"] + scope_flag(scope) + ["start", unit])


def telegram_command(lane, text, force_now=True):
    cmd = [AUTOMATION_PY, TELEGRAM_NOTIFY]
    if force_now:
        cmd.append("--now")
    cmd += [lane, text]
    return cmd


def resume_command(unit):
    """The exact command an operator runs to ack (spec Section 7 alert shape)."""
    return f"{AUTOMATION_PY} {TIMER_BREAKER_CLI} ack {unit}"