"""Telemetry contracts for prompt-size guard rejections (``gateway/prompt_size_guard.py``).

Pins the acceptance criteria of the rejection-telemetry work:

* every rejection emits ONE machine-parseable single-line JSON record carrying
  timestamp, route, request/job id, caller identity, model, prompt_tokens, limit,
  token-count source (exact|estimate) — and never prompt content;
* ``gateway_prompt_rejections_total`` (labeled by caller and model) increments
  EXACTLY once per rejection and never for in-limit requests;
* the emitted lines support one grouped-by-caller query over a time window;
* the labeled counter is served through ``_api_server_status_payload``
  (``/health/detailed``) so rejection rate per caller is graphable.
"""

import json
import logging
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import gateway.prompt_size_guard as guard_mod
from gateway.config import PlatformConfig
from gateway.prompt_size_guard import (
    REJECTION_METRIC_NAME,
    caller_identity,
    format_rejection_metrics_prometheus,
    guard_inbound_request,
    record_rejection,
    rejection_context,
    rejection_metric_snapshot,
)
from tests.waiting import async_wait_until

GUARD_LOGGER = "gateway.prompt_size_guard"


def _msgs(n_chars: int, role: str = "user") -> list:
    return [{"role": role, "content": "x" * n_chars}]


@pytest.fixture(autouse=True)
def _clean_counter_registry():
    """The counter registry is process-global: isolate every test from the others."""
    with guard_mod._rejection_counts_lock:
        guard_mod._rejection_counts.clear()
    yield
    with guard_mod._rejection_counts_lock:
        guard_mod._rejection_counts.clear()


def _total() -> int:
    return sum(row["count"] for row in rejection_metric_snapshot())


class TestRejectionLogLine:
    """The structured event: one single-line JSON record per rejection."""

    def test_rejection_emits_single_line_json_with_all_required_fields(self, caplog):
        context = rejection_context(
            {"peer_ip": "10.0.0.9", "user_agent": "test-client/1.0"},
            request_id="run_abc123", model="qwen3-coder", profile="default")
        with caplog.at_level(logging.WARNING, logger=GUARD_LOGGER):
            result = guard_inbound_request(
                {"messages": _msgs(4_000_000)}, limit=500_000,
                route="runs", context=context)
        assert result is not None and result["allowed"] is False
        records = [r for r in caplog.records if r.name == GUARD_LOGGER]
        assert len(records) == 1
        raw = records[0].getMessage()
        assert "\n" not in raw  # one line, machine-parseable
        payload = json.loads(raw)
        assert payload["event"] == "prompt_size_rejection"
        assert payload["route"] == "runs"
        assert payload["request_id"] == "run_abc123"
        assert payload["caller"] == "10.0.0.9"
        assert payload["model"] == "qwen3-coder"
        assert payload["profile"] == "default"
        assert payload["user_agent"] == "test-client/1.0"
        assert payload["limit"] == 500_000
        assert payload["prompt_tokens"] > 500_000
        assert payload["excess_tokens"] == payload["prompt_tokens"] - 500_000
        assert payload["token_source"] == "estimate"
        # Timestamp is ISO-8601 UTC, string-sortable for window queries.
        datetime.fromisoformat(payload["timestamp"])
        assert payload["timestamp"].endswith("Z")

    def test_log_line_never_carries_prompt_content(self, caplog):
        with caplog.at_level(logging.WARNING, logger=GUARD_LOGGER):
            guard_inbound_request(
                {"messages": _msgs(4_000_000)}, limit=500_000, route="runs",
                context={"caller": "10.0.0.9", "model": "m"})
        raw = next(r.getMessage() for r in caplog.records if r.name == GUARD_LOGGER)
        assert "xxxx" not in raw

    def test_unknown_context_keys_are_dropped_from_the_line(self, caplog):
        # Whitelist contract: even a caller that passes prompt content in the context
        # cannot leak it into the log line.
        with caplog.at_level(logging.WARNING, logger=GUARD_LOGGER):
            guard_inbound_request(
                {"messages": _msgs(4_000_000)}, limit=500_000, route="runs",
                context={"caller": "c1", "model": "m1",
                         "prompt_content": "SECRET-PROMPT-BODY"})
        raw = next(r.getMessage() for r in caplog.records if r.name == GUARD_LOGGER)
        assert "SECRET-PROMPT-BODY" not in raw

    def test_rejection_without_context_still_emits_required_fields(self, caplog):
        with caplog.at_level(logging.WARNING, logger=GUARD_LOGGER):
            guard_inbound_request(
                {"messages": _msgs(4_000_000)}, limit=500_000, route="chat_completions")
        payload = json.loads(
            next(r.getMessage() for r in caplog.records if r.name == GUARD_LOGGER))
        assert payload["caller"] == "unknown"
        assert payload["model"] == "unknown"
        assert payload["route"] == "chat_completions"
        assert payload["limit"] == 500_000
        # Uniform key set: the id key is always present, empty when the route has none.
        assert payload["request_id"] == ""

    def test_allowed_request_emits_nothing(self, caplog):
        with caplog.at_level(logging.WARNING, logger=GUARD_LOGGER):
            guard_inbound_request(
                {"messages": _msgs(100)}, limit=500_000, route="runs",
                context={"caller": "c", "model": "m"})
        assert not [r for r in caplog.records if r.name == GUARD_LOGGER]
        assert rejection_metric_snapshot() == []

    def test_fail_open_emits_nothing(self, caplog, monkeypatch):
        def boom(request, limit):
            raise RuntimeError("estimator down")

        monkeypatch.setattr(guard_mod, "check_prompt_size", boom)
        with caplog.at_level(logging.WARNING, logger=GUARD_LOGGER):
            assert guard_inbound_request({"messages": _msgs(10)}, limit=1000) is None
        assert not [r for r in caplog.records
                    if r.name == GUARD_LOGGER and "prompt_size_rejection" in r.getMessage()]
        assert rejection_metric_snapshot() == []

    def test_exact_source_is_tagged_on_the_line(self, caplog):
        with caplog.at_level(logging.WARNING, logger=GUARD_LOGGER):
            guard_inbound_request(
                {"prompt_tokens": 800_000}, limit=500_000, route="responses",
                context={"caller": "c", "model": "m"})
        payload = json.loads(
            next(r.getMessage() for r in caplog.records if r.name == GUARD_LOGGER))
        assert payload["token_source"] == "exact"
        assert payload["route"] == "responses"


class TestCallerIdentity:
    def test_named_principal_wins(self):
        assert caller_identity(
            {"peer_principal": "diego", "remote": "10.0.0.1"}) == "diego"

    def test_direct_peer_before_forwarding_headers(self):
        assert caller_identity(
            {"remote": "10.0.0.1", "forwarded_for": "203.0.113.7"}) == "10.0.0.1"

    def test_forwarding_headers_as_fallback(self):
        assert caller_identity({"forwarded_for": "203.0.113.7"}) == "203.0.113.7"
        assert caller_identity({"real_ip": "198.51.100.4"}) == "198.51.100.4"

    def test_empty_metadata_is_unknown(self):
        assert caller_identity({}) == "unknown"
        assert caller_identity(None) == "unknown"
        assert caller_identity({"remote": "", "peer_ip": ""}) == "unknown"

    def test_rejection_context_maps_missing_model_to_unknown(self):
        context = rejection_context({"peer_ip": "10.0.0.9"}, request_id=None, model=None)
        assert context["caller"] == "10.0.0.9"
        assert context["model"] == "unknown"
        assert context["request_id"] == ""


class TestRejectionCounter:
    """gateway_prompt_rejections_total: exactly one increment per rejection."""

    def test_increments_exactly_once_per_rejection(self):
        context = {"caller": "10.0.0.1", "model": "qwen3"}
        guard_inbound_request({"messages": _msgs(4_000_000)}, limit=500_000,
                              route="runs", context=context)
        assert rejection_metric_snapshot() == [
            {"caller": "10.0.0.1", "model": "qwen3", "count": 1}]

    def test_repeated_rejection_from_same_caller_accumulates(self):
        context = {"caller": "10.0.0.1", "model": "qwen3"}
        for _ in range(3):
            guard_inbound_request({"messages": _msgs(4_000_000)}, limit=500_000,
                                  route="runs", context=context)
        assert rejection_metric_snapshot() == [
            {"caller": "10.0.0.1", "model": "qwen3", "count": 3}]

    def test_labels_separate_callers_and_models(self):
        guard_inbound_request({"messages": _msgs(4_000_000)}, limit=500_000,
                              route="runs",
                              context={"caller": "10.0.0.1", "model": "m-a"})
        guard_inbound_request({"messages": _msgs(4_000_000)}, limit=500_000,
                              route="runs",
                              context={"caller": "10.0.0.2", "model": "m-a"})
        guard_inbound_request({"messages": _msgs(4_000_000)}, limit=500_000,
                              route="runs",
                              context={"caller": "10.0.0.1", "model": "m-b"})
        rows = rejection_metric_snapshot()
        assert len(rows) == 3
        assert _total() == 3
        assert rows[0]["count"] == 1  # highest first; all are 1 here

    def test_record_rejection_returns_the_emitted_payload(self, caplog):
        with caplog.at_level(logging.WARNING, logger=GUARD_LOGGER):
            payload = record_rejection(
                route="runs", prompt_tokens=600_001, limit=500_000, source="estimate",
                context={"caller": "10.0.0.1", "model": "qwen3"})
        assert payload["excess_tokens"] == 100_001
        assert json.loads(
            next(r.getMessage() for r in caplog.records if r.name == GUARD_LOGGER)
        ) == payload

    def test_snapshot_and_prometheus_format_expose_the_metric_name(self):
        record_rejection(route="runs", prompt_tokens=600_000, limit=500_000,
                         source="estimate", context={"caller": 'c"1', "model": "m"})
        text = format_rejection_metrics_prometheus()
        assert f"# TYPE {REJECTION_METRIC_NAME} counter" in text
        # Label values are escaped so a quote in the identity cannot break the format.
        assert f'{REJECTION_METRIC_NAME}{{caller="c\\"1", model="m"}} 1' in text

    def test_one_grouped_query_lists_rejections_by_caller(self, caplog):
        # The acceptance-criteria query shape: parse every event line in the window,
        # group by caller. Both callers and their request ids must survive parsing.
        for caller, request_id in (("10.0.0.1", "run_a"), ("10.0.0.2", "run_b"),
                                   ("10.0.0.1", "run_c")):
            guard_inbound_request(
                {"messages": _msgs(4_000_000)}, limit=500_000, route="runs",
                context={"caller": caller, "model": "qwen3", "request_id": request_id})
        events = [json.loads(r.getMessage()) for r in caplog.records
                  if r.name == GUARD_LOGGER and "prompt_size_rejection" in r.getMessage()]
        by_caller: dict[str, list[str]] = {}
        for event in events:
            by_caller.setdefault(event["caller"], []).append(event["request_id"])
        assert by_caller == {"10.0.0.1": ["run_a", "run_c"], "10.0.0.2": ["run_b"]}


def _make_adapter():
    from gateway.platforms.api_server import APIServerAdapter

    return APIServerAdapter(PlatformConfig(enabled=True, extra={}))


def _create_runs_app(adapter) -> web.Application:
    # client_max_size mirrors production so the oversized body reaches the guard
    # instead of tripping aiohttp's 1 MB default (same harness as the guard suite).
    app = web.Application(client_max_size=10_000_000)
    app["api_server_adapter"] = adapter
    app.router.add_post("/v1/runs", adapter._handle_runs)
    return app


class TestRunsWiringTelemetry:
    """End to end through /v1/runs: one 413 rejection -> one log line + one increment."""

    @pytest.mark.asyncio
    async def test_rejection_logs_once_and_increments_counter_once(self, caplog):
        adapter = _make_adapter()
        app = _create_runs_app(adapter)
        async with TestClient(TestServer(app)) as cli:
            with patch(
                "gateway.platforms.api_server_runs._execute_run",
                new_callable=AsyncMock,
            ) as mock_exec, caplog.at_level(logging.WARNING, logger=GUARD_LOGGER):
                resp = await cli.post("/v1/runs", json={"input": "x" * 4_000_000})
                assert resp.status == 413
                error = (await resp.json())["error"]
                assert error["code"] == "prompt_too_large"
                mock_exec.assert_not_awaited()
            records = [r for r in caplog.records if r.name == GUARD_LOGGER]
            assert len(records) == 1  # exactly one event line per rejection
            payload = json.loads(records[0].getMessage())
            assert payload["event"] == "prompt_size_rejection"
            assert payload["route"] == "runs"
            assert payload["request_id"].startswith("run_")
            assert payload["caller"]  # peer identity from the test connection
            assert payload["model"]  # adapter default model, never empty
            assert payload["prompt_tokens"] > 500_000
            assert payload["limit"] == 500_000
            assert _total() == 1  # the counter incremented exactly once

    @pytest.mark.asyncio
    async def test_in_limit_request_leaves_counter_alone(self, caplog):
        adapter = _make_adapter()
        app = _create_runs_app(adapter)
        async with TestClient(TestServer(app)) as cli:
            with patch(
                "gateway.platforms.api_server_runs._execute_run",
                new_callable=AsyncMock,
            ) as mock_exec, caplog.at_level(logging.WARNING, logger=GUARD_LOGGER):
                resp = await cli.post("/v1/runs", json={"input": "hello"})
                assert resp.status == 202
                await async_wait_until(lambda: mock_exec.await_count == 1)
            assert not [r for r in caplog.records if r.name == GUARD_LOGGER]
            assert rejection_metric_snapshot() == []


class TestStatusPayloadExposure:
    def test_status_payload_serves_labeled_rejection_counts(self):
        adapter = _make_adapter()
        record_rejection(route="runs", prompt_tokens=600_000, limit=500_000,
                         source="estimate",
                         context={"caller": "10.0.0.1", "model": "qwen3"})
        payload = adapter._api_server_status_payload()
        assert payload["prompt_rejections"] == [
            {"caller": "10.0.0.1", "model": "qwen3", "count": 1}]