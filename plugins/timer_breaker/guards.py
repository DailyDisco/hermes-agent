"""Startup guardrails: refuse clearly when there is no path to systemctl.

Task guardrail for the detection half: the breaker must never half-run against
a scope it cannot reach. ``privileges_error`` returns a clear refusal message
when this process has no way to talk to the target systemd manager, or None
when it may proceed.

Paths considered:

* root (euid 0): can reach both user and system managers.
* user scope: the caller's D-Bus user session (``DBUS_SESSION_BUS_ADDRESS``,
  or the ``bus`` socket under ``XDG_RUNTIME_DIR``). This is the polkit-less
  path a oneshot under the owner's login session has.
* system scope without root: a oneshot has no polkit agent to authorize an
  interactive prompt, so an unprivileged ``systemctl --system`` would just
  fail; we refuse up front instead.
"""

import os


def privileges_error(scope: str = "user") -> str | None:
    """Return a refusal message for ``scope``, or None when allowed."""
    if scope not in ("user", "system"):
        return (
            f"refusing to run: unknown systemd scope {scope!r}; "
            "expected 'user' or 'system'"
        )
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return None
    if scope == "system":
        return (
            "refusing to run: system-scope systemctl needs root and this "
            "process is not root (no polkit agent in a oneshot to authorize "
            "an unprivileged prompt); run the breaker as root or set "
            "scope = \"user\" for the watched units"
        )
    if os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        return None
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg and os.path.exists(os.path.join(xdg, "bus")):
        return None
    return (
        "refusing to run: no user D-Bus session (DBUS_SESSION_BUS_ADDRESS "
        "unset and no $XDG_RUNTIME_DIR/bus socket); systemctl --user cannot "
        "reach the user manager. Run the breaker inside the owner's login "
        "session or as root"
    )


def first_refusal(scopes) -> str | None:
    """Check every scope a pass will touch; return the first refusal."""
    for scope in scopes:
        error = privileges_error(scope)
        if error:
            return error
    return None


def is_watched(cfg, unit: str) -> bool:
    """Allowlist membership: [ignore] beats [watch]; empty [watch] = overrides."""
    from config import watched_units

    return unit in watched_units(cfg)