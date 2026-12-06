"""TOML config loader for the timer circuit breaker (spec Section 8).

Schema: ~/.hermes/config/timer-breaker.toml, stdlib tomllib (Python >= 3.11).
Invalid values never crash a pass: they fall back to [defaults] with a
warning recorded in Config.warnings.
"""

import os
import tomllib

DEFAULT_CONFIG_PATH = "~/.hermes/config/timer-breaker.toml"
DEFAULT_STATE_DIR = "~/.hermes/state/timer-breaker"

DEFAULT_DEFAULTS = {
    "threshold": 5,
    "window_s": 600,
    "cooldown_s": 1800,
    "scope": "user",
    "scan_interval_s": 30,
}

DEFAULT_ALERT = {
    "sink": "telegram",  # "telegram" | "file" | "none"
    "lane": "homelab",
    "force_now": True,
    "fallback_file": DEFAULT_STATE_DIR + "/alerts.log",
    "events_file": DEFAULT_STATE_DIR + "/events.jsonl",
}

VALID_SINKS = ("telegram", "file", "none")


class Config:
    def __init__(self):
        self.defaults = dict(DEFAULT_DEFAULTS)
        self.alert = dict(DEFAULT_ALERT)
        self.watch_units = []
        self.ignore_units = []
        self.unit_overrides = {}  # name -> {threshold, window_s, cooldown_s, scope?}
        self.discovery = {"enabled": False, "pattern": "hermes-*.timer"}
        self.warnings: list = []
        self.path: str | None = None


def _positive_int(value, name, fallback, warnings):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        warnings.append(f"config: {name}={value!r} invalid; using default {fallback}")
        return fallback
    return value


def load_config(path=None):
    """Load the TOML config. A missing file yields pure defaults."""
    cfg = Config()
    cfg.path = os.path.expanduser(path or os.environ.get(
        "TIMER_BREAKER_CONFIG", DEFAULT_CONFIG_PATH))
    if not os.path.isfile(cfg.path):
        return cfg
    try:
        with open(cfg.path, "rb") as fh:
            raw = tomllib.load(fh)
    except (tomllib.TOMLDecodeError, OSError) as error:
        cfg.warnings.append(f"config: cannot parse {cfg.path} ({error}); using defaults")
        return cfg

    defaults = raw.get("defaults", {})
    if not isinstance(defaults, dict):
        defaults = {}
        cfg.warnings.append("config: [defaults] not a table; using defaults")
    cfg.defaults["threshold"] = _positive_int(
        defaults.get("threshold", 5), "defaults.threshold", 5, cfg.warnings)
    cfg.defaults["window_s"] = _positive_int(
        defaults.get("window_s", 600), "defaults.window_s", 600, cfg.warnings)
    cfg.defaults["cooldown_s"] = _positive_int(
        defaults.get("cooldown_s", 1800), "defaults.cooldown_s", 1800, cfg.warnings)
    scope = defaults.get("scope", "user")
    if scope not in ("user", "system"):
        cfg.warnings.append(f"config: defaults.scope={scope!r} invalid; using 'user'")
        scope = "user"
    cfg.defaults["scope"] = scope

    alert = raw.get("alert", {})
    if isinstance(alert, dict):
        sink = alert.get("sink", "telegram")
        if sink not in VALID_SINKS:
            cfg.warnings.append(
                f"config: alert.sink={sink!r} unknown; falling back to 'file'")
            sink = "file"
        cfg.alert["sink"] = sink
        cfg.alert["lane"] = alert.get("lane", "homelab")
        cfg.alert["force_now"] = bool(alert.get("force_now", True))
        cfg.alert["fallback_file"] = os.path.expanduser(
            alert.get("fallback_file", DEFAULT_ALERT["fallback_file"]))
        cfg.alert["events_file"] = os.path.expanduser(
            alert.get("events_file", DEFAULT_ALERT["events_file"]))

    watch = raw.get("watch", {})
    if isinstance(watch, dict):
        cfg.watch_units = [str(u) for u in watch.get("units", [])]
    ignore = raw.get("ignore", {})
    if isinstance(ignore, dict):
        cfg.ignore_units = [str(u) for u in ignore.get("units", [])]

    for entry in raw.get("unit", []):
        if not isinstance(entry, dict) or "name" not in entry:
            cfg.warnings.append("config: [[unit]] entry without name; skipped")
            continue
        name = str(entry["name"])
        override = {}
        if "threshold" in entry:
            override["threshold"] = _positive_int(
                entry["threshold"], f"unit[{name}].threshold",
                cfg.defaults["threshold"], cfg.warnings)
        if "window_s" in entry:
            override["window_s"] = _positive_int(
                entry["window_s"], f"unit[{name}].window_s",
                cfg.defaults["window_s"], cfg.warnings)
        if "cooldown_s" in entry:
            override["cooldown_s"] = _positive_int(
                entry["cooldown_s"], f"unit[{name}].cooldown_s",
                cfg.defaults["cooldown_s"], cfg.warnings)
        if entry.get("scope") in ("user", "system"):
            override["scope"] = entry["scope"]
        cfg.unit_overrides[name] = override

    discovery = raw.get("discovery", {})
    if isinstance(discovery, dict):
        cfg.discovery = {
            "enabled": bool(discovery.get("enabled", False)),
            "pattern": discovery.get("pattern", "hermes-*.timer"),
        }
    return cfg


def unit_settings(cfg, unit):
    """Merged per-unit settings: [defaults] overridden by the [[unit]] entry."""
    settings = dict(cfg.defaults)
    settings.update(cfg.unit_overrides.get(unit, {}))
    return settings


def watched_units(cfg):
    """Allowlist resolution: [ignore] beats [watch]; empty [watch] = all seen."""
    units = list(cfg.watch_units)
    if not units:
        units = list(cfg.unit_overrides.keys())
    ignored = set(cfg.ignore_units)
    return [u for u in units if u not in ignored]