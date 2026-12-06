# Runbook: hermes-kit-desktop-release timer (ai-agent)

Host: `ai-agent`, user scope (`loginctl enable-linger day`). There is **no
system-scope unit**; older notes that use `sudo` / `systemctl` (no `--user`)
do not apply here.

Sibling runbook: `docs/runbooks/timer-circuit-breaker.md` (the breaker watches
this unit). Host log entry: `agent-config/hosts/ai-agent/CURRENT.md`.

## What the timer does

- `hermes-kit-desktop-release.timer` triggers `hermes-kit-desktop-release.service`
  (Type=oneshot).
- The service runs `publish_desktop.py --all` from
  `~/projects/hermes-command-kit`.
- Purpose: for each of 12 allowlisted plugin checkouts, stage/build the
  desktop + WEB bundles, run the `tests/test_ui.mjs` gate, publish to
  `~/.local/share/hermes-command-kit/desktop-releases/<id>/current`, then
  best-effort POST to the local dashboard (`127.0.0.1:9119`) to rescan plugins.
- **Fingerprint guard:** when sources and release pointers are unchanged the run
  short-circuits, logs `decision=skip`, and exits 0. A full build/publish (and
  its real exit code) only happens when something actually changed. So "healthy"
  usually means "nothing to publish", not "builds re-ran".

## Where things live

| Piece | Path |
|---|---|
| Timer unit | `~/.config/systemd/user/hermes-kit-desktop-release.timer` |
| Cadence drop-in | `~/.config/systemd/user/hermes-kit-desktop-release.timer.d/20-cadence.conf` |
| Service unit | `~/.config/systemd/user/hermes-kit-desktop-release.service` |
| Trigger script | `~/projects/hermes-command-kit/scripts/publish_desktop.py` |
| Repo unit copies | `~/projects/hermes-command-kit/systemd/` |
| Guard state | `~/.local/state/hermes-kit-desktop-release/guard-state.json` |
| Last fingerprint | `~/.local/state/hermes-kit-desktop-release/last-fingerprint` |

The repo copy `systemd/hermes-kit-desktop-release.timer` still carries the OLD
`OnActiveSec=1min` / `OnUnitInactiveSec=5min` base cadence. The live 15-minute
cadence comes from the `20-cadence.conf` drop-in, which resets the base list
settings with empty assignments and sets `OnCalendar=*:0/15`. **Removing the
drop-in reverts to the ~6-minute cadence, not to disabled.**

## Why 15 minutes

- Old base cadence (`OnActiveSec=1min` + `OnUnitInactiveSec=5min`, +25s jitter)
  fired about every 5.8 min: roughly **240 runs/day**.
- New cadence `OnCalendar=*:0/15` = **96 runs/day**.
- A release check does not need minute-level granularity; 15 minutes cuts journal
  noise and host load by ~60% while still catching a release within a quarter
  hour. `Persistent=false` avoids replaying missed runs as a burst after
  downtime, and `RandomizedDelaySec=60` spreads the load instead of a
  thundering herd on the quarter-hour boundary.

## Enable / disable / trigger

```sh
# status
systemctl --user status  hermes-kit-desktop-release.timer
systemctl --user list-timers hermes-kit-desktop-release.timer

# stop scheduling, keep the unit for re-enable
systemctl --user disable --now hermes-kit-desktop-release.timer

# re-enable
systemctl --user enable --now hermes-kit-desktop-release.timer

# single manual run (useful to test the script without waiting)
systemctl --user start hermes-kit-desktop-release.service
```

## What a healthy run looks like

`journalctl --user -u hermes-kit-desktop-release.service`:

```
<ts> systemd[...]: Starting hermes-kit-desktop-release.service ...
<ts> python3[...]: <stamp> hermes-kit-desktop-release: decision=skip reason=sources and release pointers unchanged; last run verified this state
<ts> systemd[...]: Finished hermes-kit-desktop-release.service ...
```

- Every run prints exactly one `decision=<skip|success|work|fail> reason=...`
  line and ends with `Finished` (exit 0), never `Failed with result`.
- `guard-state.json` shows `"result": "ok"`.
- A genuine failure shows `Failed with result 'exit-code'` plus a
  `decision=fail` / traceback line. Investigate the failure mode; **do not
  silently re-disable** the timer.

## Before / after (baseline vs 15-minute cadence)

**Before** (~6-min cadence, journal 7-day window, captured 2026-12-06):
~1729-1741 runs, ~397-403 failures (~23%), all in two already-fixed root-cause
classes: 386 `FileNotFoundError` (missing plugin sources
`lumara-command-center/src/views/company.js`, `hermes-bot-fleet/src/shell_ux.js`)
and 56 `AssertionError` (stale `hermes-evolve/tests/test_ui.mjs`). **Every
failure ended 2026-12-01T08:38:37Z.** Two earlier claims were false: "zero
output" (each run logs a `decision=` line) and "a gateway slot is consumed every
6 minutes" (this is a local user timer; it makes no Hermes gateway calls, the
only network probe is a best-effort POST to the local dashboard).

**After** (15-min cadence, re-enabled 2026-12-06T05:23:25Z):
- `Failed with result` count since 2026-12-01T09:00Z: **0**.
- First scheduled run 2026-12-06T05:30:51Z: `decision=skip`, exit 0.
- Cadence verified at runtime: `TimersCalendar={ OnCalendar=*-*-* *:00/15:00 }`,
  `UnitFileState=enabled`, `ActiveState=active`.
- The full ~96-runs/24h count accrues by **2026-12-07T05:23Z**; see the check
  below.

### 24h clean-run check

```sh
J='journalctl --user -u hermes-kit-desktop-release.service --since -24h --no-pager'
eval $J | grep -c 'Starting hermes-kit-desktop-release.service'  # expect ~96
eval $J | grep -c 'Failed with result'                           # expect 0
eval $J | grep -c 'decision='                                    # == run count (non-empty output every run)
```

Caveat: the naive `grep -ciE 'error|fail|403'` can return a false positive from
a git SHA that happens to contain `403` (e.g. `...b0c403c...`). Count
`Failed with result` or eyeball the `decision=` lines instead.

## Rollback

- Back to the ~6-minute cadence: `rm
  ~/.config/systemd/user/hermes-kit-desktop-release.timer.d/20-cadence.conf` +
  `systemctl --user daemon-reload` (this re-enables the old cadence, it does not
  disable the timer).
- Full stop: `systemctl --user disable --now hermes-kit-desktop-release.timer`.

## Monitoring interactions

- `hermes-timer-breaker` watches this unit (`window_s=3600`); a burst of failures
  stops the timer and emits one consolidated alert. See
  `docs/runbooks/timer-circuit-breaker.md`.
- `timer_failure_alert.py`'s 7-day rate can keep re-paging on the stale
  Nov-29→Dec-1 window until ~2026-12-08 as it drains. That is the stale window
  emptying, not a new failure; confirm with the `Failed with result` count above
  before acting.