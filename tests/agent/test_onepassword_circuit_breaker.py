"""Tests for OnePasswordLoginBackend Paused abuse circuit breaker."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent.vault_backends.onepassword import OnePasswordLoginBackend, OnePasswordPausedError


def test_consecutive_failures_trip_paused_and_resume_clears():
    backend = OnePasswordLoginBackend({
        "service_account_token_env": "TEST_OP_SVC_UNUSED",
        "pause_after_failures": 3,
    })
    backend._service_token = "ops_test_token"

    calls = []

    def fake_run_cli(*args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=1, stdout="", stderr="permission denied")

    with (
        patch.object(backend, "_op", return_value=Path("/usr/bin/op")),
        patch("agent.vault_backends.onepassword.run_cli", side_effect=fake_run_cli),
    ):
        for _ in range(2):
            with pytest.raises(RuntimeError, match="op failed"):
                backend._run("item", "list")
        assert backend.is_paused is False

        # 3rd consecutive failure trips Paused
        with pytest.raises(OnePasswordPausedError, match="paused"):
            backend._run("item", "list")
        assert backend.is_paused is True
        assert "3 consecutive op failures" in backend.pause_reason

        # While paused, op CLI is never invoked
        count_before = len(calls)
        with pytest.raises(OnePasswordPausedError):
            backend._run("item", "list")
        assert len(calls) == count_before

    # Explicit resume restores operation and resets failure counter
    backend.resume()
    assert backend.is_paused is False
    assert backend.pause_reason == ""

    with (
        patch.object(backend, "_op", return_value=Path("/usr/bin/op")),
        patch(
            "agent.vault_backends.onepassword.run_cli",
            return_value=SimpleNamespace(returncode=0, stdout="[]", stderr=""),
        ),
    ):
        assert backend._run("item", "list") == "[]"


def test_burst_rate_limit_trips_paused():
    backend = OnePasswordLoginBackend({
        "rate_limit_calls": 3,
        "rate_limit_window_seconds": 60.0,
    })
    backend._service_token = "ops_test_token"

    with (
        patch.object(backend, "_op", return_value=Path("/usr/bin/op")),
        patch(
            "agent.vault_backends.onepassword.run_cli",
            return_value=SimpleNamespace(returncode=0, stdout="[]", stderr=""),
        ),
    ):
        for _ in range(3):
            assert backend._run("item", "list") == "[]"
        with pytest.raises(OnePasswordPausedError, match="rate limit"):
            backend._run("item", "list")
        assert backend.is_paused is True
