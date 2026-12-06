"""Test setup for the timer-breaker plugin modules.

The plugin uses bare inter-module imports (``timer_breaker.py`` inserts its
own directory on ``sys.path``), so tests do the same and import
``detection``/``actions``/``config``/... as top-level modules.
"""

import sys
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "timer_breaker"
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))


@pytest.fixture(autouse=True)
def _grant_user_bus(monkeypatch):
    """Default: pretend we have a user D-Bus session so privilege checks pass."""
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1000/bus")