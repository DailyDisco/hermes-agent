"""Journal-based failure detection + window/trip decision (spec Sections 3, 4).

``scan_pass`` is the detection half the CLI invokes on every pass:

1. For each allowlisted unit, read ONLY new journal entries since the
   persisted ``__CURSOR`` (first-ever pass: ``--since now-window_s``).
2. Count ONLY the canonical ``<unit>.service: Failed with result '<r>'.``
   line (verified on systemd 255: exactly once per failed run). Sibling lines
   (``Main process exited``, ``Failed to start``, app stderr) are never
   counted; the ``Main process exited`` line supplies the numeric exit code
   and the last app-stderr line becomes the alert's ``last_error_line``.
3. Dedup by InvocationID (``USER_INVOCATION_ID`` on the anchor line, same ID
   space as ``systemctl show ... -p InvocationID``; persisted in
   ``seen_invocation_ids`` so a lost/rotated cursor cannot re-count).
4. Cross-check with ``systemctl show Result=`` (spec 3.3): a fresh failed
   InvocationID with no journal anchor logs ``detection-discrepancy`` and is
   counted via the union, never silently dropped.
5. Prune the ring to ``window_s`` and compare against ``threshold`` (both
   from config, never hardcoded). At/over threshold while ACTIVE, trip the
   unit through ``actions.trip_unit`` (stop timer, ONE alert, state saved).

Logging contract: exactly one structured line per state transition (trip,
drift re-stop) or detection anomaly; never a per-failure line.

Field notes verified against the live user journal on ai-agent (systemd 255):
user-service entries carry ``_SYSTEMD_UNIT=user@1000.service`` (the manager),
so matching anchors on MESSAGE + ``USER_UNIT``, not ``_SYSTEMD_UNIT``. The
anchor line additionally carries ``USER_INVOCATION_ID`` and ``UNIT_RESULT``;
app stderr lines carry ``_SYSTEMD_INVOCATION_ID`` with the same value.
"""

import json
import logging
import re
import time
from datetime import datetime

logger = logging.getLogger(__name__)
if not logger.handlers:  # oneshot journal capture: INFO must reach stderr
    _handler = logging.StreamHandler()
    _handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    )
    logger.addHandler(_handler)
logger.setLevel(logging.INFO)

# Canonical failure anchor (spec 3.1): one per failed run on systemd 255.
ANCHOR_RE = re.compile(r"^(?P<unit>\S+\.service): Failed with result '(?P<result>[^']+)'\.")
MAIN_EXIT_RE = re.compile(r"Main process exited.*status=(\d+)/")
# Lines that are never the application's own error output.
_NOISE_PREFIXES = ("Failed to start", "Starting", "Stopped", "Consumed")

SEEN_INVOCATION_CAP = 500


def _ensure_stream_handler() -> None:
    """Idempotent: attach a stderr handler when none is configured."""
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
        )
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)


def service_unit_for(timer_unit: str) -> str:
    """``hermes-x.timer`` -> ``hermes-x.service`` (idempotent for .service)."""
    if timer_unit.endswith(".timer"):
        return timer_unit[: -len(".timer")] + ".service"
    if timer_unit.endswith(".service"):
        return timer_unit
    return timer_unit + ".service"


def build_scan_command(
    service_unit: str,
    scope: str,
    cursor: str | None = None,
    since: str | None = None,
    max_entries: int = 500,
) -> list[str]:
    """The spec 3.2 / Section 11 journal query for one pass."""
    flag = ["--system"] if scope == "system" else ["--user"]
    cmd = ["journalctl", *flag, "-u", service_unit]
    if cursor:
        cmd += ["--after-cursor", cursor]
    elif since:
        cmd += ["--since", since]
    cmd += ["-o", "json", "-n", str(max_entries), "--no-pager"]
    return cmd


def _entry_ts(entry: dict) -> float:
    try:
        return int(entry.get("__REALTIME_TIMESTAMP", "0")) / 1_000_000.0
    except (TypeError, ValueError):
        return 0.0


def _is_app_line(entry: dict, service_unit: str) -> bool:
    """True for the service process's own stdout/stderr (error candidate)."""
    msg = entry.get("MESSAGE") or ""
    if not msg.strip():
        return False
    if entry.get("SYSLOG_IDENTIFIER") == "systemd":
        return False
    unit_fields = (entry.get("USER_UNIT"), entry.get("_SYSTEMD_USER_UNIT"))
    if service_unit not in unit_fields:
        return False
    if msg.startswith(service_unit):
        return False
    return not msg.startswith(_NOISE_PREFIXES)


def parse_journal_entries(stdout: str, service_unit: str) -> tuple[list[dict], str | None]:
    """Parse ``journalctl -o json`` output into failure events.

    Returns ``(events, new_cursor)`` where each event is
    ``{invocation_id, ts, exit_code, error_line}``. Only anchor lines count;
    the exit code comes from the ``Main process exited`` line and the error
    line from the last app-stderr line preceding the anchor (spec 3.1).
    """
    events: list[dict] = []
    new_cursor = None
    pending_exit_code: int | None = None
    last_app_error = ""
    anchor_prefix = f"{service_unit}: Failed with result"

    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        cursor = entry.get("__CURSOR")
        if cursor:
            new_cursor = cursor
        msg = entry.get("MESSAGE") or ""

        main_match = MAIN_EXIT_RE.search(msg)
        if main_match and msg.startswith(service_unit):
            pending_exit_code = int(main_match.group(1))
            continue

        if _is_app_line(entry, service_unit):
            last_app_error = msg[:200]
            continue

        if msg.startswith(anchor_prefix):
            # Cross-check the unit field when present (manager logs can name
            # a different unit in MESSAGE on busy hosts).
            user_unit = entry.get("USER_UNIT")
            if user_unit and user_unit != service_unit:
                continue
            events.append(
                {
                    "invocation_id": entry.get("USER_INVOCATION_ID")
                    or entry.get("_SYSTEMD_INVOCATION_ID"),
                    "ts": _entry_ts(entry),
                    "exit_code": pending_exit_code,
                    "error_line": last_app_error,
                }
            )
            pending_exit_code = None
            last_app_error = ""

    return events, new_cursor


def _scan_unit_journal(
    runner,
    rec: dict,
    service_unit: str,
    scope: str,
    window_s: int,
    now: float,
) -> tuple[int, bool]:
    """Read new journal entries for one unit into the ring.

    Returns ``(added, journal_active)``. ``journal_active`` means the journal
    query itself succeeded and returned entries this pass (used to bound the
    state-poll cross-check against stale ``Result=failed``).
    """
    cursor = rec.get("cursor")
    if cursor:
        cmd = build_scan_command(service_unit, scope, cursor=cursor)
    else:
        since = datetime.fromtimestamp(now - window_s).strftime("%Y-%m-%d %H:%M:%S")
        cmd = build_scan_command(service_unit, scope, since=since)

    res = runner(cmd)
    if res.get("rc") != 0:
        logger.warning(
            "event=journal-scan-failed unit=%s rc=%s stderr=%s",
            service_unit,
            res.get("rc"),
            (res.get("stderr") or "").strip()[:200],
        )
        return 0, False

    events, new_cursor = parse_journal_entries(res.get("stdout") or "", service_unit)
    if new_cursor:
        rec["cursor"] = new_cursor

    seen = set(rec.get("seen_invocation_ids") or [])
    added = 0
    for ev in events:
        invocation_id = ev.get("invocation_id")
        if invocation_id and invocation_id in seen:
            continue  # dedup rule 3: one event per activation
        if invocation_id:
            seen.add(invocation_id)
        rec.setdefault("failures", []).append(ev)
        added += 1
    rec["seen_invocation_ids"] = list(seen)[-SEEN_INVOCATION_CAP:]
    return added, bool(events) or bool((res.get("stdout") or "").strip())


def _cross_check_state_poll(
    runner,
    rec: dict,
    service_unit: str,
    scope: str,
    now: float,
    journal_active: bool,
) -> None:
    """Spec 3.3 cross-check: Result=failed + unseen InvocationID, union'd in.

    Bounded against false positives: only fires when the journal query was
    active this pass (so a stale ``Result=failed`` from days ago on a unit
    with no journal activity is not counted) and the InvocationID has not
    been seen before.
    """
    from systemd import parse_show, scope_flag

    cmd = [
        "systemctl",
        *scope_flag(scope),
        "show",
        service_unit,
        "-p",
        "InvocationID",
        "-p",
        "Result",
    ]
    res = runner(cmd)
    if res.get("rc") != 0:
        return
    props = parse_show(res.get("stdout") or "")
    if props.get("Result") != "failed":
        return
    invocation_id = props.get("InvocationID") or None
    seen = set(rec.get("seen_invocation_ids") or [])
    if invocation_id and invocation_id in seen:
        return
    if not journal_active:
        return  # stale Result=failed with no journal activity: do not count

    rec.setdefault("failures", []).append(
        {
            "invocation_id": invocation_id,
            "ts": now,
            "exit_code": None,
            "error_line": "detection-discrepancy: systemctl show Result=failed; "
            "no journal anchor line in window",
        }
    )
    if invocation_id:
        seen.add(invocation_id)
        rec["seen_invocation_ids"] = list(seen)[-SEEN_INVOCATION_CAP:]
    logger.warning(
        "event=detection-discrepancy unit=%s invocation_id=%s: Result=failed "
        "with no journal anchor; counted via union",
        service_unit,
        invocation_id,
    )


def _ring_snapshot(rec: dict, settings: dict) -> dict:
    """Failure-window evidence handed to actions.trip_unit (spec Section 2)."""
    failures = rec.get("failures") or []
    timestamps = [f.get("ts", 0) for f in failures]
    return {
        "failure_count": len(failures),
        "window_s": settings.get("window_s"),
        "threshold": settings.get("threshold"),
        "first_failure_at": min(timestamps) if timestamps else None,
        "last_failure_at": max(timestamps) if timestamps else None,
        "last_exit_code": failures[-1].get("exit_code") if failures else None,
        "last_error_line": (failures[-1].get("error_line") or None) if failures else None,
    }


def scan_pass(store, cfg, emitter, dry_run: bool = False, now: float | None = None,
              runner=None) -> dict:
    """One detection pass: scan, count, prune, trip at threshold.

    Returns a summary dict ``{units, trips, refused}``. State writes happen
    under the store flock; trips run outside it because ``actions.trip_unit``
    takes the same flock itself (flock on separate fds in one process blocks).
    """
    from actions import trip_unit
    from config import unit_settings, watched_units
    from guards import first_refusal
    from state import OPEN_STATES, default_unit_record
    from systemd import default_runner, timer_active

    _ensure_stream_handler()
    now = now if now is not None else time.time()
    runner = runner or default_runner

    watched = watched_units(cfg)
    scopes = {unit_settings(cfg, unit).get("scope", "user") for unit in watched}
    refusal = first_refusal(scopes)
    if refusal:
        logger.error("event=refused %s", refusal)
        return {"units": 0, "trips": [], "refused": refusal}

    trips_pending: list[tuple[str, dict, dict]] = []  # (unit, rec_snapshot, settings)
    drift_pending: list[str] = []

    with store.locked():
        data = store.load()
        for unit in watched:
            settings = unit_settings(cfg, unit)
            rec = data["units"].get(unit) or default_unit_record()
            data["units"].setdefault(unit, rec)
            scope = settings.get("scope", "user")
            service_unit = service_unit_for(unit)

            if rec.get("state") in OPEN_STATES:
                # Drift correction (spec Section 2): the breaker believes the
                # timer is paused; if it is active again, re-stop it. Resume
                # when due is handled by the CLI's resume_due_units.
                if timer_active(runner, unit, scope):
                    drift_pending.append(unit)
                continue

            added, journal_active = _scan_unit_journal(
                runner, rec, service_unit, scope, settings["window_s"], now
            )
            if added:
                logger.info(
                    "event=failures-added unit=%s added=%d ring=%d window_s=%d",
                    unit, added, len(rec.get("failures") or []), settings["window_s"],
                )
            _cross_check_state_poll(runner, rec, service_unit, scope, now, journal_active)

            prune_ring_for(rec, settings["window_s"], now)
            count = len(rec.get("failures") or [])
            if count >= settings["threshold"]:
                trips_pending.append((unit, rec, settings))

        if not dry_run:
            store.save(data)  # ring + cursor + seen ids persisted atomically

    # Trips run outside the lock (trip_unit re-acquires it).
    trips: list[dict] = []
    for unit, rec, settings in trips_pending:
        if dry_run:
            logger.info(
                "event=dry-run unit=%s would_action=trip failures=%d threshold=%d "
                "window_s=%d would_run=systemctl %s stop %s would_emit=one "
                "consolidated alert (state not persisted)",
                unit, len(rec.get("failures") or []), settings["threshold"],
                settings["window_s"],
                "--system" if settings.get("scope") == "system" else "--user",
                unit,
            )
            continue
        snapshot = _ring_snapshot(rec, settings)
        result = trip_unit(store, cfg, emitter, unit, snapshot=snapshot, now=now,
                           runner=runner)
        if result.get("tripped"):
            logger.info(
                "event=trip unit=%s from=ACTIVE to=OPEN open_event_id=%s "
                "failures=%d threshold=%d window_s=%d resume_at=%s retrip_count=%d",
                unit, result.get("open_event_id"), snapshot["failure_count"],
                settings["threshold"], settings["window_s"], result.get("resume_at"),
                result.get("retrip_count", 0),
            )
        else:
            logger.warning(
                "event=trip-failed unit=%s reason=%s",
                unit, result.get("error") or result.get("reason"),
            )
        trips.append(result)

    for unit in drift_pending:
        if dry_run:
            logger.info(
                "event=dry-run unit=%s would_action=drift-re-stop (timer active "
                "while state open)", unit,
            )
            continue
        from actions import trip_unit  # already-open path re-stops
        result = trip_unit(store, cfg, emitter, unit, snapshot={}, now=now, runner=runner)
        logger.info(
            "event=drift-correction unit=%s action=re-stop state=%s open_event_id=%s",
            unit, result.get("state"), result.get("open_event_id"),
        )

    return {"units": len(watched), "trips": trips, "refused": None}


def prune_ring_for(rec: dict, window_s: int, now: float) -> None:
    """Re-exported for tests: ring pruning per spec Section 4."""
    cutoff = now - window_s
    rec["failures"] = [
        event for event in rec.get("failures", []) if event.get("ts", 0) >= cutoff
    ]