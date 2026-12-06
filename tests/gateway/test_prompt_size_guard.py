"""Tests for the pre-flight prompt-size guard (``gateway/prompt_size_guard.py``).

Covers the pure ``(request, limit) -> {allowed, prompt_tokens, limit, source}`` contract,
config resolution for ``gateway.max_prompt_tokens`` (default 500000), the fail-open wrapper,
the 413 rejection envelope, and the ``/v1/runs`` wiring end to end: an oversized inbound
request is rejected before run registration and before any provider dispatch, while an
in-limit request is unaffected. The boundary case (exactly at the limit is allowed) is pinned
here; the full route-by-route end-to-end matrix lands with the guard's dedicated test card.
"""

import json
import logging
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gateway.config import PlatformConfig
from gateway.prompt_size_guard import (
    DEFAULT_MAX_PROMPT_TOKENS,
    check_prompt_size,
    guard_inbound_request,
    normalize_max_prompt_tokens,
    resolve_max_prompt_tokens,
)

from tests.waiting import async_wait_until


def _msgs(n_chars: int, role: str = "user") -> list:
    return [{"role": role, "content": "x" * n_chars}]


class TestCheckPromptSize:
    """The pure (request, limit) -> verdict contract."""

    def test_exact_at_limit_is_allowed(self):
        result = check_prompt_size({"prompt_tokens": 500_000}, 500_000)
        assert result == {
            "allowed": True, "prompt_tokens": 500_000,
            "limit": 500_000, "source": "exact",
        }

    def test_one_over_limit_is_rejected(self):
        result = check_prompt_size({"prompt_tokens": 500_001}, 500_000)
        assert result["allowed"] is False
        assert result["prompt_tokens"] == 500_001

    def test_observed_offender_is_rejected(self):
        result = check_prompt_size({"prompt_tokens": 800_000}, DEFAULT_MAX_PROMPT_TOKENS)
        assert result["allowed"] is False
        assert result["prompt_tokens"] == 800_000
        assert result["limit"] == 500_000

    def test_custom_limit_is_respected(self):
        assert check_prompt_size({"prompt_tokens": 150_000}, 100_000)["allowed"] is False
        assert check_prompt_size({"prompt_tokens": 99_999}, 100_000)["allowed"] is True

    def test_none_limit_uses_default(self):
        assert check_prompt_size({"prompt_tokens": 10}, None)["limit"] == DEFAULT_MAX_PROMPT_TOKENS

    def test_usage_prompt_tokens_counts_as_exact(self):
        result = check_prompt_size({"usage": {"prompt_tokens": 600_000}}, 500_000)
        assert result["source"] == "exact"
        assert result["allowed"] is False

    def test_estimate_source_tagged_and_scales(self):
        small = check_prompt_size({"messages": _msgs(400)}, 500_000)
        assert small["source"] == "estimate"
        assert small["allowed"] is True
        big = check_prompt_size({"messages": _msgs(4_000_000)}, 500_000)
        assert big["source"] == "estimate"
        assert big["allowed"] is False
        assert big["prompt_tokens"] > 500_000

    def test_system_text_is_counted(self):
        base = check_prompt_size({"messages": _msgs(400)}, 500_000)["prompt_tokens"]
        with_system = check_prompt_size(
            {"system": "y" * 400_000, "messages": _msgs(400)}, 500_000)
        assert with_system["prompt_tokens"] > base

    def test_missing_messages_is_allowed(self):
        result = check_prompt_size({}, 500_000)
        assert result == {
            "allowed": True, "prompt_tokens": 0,
            "limit": 500_000, "source": "estimate",
        }

    @pytest.mark.parametrize("bad", [True, False, 0, -5, 2.5, "abc", "12x", []])
    def test_invalid_limit_raises(self, bad):
        with pytest.raises(ValueError):
            check_prompt_size({"prompt_tokens": 1}, bad)


class TestNormalizeAndResolve:
    @pytest.mark.parametrize(("raw", "expected"), [
        (None, 500_000), ("500000", 500_000), (" 700000 ", 700_000),
        ("", 500_000), (123_456, 123_456),
    ])
    def test_normalize_accepts(self, raw, expected):
        assert normalize_max_prompt_tokens(raw) == expected

    @pytest.mark.parametrize("bad", [True, 0, -1, 1.5, "abc", []])
    def test_normalize_rejects(self, bad):
        with pytest.raises(ValueError):
            normalize_max_prompt_tokens(bad)

    def test_resolve_absent_key_is_default(self):
        assert resolve_max_prompt_tokens({}) == DEFAULT_MAX_PROMPT_TOKENS

    def test_resolve_reads_gateway_key(self):
        assert resolve_max_prompt_tokens(
            {"gateway": {"max_prompt_tokens": 100_000}}) == 100_000

    def test_resolve_invalid_falls_back_without_raising(self):
        assert resolve_max_prompt_tokens(
            {"gateway": {"max_prompt_tokens": True}}) == DEFAULT_MAX_PROMPT_TOKENS

    def test_resolve_unreadable_config_falls_back(self, monkeypatch):
        import hermes_cli.config as config_mod

        def boom():
            raise OSError("config unreadable")

        monkeypatch.setattr(config_mod, "load_config", boom)
        assert resolve_max_prompt_tokens() == DEFAULT_MAX_PROMPT_TOKENS

    def test_resolve_loads_from_config_store(self, monkeypatch):
        import hermes_cli.config as config_mod

        monkeypatch.setattr(
            config_mod, "load_config",
            lambda: {"gateway": {"max_prompt_tokens": 42_000}})
        assert resolve_max_prompt_tokens() == 42_000


class TestGuardInboundRequest:
    def test_fail_open_when_check_raises(self, monkeypatch):
        import gateway.prompt_size_guard as mod

        def boom(request, limit):
            raise RuntimeError("estimator down")

        monkeypatch.setattr(mod, "check_prompt_size", boom)
        assert guard_inbound_request({"messages": _msgs(10)}, limit=1000) is None

    def test_rejection_logs_one_line_without_content(self, caplog):
        with caplog.at_level(logging.WARNING, logger="gateway.prompt_size_guard"):
            result = guard_inbound_request(
                {"messages": _msgs(4_000_000)}, limit=500_000, route="runs")
        assert result is not None and result["allowed"] is False
        records = [r for r in caplog.records if r.name == "gateway.prompt_size_guard"]
        assert len(records) == 1
        text = records[0].getMessage()
        assert "runs" in text
        assert "500000" in text
        assert "xxxx" not in text  # prompt content never reaches the log line

    def test_allowed_request_logs_nothing(self, caplog):
        with caplog.at_level(logging.WARNING, logger="gateway.prompt_size_guard"):
            result = guard_inbound_request(
                {"messages": _msgs(100)}, limit=500_000, route="runs")
        assert result["allowed"] is True
        assert not [r for r in caplog.records
                    if r.name == "gateway.prompt_size_guard"]


class TestRejectionResponse:
    def test_413_envelope_shape(self):
        from gateway.platforms.api_server import _prompt_size_rejection_response

        check = {"allowed": False, "prompt_tokens": 800_000,
                 "limit": 500_000, "source": "estimate"}
        response = _prompt_size_rejection_response(check, route="runs")
        assert response.status == 413
        error = json.loads(response.text)["error"]
        assert error["code"] == "prompt_too_large"
        assert error["prompt_tokens"] == 800_000
        assert error["limit"] == 500_000
        assert error["excess_tokens"] == 300_000
        assert error["token_source"] == "estimate"
        assert error["hint"] == "chunk the prompt and retry"


def _make_adapter():
    from gateway.platforms.api_server import APIServerAdapter

    return APIServerAdapter(PlatformConfig(enabled=True, extra={}))


def _create_runs_app(adapter) -> web.Application:
    # client_max_size mirrors production (MAX_REQUEST_BYTES = 10 MB in api_server.py) so the
    # oversized body reaches the prompt-size guard instead of tripping aiohttp's 1 MB default.
    app = web.Application(client_max_size=10_000_000)
    app["api_server_adapter"] = adapter
    app.router.add_post("/v1/runs", adapter._handle_runs)
    return app


class TestRunsWiringNoProviderCall:
    """The /v1/runs request path: rejection happens before dispatch; in-limit requests
    proceed exactly as before."""

    @pytest.mark.asyncio
    async def test_oversized_prompt_rejected_before_dispatch(self):
        adapter = _make_adapter()
        app = _create_runs_app(adapter)
        async with TestClient(TestServer(app)) as cli:
            with patch(
                "gateway.platforms.api_server_runs._execute_run",
                new_callable=AsyncMock,
            ) as mock_exec, patch.object(adapter, "_create_agent") as mock_create:
                resp = await cli.post("/v1/runs", json={"input": "x" * 4_000_000})
                assert resp.status == 413
                error = (await resp.json())["error"]
                assert error["code"] == "prompt_too_large"
                assert error["limit"] == 500_000
                assert error["prompt_tokens"] > 500_000
                assert error["excess_tokens"] == error["prompt_tokens"] - 500_000
                assert error["token_source"] == "estimate"
                mock_exec.assert_not_awaited()
                mock_create.assert_not_called()
        assert adapter._run_streams == {}
        assert adapter._run_owners == {}

    @pytest.mark.asyncio
    async def test_prompt_under_limit_still_dispatches(self):
        adapter = _make_adapter()
        app = _create_runs_app(adapter)
        async with TestClient(TestServer(app)) as cli:
            with patch(
                "gateway.platforms.api_server_runs._execute_run",
                new_callable=AsyncMock,
            ) as mock_exec:
                resp = await cli.post("/v1/runs", json={"input": "hello"})
                assert resp.status == 202
                data = await resp.json()
                assert data["run_id"].startswith("run_")
                # registered synchronously -> the guard let it through
                assert data["run_id"] in adapter._run_streams
                await async_wait_until(lambda: mock_exec.await_count == 1)