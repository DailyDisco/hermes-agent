"""Tests for the systemd timer circuit breaker plugin (plugins/timer_breaker).

Coverage maps to the task acceptance criteria:
* window rollover + exactly-5 boundary  -> test_detection.py
* restart-from-state-file + dry-run     -> test_persistence.py
* CLI wiring, ack no-op, cooldown resume -> test_cli.py
"""