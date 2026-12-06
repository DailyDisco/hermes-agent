# Runbook: systemd timer circuit breaker

Host: `ai-agent` (user scope, `loginctl enable-linger day`).
Validated live 2026-12-06 (task t_0c62b384). Spec:
`docs/design/timer-circuit-breaker.md` (commit 2eec77369dc). Implementation:
`plugins/timer_breaker/` (commits 6c371ad5610 + 54cfe94f8f9).

## What the breaker does

Watches the failure journals of allowlisted systemd timers. When a unit logs
`threshold` (default 5) `Failed with result` events inside its rolling
`window_s`, the breaker:

1. Stops the **timer** (`systemctl --user stop <unit>.timer`; the service unit
   is never stopped or killed; `is-enabled` is unchanged).
2. Emits **one consolidated alert** per open event (dedup key
   `unit + open_event_id`; repeated passes while open never re-alert).
3. Auto-resumes after `cooldown_s` (default 1800), or immediately on manual
   ack. Resume clears the failure ring and emits one resumed notice.

State machine: `ACTIVE -> OPEN -> COOLDOWN -> ACTIVE`, plus a `MANUAL_ACK`
short-circuit. Re-trip after resume creates a new `open_event_id` and one new
alert (`retrip_count` increments).

It is complementary to `timer_failure_alert.py` (7-day rate page, re-pages
every 6h): the rate alert is a slow trend signal, the breaker is a fast burst
stopper. The breaker does not replace it (see Known follow-ups: the rate
alert's stale-window behavior needs its own fix).

## Live topology

| Piece | Path |
|---|---|
| Scan timer (user) | `~/.config/systemd/user/hermes-timer-breaker.timer` (every 30s, enabled) |
| Scan service (user) | `~/.config/systemd/user/hermes-timer-breaker.service` (oneshot) |
| Config (TOML, hot-reloaded each pass) | `~/.hermes/config/timer-breaker.toml` |
| State (authoritative) | `~/.hermes/state/timer-breaker/state.json` |
| Structured events | `~/.hermes/state/timer-breaker/events.jsonl` |
| Alert fallback (only on delivery failure) | `~/.hermes/state/timer-breaker/alerts.log` |
| CLI wrapper | `~/.hermes/scripts/timer_breaker.py` |
| Python | `/home/day/.hermes/automation-venv/bin/python` (3.12) |

Watched units (2026-12-06): `hermes-kit-desktop-release.timer` (window 3600),
`hermes-client-sla.timer` (5400), `hermes-lumara-deal-desk.timer` (5400),
`hermes-kanban-healer.timer` (10800, unit currently disabled). Per-unit
`window_s` overrides are mandatory: these timers fire every 5-30 min, so the
default 5-in-600s can never trip them.

Alert sink: `telegram_notify.py --now homelab`. The existing volume policy
classifies these as non-critical, so they land in the 30-minute digest spool
rather than as instant pages; `delivered_via: telegram` in events.jsonl means
the sink accepted the alert (rc=0 covers sent/muted/digested). Delivery
failure falls back to `alerts.log` and is never silently dropped.

## Reading state

```sh
P=/home/day/.hermes/automation-venv/bin/python
$P ~/.hermes/scripts/timer_breaker.py status              # all units
$P ~/.hermes/scripts/timer_breaker.py status <unit> --json
```

Per unit in `state.json` (and mirrored by `status`):

- `state`: `ACTIVE` / `OPEN` / `COOLDOWN`
- `open_event_id`, `tripped_at`, `resume_at`, `resume_kind`, `resumed_at`
- `failures` ring: `{invocation_id, ts, exit_code, error_line}` per event,
  pruned to `window_s` on every pass
- `cursor`: last processed journal cursor (incremental scan; never re-counts)
- `alerted_event_id` / `resumed_notified_event_id`: dedup keys
- `retrip_count`, `ack_by` / `ack_at` / `ack_reason`

Human-readable trail: `events.jsonl` (one JSON line per open/resume event),
scan-pass logs in `journalctl --user -u hermes-timer-breaker.service`
(`event=failures-added`, `event=trip`, `event=dry-run`, resume lines).

## Manual ack (resume now)

```sh
$P ~/.hermes/scripts/timer_breaker.py ack <unit> [--by NAME] [--reason TEXT]
```

Resumes an OPEN/COOLDOWN unit immediately, records ack metadata, emits one
resumed notice (`resume_kind=manual`). On a unit that is not open: clear
no-op, exit 0, no state change. Ack and cooldown auto-resume cannot race into
a double-resume (flock + state guard, re-read under lock).

Manual pause/resume without ack metadata (pause emits no alert):

```sh
$P ~/.hermes/scripts/timer_breaker.py pause <unit>
$P ~/.hermes/scripts/timer_breaker.py resume <unit>
```

## Adding or removing a unit

Edit `~/.hermes/config/timer-breaker.toml`; the next scan pass (<=30s) picks
it up, no restart needed:

1. Add the unit to `[watch].units` (when `[watch]` is non-empty it is an
   allowlist: unlisted units are not watched).
2. Add a `[[unit]]` block with `name`, `threshold`, `window_s`, `cooldown_s`
   (and `scope = "system"` only for system units, which need root).
3. Sizing rule: `window_s >= threshold x median_trigger_interval` (with
   ~20% headroom). A window too small for the cadence logs a
   `config-cannot-trip` warning and the unit is effectively unmonitored.
   Example for a 15-min timer: `threshold = 5`, `window_s = 5400`.
4. `[ignore].units` always beats `[watch]` and discovery (the breaker's own
   timer is listed there so it never watches itself).

Removal: delete the `[watch]` entry and the `[[unit]]` block. The state.json
entry becomes inert but stays; if the unit was OPEN at removal time, clear its
state entry too (see rollback), otherwise every pass logs
`resume failed: ... Unit not found` while the cooldown retry loop runs.

## Disabling the breaker

Stop scheduling (keeps config/state for re-enable):

```sh
systemctl --user stop hermes-timer-breaker.timer
systemctl --user disable hermes-timer-breaker.timer
```

Or watch nothing: empty `[watch].units` (and leave `[discovery].enabled`
false). Manual CLI (`ack`/`status`) keeps working regardless.

## Rollback (full removal)

```sh
# 1. Re-enable any timer the breaker paused (check status/state.json first):
systemctl --user start <unit>.timer        # for each unit with state OPEN/COOLDOWN
# 2. Stop the breaker:
systemctl --user stop hermes-timer-breaker.timer
systemctl --user disable hermes-timer-breaker.timer
# 3. Remove state (history lives in events.jsonl / journal if you want it):
rm -f ~/.hermes/state/timer-breaker/state.json
# 4. Remove the units:
rm ~/.config/systemd/user/hermes-timer-breaker.{service,timer}
systemctl --user daemon-reload
# 5. Optionally remove the wrapper and config:
rm ~/.hermes/scripts/timer_breaker.py ~/.hermes/config/timer-breaker.toml
```

Rollback is fully reversible: pause is `stop` (never `mask`), so `start`
re-arms any timer; `is-enabled` was never changed by a trip.

## Troubleshooting

| Symptom (journal / events) | Meaning | Action |
|---|---|---|
| `config-cannot-trip` warning | `window_s` too small for the unit's cadence | Raise `window_s` per sizing rule |
| `detection-discrepancy` | journal scan vs `systemctl show` disagree (e.g. rotation) | Counts use the union; check journal retention |
| `alert-delivery-failed` + `alerts.log` entry | telegram sink rejected the text | Alert text is in `alerts.log`; check `telegram_notify.py`/token |
| `resume failed: ... Unit <x> not found` | state entry outlived its unit (removed while OPEN) | Clear the state entry or the state file |
| Config parse warning | bad TOML value | Pass falls back to `[defaults]`; fix the file |
| Breaker itself failing | check `systemctl --user status hermes-timer-breaker.service` | It is in `[ignore]`, so it never trips on itself |

Privileges: user-scope scans need the owner's D-Bus session
(`DBUS_SESSION_BUS_ADDRESS` or `$XDG_RUNTIME_DIR/bus`); system scope needs
root. The oneshot under the user manager has both paths available.

## Validated evidence (2026-12-06, task t_0c62b384)

Baseline (journalctl user journal, captured 2026-12-06T04:44:51Z;
workspace `baseline.json`; cross-checked against
`~/.hermes/plugin-data/hermes-evolve/analytics.db` `systemd_units`):

| unit | 7d runs | 7d fails | 7d rate | 24h fails | failure episode |
|---|---|---|---|---|---|
| hermes-kit-desktop-release | 1729 | 397 | 23.0% | 0 | 11-29T14:19Z->12-01T08:38Z (two episodes, 80+317) |
| hermes-client-sla | 581 | 129 | 22.2% | 0 | 12-01T00:09Z->12-02T08:14Z |
| hermes-lumara-deal-desk | 581 | 129 | 22.2% | 0 | 12-01T00:08Z->12-02T08:12Z |
| hermes-kanban-healer | 232 | 64 | 27.6% | 0 (timer disabled) | 12-01T00:23Z->12-02T07:56Z |

The burst ended naturally before the breaker was deployed (last failure
2026-12-02T08:14Z); the 22-27% figures are the stale 7-day rolling window
draining. Peak day 2026-12-01 carried 1201 error-ish journal lines across the
four units (721 from kit-desktop-release alone; spec Section 1). Post-change
24h: 0 failures on all four. A dry-run scan against the four real units trips
nothing (live window empty), proving stale 7-day rates cannot false-trip the
breaker.

End-to-end demonstration (throwaway `tb-validate-demo.timer`, 15s cadence,
threshold 5 / window 120s / cooldown 90s, through the installed breaker
service and production config path):

| time (UTC) | event | evidence |
|---|---|---|
| 04:48:49 | dry-run: `would_action=trip failures=6`, no state, no systemctl | `dryrun-scan-demo.log` |
| 04:48:59 | real trip #1: 7 failures, ACTIVE->OPEN, timer stopped (`inactive/dead`, absent from `list-timers`), ONE alert `delivered_via=telegram` | `event=trip`, `timer_breaker_open` in events.jsonl |
| 04:49:29, 04:49:59 | passes while OPEN: no re-alert, timer stays stopped | journal (quiet), events.jsonl unchanged |
| 04:50:31 | cooldown auto-resume: downtime 91s, ring cleared, ONE resumed notice (`resume_kind=cooldown`) | `timer_breaker_resumed` |
| 04:51:34 | re-trip: `retrip_count=1`, NEW `open_event_id`, exactly ONE new alert | second `timer_breaker_open` |

Totals: 12 failed runs -> 2 open events -> exactly 2 alerts + 1 resumed
notice. Compare the pre-breaker model: 719 failures over ~42h during the real
burst, ~1200 error lines/day at peak, per-failure journal noise, plus the 6h
stale-rate re-page. Alert volume collapses to one per open event.

Cleanup after the demo: throwaway units removed (`LoadState=not-found`,
`ActiveState=inactive`), config entries removed, dead state entry cleared
(backup `state-before-demo-cleanup.json`); breaker timer left enabled and
watching the four real units, all `ACTIVE`, all passes clean.

## Known follow-ups (need real fixes, not the breaker)

1. **Unresolved burst root cause (2026-11-29 -> 12-02).** kit-desktop-release
   failures show Python tracebacks (`io.open`) plus
   `lumara-command-center: publish failed: Command '... build_frontends.py ...'
   returned non-zero exit status 1`; client-sla / lumara-deal-desk /
   kanban-healer failed with exit-code but no stderr in the journal (app logs
   live elsewhere). All four recovered by 2026-12-02 ~08:14Z with no
   documented fix. The breaker bounds recurrence; it does not fix the
   underlying publish/sentinel failures.
2. **`timer_failure_alert.py` stale-window re-page.** Its state still lists
   client-sla, kit-desktop-release and lumara-deal-desk as over the 20% 7-day
   rate (last page 2026-12-06T02:24Z) four days after the burst ended. The
   rolling average needs a decay/reset on recovery, otherwise it keeps paging
   every 6h alongside the breaker.
3. **`hermes-kanban-healer.timer` is disabled.** Decide: re-enable (it is in
   the watch config but inert while disabled) or drop it from `[watch]`.
4. **`hermes-timer-failure-alert.service` failed 3x in 7d** (the alert service
   itself). Worth a look before relying on it.
5. Informational, below loop threshold (no action unless they spike):
   proton-bridge-tunnel 42 fails/7d, hermes-model-gateway-codex-health 39,
   hermes-bounty-research 10, model-provider-health 8.
6. Cosmetic: the resume-failure message double-appends `.timer`
   (`tb-validate-demo.timer.timer`) in `actions.py`.