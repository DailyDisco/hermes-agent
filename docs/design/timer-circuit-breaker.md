# Design spec: systemd timer circuit breaker (hermes-core-plugin)

Status: proposed. Target: `plugins/timer_breaker/` (new core plugin) — `timer_breaker.py` (CLI + scan pass), `state.py` (ring + persistence), `config.py` (TOML loader), `alert.py` (sink), plus user units `hermes-timer-breaker.{service,timer}` and config `~/.hermes/config/timer-breaker.toml`. Related prior art: `docs/design/prompt-size-circuit-breaker.md` (same breaker shape, different subsystem) and the existing failure-**rate** alert (`~/.hermes/scripts/timer_failure_collector.py` + `timer_failure_alert.py`, 7-day rate > threshold, re-pages every 6h). This spec is a different mechanism: it is a short **live-window** breaker that **pauses the timer** and emits **one** consolidated alert per open event, not a 7-day rate page.

## 1. Motivation

Four user timers on `ai-agent` were in a failure burst (2026-11-29 → 2026-12-01) and generated a fire-and-forget error flood with no self-healing and no alert grouping:

| timer | 7d runs | 7d fails | 7d rate | median trigger interval (burst day) | max runs in any 10 min | journal error-lines on 2026-12-01 |
|---|---|---|---|---|---|---|
| `hermes-kit-desktop-release.timer` | 1742 | 403 | 23.1% | ~5.0 min | 4 | 721 |
| `hermes-client-sla.timer` | 587 | 133 | 22.7% | ~15.0 min | 2 | 192 |
| `hermes-lumara-deal-desk.timer` | 585 | 130 | 22.2% | ~15.0 min | 2 | 192 |
| `hermes-kanban-healer.timer` | 237 | 64 | 27.0% | ~30.0 min | 2 | 96 |

(Evidence: `~/.hermes/plugin-data/hermes-evolve/analytics.db` table `systemd_units` and `cron_executions`; `journalctl --user -u <unit>.service`. Row refreshed 2026-12-06T04:05Z. "500+ errors/day" is confirmed as journal error-lines: 2026-12-01 alone totalled 1201 error-ish lines across the four, 721 from `hermes-kit-desktop-release` alone.)

Two facts drive the design:

1. **The 7-day rate alert is the wrong tool for a burst.** `timer_failure_alert.py` pages when `fails_7d/runs_7d > 0.20`. That rate is a slow rolling average: it stays over threshold for days *after* the burst ends (the `hermes-kit-desktop-release` burst ended 2026-12-01 08:38 UTC, yet the row still read 23.1% on 2026-12-06 and kept re-pageering every 6h), and it never *stops* the unit from failing. The circuit breaker instead watches a short **live** window and **pauses** the timer.
2. **A fixed "5 failures in 10 minutes" cannot trip these timers.** Measured cadence: `hermes-kit-desktop-release` fires every ~5 min and produces at most **4** runs in any 10-minute window; the 15-min and 30-min timers produce at most **2**. A 5-in-10-min rule needs a timer that fires at least every 2 minutes. The default is kept (Section 4) but **per-unit `window_s` is mandatory for slow timers** (Section 9 gives the exact recommended values). This is the central config trap the spec must call out.

As of 2026-12-06 all four timers show 0 failures in the last 24h and `hermes-kanban-healer.timer` is disabled; the 22–27% figures are the stale rolling window draining. The design must not re-trip on that stale data (Section 5 explains why the live window is immune).

## 2. State machine

Per-unit state. Four states; the chain is `ACTIVE → OPEN → COOLDOWN → ACTIVE`, plus a `MANUAL_ACK` short-circuit.

```
            failures_in_window >= threshold
   ACTIVE ───────────────────────────────▶ OPEN        (trip: stop timer, emit ONE alert,
      ▲                                      │            record open_event_id, resume_at)
      │                                      │ auto (immediately after trip setup)
      │                                      ▼
      │                                  COOLDOWN      (paused; countdown to resume_at running;
      │                                      │            timer still stopped)
      │        resume_at reached (auto)      │
      ├──────────────────────────────────────┤
      │        MANUAL_ACK (ack <unit>)       │
      ├──────────────────────────────────────┘
      ▼
   ACTIVE  (timer restarted, failure ring cleared, ONE "resumed" notice)

   Re-trip: while OPEN/COOLDOWN, if the unit is started and fails again to
   >= threshold in the window  →  new open_event_id, back to OPEN, ONE new alert.
```

### Edge definitions (exactly what triggers each)

| Edge | Trigger | Actions performed on entry |
|---|---|---|
| `ACTIVE → OPEN` | count of failure events for the unit in the rolling window `≥ threshold` (default 5 / 600s) | 1. `systemctl --user stop <unit>.timer` (pause). 2. Verify stop (Section 6). 3. Emit ONE consolidated alert, deduped by `open_event_id` (Section 7). 4. Persist state: `state=OPEN`, `open_event_id=<unit>-<trip_epoch>`, `tripped_at`, `resume_at = tripped_at + cooldown_s`, failure snapshot (count, first/last ts, last error line). 5. Transition to `COOLDOWN`. |
| `OPEN → COOLDOWN` | automatic, immediately after the trip actions above complete | Start the auto-resume countdown. `resume_at` was set at trip time. Timer remains stopped. |
| `COOLDOWN → ACTIVE` (auto) | `now ≥ resume_at` **and** state is `OPEN`/`COOLDOWN` | 1. `systemctl --user start <unit>.timer` (resume). 2. Verify start. 3. Clear the failure ring for the unit. 4. Emit ONE "resumed" notice, deduped by `open_event_id`. 5. Persist `state=ACTIVE`, `resumed_at`, `resume_kind=cooldown`. |
| `OPEN/COOLDOWN → ACTIVE` (manual) | operator runs `timer-breaker.py ack <unit>` while the unit is paused | Same resume actions as auto, plus record `ack_by`, `ack_at`, `ack_reason`; `resume_kind=manual`. Idempotent (Section 8). |
| `COOLDOWN/OPEN → OPEN` (re-trip) | unit is started again (manually, or the timer fires after an ack) and failures in window reach `threshold` again | New `open_event_id`, re-stop the timer, emit ONE **new** alert (the ack did not fix the cause). `retrip_count += 1`. |

State is authoritative **only** while the breaker believes the timer is paused. On every scan the breaker reconciles desired vs actual: if `state=OPEN/COOLDOWN` but the timer is actually `active`, it re-stops (drift correction); if `state=ACTIVE` but the timer is `inactive` for a reason other than a trip (e.g. an operator stopped it), it does **not** silently restart it (see Section 10).

## 3. Failure detection source

### 3.1 What counts as one failure

A single failure event = one service activation of `<unit>.service` that ends in a non-success result. The canonical, machine-emitted anchor is the systemd line:

```
<unit>.service: Failed with result '<result>'.
```

where `<result>` ∈ `exit-code`, `signal`, `timeout`, `resources`, `start-limit`, etc. Verified on this host (systemd 255): this line appears **exactly once per failed run**. The legacy `Unit entered failed state.` line does **not** appear on systemd 255 (0 occurrences in the burst window), so the spec anchors on `Failed with result`.

**Do not** count the sibling lines `Main process exited, code=exited, status=N/FAILURE`, `Failed to start <unit>.service`, or the application's own stderr (`Traceback`, `FileNotFoundError`). Each failed run emits all of them; counting them would triple- or n-fold-count a single failure. The full observed failure sequence for one run is:

```
hermes-kit-desktop-release.service: Main process exited, code=exited, status=1/FAILURE
hermes-kit-desktop-release.service: Failed with result 'exit-code'.
Failed to start hermes-kit-desktop-release.service - ...
hermes-kit-desktop-release.service: Consumed 1.193s CPU time.
```

Only line 2 is counted. (The application stderr from line-1's process is still captured verbatim as the alert's `last_error_line`, but is not counted.)

`Result=failed` via `systemctl show` is the cross-check signal, not the primary counter (Section 3.3).

### 3.2 The query (primary: incremental journal scan)

Per unit, per scan pass, read **only new** journal entries since the last processed cursor:

```sh
journalctl --user -u <unit>.service --after-cursor <cursor> -o json -n 500 --no-pager
```

- `<cursor>` is the `__CURSOR` of the last entry processed for this unit, persisted in the state file (Section 5). First-ever pass for a unit uses `--since "<window_start>"` instead of `--after-cursor`.
- Parse each entry's `MESSAGE`; count entries matching `<unit>.service: Failed with result` as failure events, recording `__REALTIME_TIMESTAMP` and (from the entry's own `MESSAGE`/adjacent app stderr) the last error line.
- After processing, store the new `__CURSOR`.

Scope flag: `--user` for user units (the observed four are user units under `/home/day/.config/systemd/user/`); `--system` for system units, per the unit's `scope` config key.

### 3.3 Cross-check (unit state poll) and double-count avoidance

```sh
systemctl --user show <unit>.service -p InvocationID,ActiveState,SubState,Result,ExecMainStatus
```

- `InvocationID` is unique per activation and changes on every (re)start. A failure event is keyed by `InvocationID`.
- `Result=failed` + a `InvocationID` not seen before = corroborating failure signal.

**Double-count avoidance, all four rules:**

1. **Cursor persistence.** `--after-cursor` guarantees the same journal entry is never re-read across scan passes or across breaker restarts (the cursor lives in the state file).
2. **Canonical-line counting.** Only `Failed with result` is counted (one per run); the sibling lines are ignored for counting.
3. **InvocationID dedup.** Failure events are stored keyed by `InvocationID`; a duplicate journal line for the same activation collapses to one event.
4. **Restarts are distinct activations.** `Restart=on-failure` produces a new `InvocationID` per attempt, so each failed attempt counts once — correct, because each is a separate failed run — while a *single* failed run is still never counted twice.

The journal scan is authoritative for the count; the state poll is a cross-check. If they disagree (e.g. journal rotated and lost lines), the breaker logs a `detection-discrepancy` event and uses the union, never silently dropping.

## 4. Thresholds and window

- **Default:** `threshold = 5` failures within `window_s = 600` (10 minutes), per unit.
- **Per-unit override:** each `[[unit]]` entry may set `threshold` and `window_s`. Required for timers whose trigger interval exceeds `window_s / threshold` (Section 1, fact 2).
- **Config-validation guard:** if `window_s < threshold × observed_median_interval` for a unit, the rule cannot fire as configured; the breaker logs a `config-cannot-trip` warning at scan time and the unit is effectively unmonitored until corrected. (Observed median interval is estimated from the timer unit's `On*Sec` settings and from recent `cron_executions` spacing.)

### Window storage

The breaker runs as a **oneshot** service every 30s (not a daemon), so an in-memory-only ring would reset on every invocation. Therefore:

- **On-disk state file is authoritative** (not optional): `~/.hermes/state/timer-breaker/state.json` holds, per unit, the failure ring (list of `{invocation_id, ts, exit_code}`), the last journal `__CURSOR`, the last-seen `InvocationID`, the state machine state, `open_event_id`, `tripped_at`, `resume_at`, `retrip_count`, and ack metadata.
- The **in-memory ring** is the working structure: loaded from the state file at the start of each scan pass, mutated, written back atomically (temp file + `os.replace`, the same pattern `timer_failure_alert.py` uses).
- For a future daemon variant, the in-memory ring is hot and the state file becomes a crash-recovery checkpoint written on every change; the semantics above are unchanged.
- Ring pruning: on every pass, drop events older than `window_s` before comparing to `threshold`.

State file write is atomic and guarded by a `flock` on `~/.hermes/state/timer-breaker/lock` so overlapping scan passes (or a concurrent `ack`) cannot interleave writes.

## 5. Pause mechanics

The pause action is `stop`, **not** `mask`:

```sh
systemctl --user stop <unit>.timer
```

Verified on a throwaway probe timer (2026-12-06):

| action | `ActiveState` | `SubState` | in `list-timers` | `is-enabled` |
|---|---|---|---|---|
| running | `active` | `waiting` | present, NEXT set | `enabled` |
| `stop` | `inactive` | `dead` | **absent** (0 rows) | unchanged (`enabled`) |
| `start` | `active` | `waiting` | present again | `enabled` |

- `stop` is a **runtime** operation: it does not change `is-enabled`, so the timer stays enabled and will re-arm on the next boot/`timers.target`; within the session it stays stopped until explicitly `start`ed. This is exactly "pause without disabling".
- **`mask` is rejected**: masking survives reboots, is more invasive to undo, and hides the unit from `list-timers`, making state harder to reconcile. `stop`/`start` is sufficient and fully reversible.

### Effect on `NextElapseUSecRealtime`

When the timer is stopped, its pending elapse is cleared: it disappears from `systemctl --user list-timers` and will not fire. On `start`, the timer re-arms and recomputes its next elapse from its `On*` settings.

Implementation note (verified quirk): these timers are **monotonic** timers (`OnUnitActiveSec` / `OnBootSec` / `OnActiveSec`), not wall-clock (`OnCalendar`). On systemd 255 the D-Bus property `NextElapseUSecRealtime` reads `0` for them, and `systemctl show -p NextElapseUSecRealtime --value` renders empty. **Do not** use `NextElapseUSecRealtime` as the "is it scheduled" signal. The authoritative checks are:

```sh
systemctl --user show <unit>.timer -p ActiveState,SubState      # active/waiting = scheduled
systemctl --user list-timers <unit>.timer --no-pager            # empty when stopped
```

(`NextElapseUSecMonotonic` / `TimersMonotonic` carry the monotonic next-elapse if a wall-clock estimate is needed; `list-timers` renders it.)

### Is the service unit also stopped?

**No.** The breaker stops only the `<unit>.timer`. Rationale:

- Stopping the timer is sufficient to prevent **future** triggers; the service is a oneshot that is normally `inactive/dead` between runs.
- If the service is **currently running** when the breaker trips, an in-flight run is allowed to complete (stopping it could abort legitimate work mid-write). The breaker does not `kill` the service.
- The breaker never `stop`s, `kill`s, or `reset-failed`s the service unit. The only service-unit command it runs is the read-only `systemctl --user show` poll (Section 3.3).

## 6. Resume mechanics

### Cooldown default

- `cooldown_s = 1800` (30 minutes) default. Rationale: long enough for the owner to see the consolidated alert and `ack` it; short enough that a transient cause (network blip, a dependency that recovered) self-heals within the same operational day. It is tighter than the existing 6h failure-rate re-page loop.
- Guidance: for slow timers, set `cooldown_s ≥ window_s` so the breaker does not resume into a still-hot failure burst. Recommended per-unit values in Section 9.
- Auto-resume fires when `now ≥ resume_at` while `state ∈ {OPEN, COOLDOWN}`.

### Manual ack interface

CLI subcommand on the plugin entrypoint `~/.hermes/scripts/timer_breaker.py` (a thin wrapper over `plugins/timer_breaker/timer_breaker.py`):

```sh
/home/day/.hermes/automation-venv/bin/python ~/.hermes/scripts/timer_breaker.py ack <unit> \
    [--by NAME] [--reason TEXT]
```

- `<unit>` is the timer unit name as watched (e.g. `hermes-client-sla.timer`).
- `--by` records who acked (defaults to `$USER`); `--reason` is free text stored in state and included in the resumed notice.
- Effect: immediate resume (Section 2 manual edge), records `ack_by`/`ack_at`/`ack_reason`, `resume_kind=manual`.

Other subcommands:

```sh
timer_breaker.py scan                 # one detection pass (run by hermes-timer-breaker.timer)
timer_breaker.py status [<unit>]      # show state, ring, open_event_id, resume_at, retrip_count
timer_breaker.py pause <unit>         # manual pause (same actions as a trip, no alert)
timer_breaker.py resume <unit>        # manual resume without ack metadata
```

### Idempotency requirements

- `ack` on a unit whose state is `ACTIVE` (not paused) is a **no-op**: exit 0, message `unit <unit> is not open; nothing to ack`, no state change, no alert. A second `ack` on an already-resumed timer must produce the same clear no-op (this is the sibling-task acceptance case).
- `ack` and the cooldown auto-resume must not race into a double-resume: both take the `flock`, both re-read state, and both act only if `state ∈ {OPEN, COOLDOWN}`. The winner flips state to `ACTIVE` and writes `resume_at`/`resumed_at`; the loser sees `ACTIVE` and no-ops.
- Resume is idempotent: `systemctl --user start <unit>.timer` on an already-active timer is a harmless no-op in systemd, and the state guard ensures the "resumed" notice is emitted at most once per `open_event_id`.
- `pause`/`resume` are idempotent for the same reason.

## 7. Alert contract

Exactly **one consolidated alert per open event** (no per-failure alerts). Dedup key = `unit + open_event_id`; while the circuit stays open and `open_event_id` is unchanged, repeated detection passes never re-alert.

Delivery (existing sink, Section 10):

```sh
/home/day/.hermes/automation-venv/bin/python ~/.hermes/scripts/telegram_notify.py --now homelab "<text>"
```

`--now` forces an instant page past the digest classifier (the volume policy in `alert_policy.py` still applies). If delivery fails, the alert is appended to the fallback file `~/.hermes/state/timer-breaker/alerts.log` and a `alert-delivery-failed` event is logged; the alert is never silently dropped.

### Alert shape

```
TIMER CIRCUIT BREAKER: <unit> paused after repeated failures
unit:          hermes-client-sla.timer
open_event_id: hermes-client-sla.timer-1796531400
failures:      5 in 600s window (threshold 5/600s)
first failure: 2026-12-06T04:01:12Z (exit-code 1)
last failure:  2026-12-06T04:09:55Z (exit-code 1)
last error:    FileNotFoundError: src/views/company.js ...   (truncated to 200 chars)
paused at:     2026-12-06T04:10:00Z  (systemctl --user stop hermes-client-sla.timer)
auto-resume:   2026-12-06T04:40:00Z  (cooldown 1800s)
retrip_count:  0
resume now:    /home/day/.hermes/automation-venv/bin/python ~/.hermes/scripts/timer_breaker.py ack hermes-client-sla.timer
```

Structured event (one JSON line per open event, appended to `~/.hermes/state/timer-breaker/events.jsonl`):

```json
{
  "ts": "<RFC3339 UTC>",
  "event": "timer_breaker_open",
  "unit": "hermes-client-sla.timer",
  "scope": "user",
  "open_event_id": "hermes-client-sla.timer-1796531400",
  "failure_count": 5,
  "window_s": 600,
  "threshold": 5,
  "first_failure_at": "<RFC3339>",
  "last_failure_at": "<RFC3339>",
  "last_exit_code": 1,
  "last_error_line": "<=200 chars>",
  "retrip_count": 0,
  "cooldown_s": 1800,
  "resume_at": "<RFC3339>",
  "resume_command": "timer_breaker.py ack hermes-client-sla.timer"
}
```

A matching `timer_breaker_resumed` event is written on resume, carrying `resume_kind` (`cooldown` or `manual`), `ack_by`/`ack_reason` when manual, and `downtime_s`. One resumed notice per `open_event_id`.

## 8. Config surface

Format: **TOML** (`tomllib` is stdlib on Python ≥3.11, no new dependency; unambiguous; matches the systemd drop-in ecosystem). A YAML front-matter mirror is acceptable; the key schema below maps 1:1. Path: `~/.hermes/config/timer-breaker.toml`. Changes are picked up on the next scan pass (no restart), matching the existing collector's hot-reload behaviour.

```toml
[defaults]
threshold   = 5        # failures required to trip
window_s    = 600      # rolling window, seconds (default 10 min)
cooldown_s  = 1800     # auto-resume delay after trip (default 30 min)
scope       = "user"   # "user" | "system" (default journalctl scope)
scan_interval_s = 30   # informational; actual cadence set by hermes-timer-breaker.timer

[alert]
sink         = "telegram"   # "telegram" | "file" | "none"
lane         = "homelab"    # telegram lane (existing sink)
force_now    = true         # pass --now to telegram_notify.py
fallback_file = "~/.hermes/state/timer-breaker/alerts.log"
events_file   = "~/.hermes/state/timer-breaker/events.jsonl"

# Allowlist: if non-empty, ONLY these units are watched.
[watch]
units = [
  "hermes-kit-desktop-release.timer",
  "hermes-client-sla.timer",
  "hermes-lumara-deal-desk.timer",
  "hermes-kanban-healer.timer",
]

# Denylist: never watched; takes precedence over [watch] and over discovery.
[ignore]
units = [
  "hermes-timer-breaker.timer",   # never watch the breaker itself
]

# Per-unit overrides. window_s MUST satisfy threshold x median_interval.
[[unit]]
name      = "hermes-kit-desktop-release.timer"
threshold = 5
window_s  = 3600      # ~5 min cadence; 5 failures need ~25 min, 3600s leaves headroom
cooldown_s = 1800

[[unit]]
name      = "hermes-client-sla.timer"
threshold = 5
window_s  = 5400      # ~15 min cadence; 5 failures need ~75 min
cooldown_s = 1800

[[unit]]
name      = "hermes-lumara-deal-desk.timer"
threshold = 5
window_s  = 5400
cooldown_s = 1800

[[unit]]
name      = "hermes-kanban-healer.timer"
threshold = 5
window_s  = 10800     # ~30 min cadence; 5 failures need ~150 min (unit currently disabled)
cooldown_s = 3600

# Optional auto-discovery (default off). If on, every active user timer matching
# the pattern is watched with [defaults] threshold/window_s, minus [ignore].
[discovery]
enabled = false
pattern = "hermes-*.timer"
```

Validation rules: `threshold` positive int; `window_s`/`cooldown_s` positive int; unknown `sink` → fall back to `file` with a warning; a `[[unit]]` whose `window_s < threshold × median_interval` logs `config-cannot-trip` (Section 4). Invalid values never crash a scan pass; they fall back to `[defaults]` with a logged warning.

## 9. Recommended config for the observed case

The four timers from Section 1, with per-unit `window_s` computed as `threshold × observed_median_interval × ~1.2` so a near-100%-failure burst trips but a healthy 22% rate does not:

| unit | cadence | `threshold` | `window_s` | trips after (all-run failure) | `cooldown_s` |
|---|---|---|---|---|---|
| `hermes-kit-desktop-release.timer` | ~5 min | 5 | 3600 | ~25 min | 1800 |
| `hermes-client-sla.timer` | ~15 min | 5 | 5400 | ~75 min | 1800 |
| `hermes-lumara-deal-desk.timer` | ~15 min | 5 | 5400 | ~75 min | 1800 |
| `hermes-kanban-healer.timer` | ~30 min | 5 | 10800 | ~150 min | 3600 |

Against the observed burst, this bounds `hermes-kit-desktop-release` to ~5 failed runs + 1 alert per ~25-min window instead of 412 failures / 721 error-lines per day, and emits one consolidated alert per open event instead of a 6-hourly re-page of a stale 7-day rate. The default `window_s = 600` would **never** trip any of these (Section 1, fact 2); the per-unit overrides are the fix.

## 10. Integration with existing components

- **Alert sink:** reuse `~/.hermes/scripts/telegram_notify.py` (lane `homelab`, `--now`), which already enforces `alert_policy.py` volume control and falls back to the main chat. No new notification path. If `telegram_notify.py` is unavailable, the `file` sink (`alerts.log`) is the fallback and is documented as such.
- **Relationship to `timer_failure_alert.py`:** the two are complementary, not redundant. The failure-rate alert is a slow **trend** page (7-day rate > 20%, re-pages every 6h); the circuit breaker is a fast **burst** stopper (live window, pauses the timer, one alert per open event). The breaker does not replace the rate alert. The breaker's live window is immune to the stale-average problem that makes the rate alert keep paging after self-heal (Section 1, fact 1).
- **Self-watch:** `hermes-timer-breaker.timer` is in `[ignore]` so the breaker never watches or trips on itself.
- **Scope:** default `--user` (the observed units are user units). System units require `scope = "system"` and running the breaker with system-journal read access.

## 11. Commands the implementation runs (complete list)

Detection:
```sh
journalctl --user -u <unit>.service --after-cursor <cursor> -o json -n 500 --no-pager
journalctl --user -u <unit>.service --since "<window_start>" -o json -n 500 --no-pager   # first pass
systemctl --user show <unit>.service -p InvocationID,ActiveState,SubState,Result,ExecMainStatus
```
Pause:
```sh
systemctl --user stop <unit>.timer
systemctl --user show <unit>.timer -p ActiveState,SubState
systemctl --user list-timers <unit>.timer --no-pager
```
Resume:
```sh
systemctl --user start <unit>.timer
systemctl --user show <unit>.timer -p ActiveState,SubState
```
Alert:
```sh
/home/day/.hermes/automation-venv/bin/python ~/.hermes/scripts/telegram_notify.py --now homelab "<text>"
```
CLI / scheduling:
```sh
/home/day/.hermes/automation-venv/bin/python ~/.hermes/scripts/timer_breaker.py scan
/home/day/.hermes/automation-venv/bin/python ~/.hermes/scripts/timer_breaker.py ack <unit> [--by NAME] [--reason TEXT]
/home/day/.hermes/automation-venv/bin/python ~/.hermes/scripts/timer_breaker.py status [<unit>]
/home/day/.hermes/automation-venv/bin/python ~/.hermes/scripts/timer_breaker.py pause <unit>
/home/day/.hermes/automation-venv/bin/python ~/.hermes/scripts/timer_breaker.py resume <unit>
systemctl --user start hermes-timer-breaker.timer        # enable the breaker's own timer
```
The breaker's own user units (installed once, `Type=oneshot` service + timer):
```
hermes-timer-breaker.service  -> ExecStart=.../timer_breaker.py scan
hermes-timer-breaker.timer    -> OnBootSec=30s, OnUnitActiveSec=30s, AccuracySec=5s
```

## 12. Acceptance / test plan

- State machine: a synthetic unit reaching `threshold` in `window_s` transitions `ACTIVE→OPEN→COOLDOWN`, stops the timer, emits exactly one alert; cooldown expiry resumes to `ACTIVE` with one resumed notice; `ack` during `OPEN`/`COOLDOWN` resumes immediately; `ack` on an `ACTIVE` unit is a no-op with a clear message; a re-trip after ack creates a new `open_event_id` and a new alert.
- Detection: a single failed run emits one `Failed with result` line and is counted once; `Restart=on-failure` attempts each count once; a duplicate journal line for the same `InvocationID` collapses; a breaker restart resumes from the persisted `__CURSOR` without re-counting.
- Window storage: state file survives a breaker restart (ring, cursor, state, `open_event_id` intact); atomic write under `flock`; overlapping scans do not interleave.
- Pause: `stop` yields `ActiveState=inactive`/`SubState=dead`, timer absent from `list-timers`, `is-enabled` unchanged; the service unit is never stopped/killed.
- Resume: `start` re-arms (`active`/`waiting`); ack and cooldown cannot double-resume (both flock + re-read); resumed notice emitted at most once per `open_event_id`.
- Alert: one alert per open event; dedup key prevents re-alert while open; alert carries unit, count, window, first/last ts, last error line, resume command; delivery failure falls back to `alerts.log`.
- Config: defaults 5/600/1800 apply; per-unit overrides load; `window_s < threshold × median_interval` logs `config-cannot-trip`; invalid values fall back to defaults without crashing; `[ignore]` beats `[watch]` and discovery.
- Observed case: with the Section 9 config, a `hermes-kit-desktop-release`-style all-run-failure burst trips in ~25 min with one alert and pauses the timer; a healthy 22% rate does not trip; the stale 7-day 23.1% average alone does not trip (live window is empty).

## 13. Open questions / known trade-offs

- **Default window vs slow timers.** The required default (5/600s) only fits timers firing faster than every 2 min. The per-unit `window_s` override is mandatory for the observed slow timers; the `config-cannot-trip` guard exists precisely to surface this. A future refinement could auto-derive `window_s` from the timer's `On*Sec` so the default is cadence-aware.
- **Flat cooldown.** v1 uses a flat `cooldown_s`. A permanently-broken unit that is never acked will re-trip every `window + cooldown` cycle (bounded, but not zero). Escalating backoff (longer cooldown per `retrip_count` absent an ack) is a natural v2; `retrip_count` is already persisted to support it.
- **Cooldown default is untuned.** 1800s is a judgement call, not measured against a golden workload; the resumed-notice event exists so the owner can tune it from real traffic.
- **Journal rotation.** If the journal rotates mid-window, `--after-cursor` can lose lines; the state-poll cross-check (Section 3.3) bounds the error, and a `detection-discrepancy` event is logged rather than silently dropping counts.
- **Drift correction is one-directional.** The breaker re-stops a timer it believes is open but finds active; it does **not** auto-start a timer an operator stopped manually (that would fight the operator). Manual `resume` is the operator's path.