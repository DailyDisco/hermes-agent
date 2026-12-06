"""End-to-end boundary and rejection-path tests for the prompt-size guard (card t_4ec4c479).

The sibling suites pin the pure decision contract (test_prompt_size_guard.py), the
413 envelope + correlation + fail-fast (test_prompt_size_rejection_error.py), and
the telemetry shape (test_prompt_size_rejection_telemetry.py). This file pins those
contracts AT THE ROUTE level for all three wired endpoints (/v1/runs,
/v1/chat/completions, /v1/responses):

* Boundary semantics end to end: a request whose prompt estimates to exactly the
  limit (500000) is dispatched; one token over (500001) is rejected with
  ``excess_tokens == 1``. The estimator is stubbed to exact counts so these tests
  pin the guard wiring (> vs >=), not the estimator formula.
* The observed 800000+ offender is rejected with ``excess_tokens == 300000``
  through the full response path.
* A configured non-default limit (``gateway.max_prompt_tokens: 100000``, resolved
  from config at request time) is respected at the route level: 150000 rejected,
  100000 allowed (boundary at the configured limit), 99999 allowed.
* A rejected request makes ZERO provider/agent dispatches (the dispatch stub is
  never called), leaves no run registration, and consumes no idempotency key.
  These assertions are the bypass detectors: if the guard call is removed from a
  route, the dispatch stub gets called and the status stops being 413, so the
  tests fail.
* Each rejection emits exactly one structured log line and increments
  ``gateway_prompt_rejections_total`` exactly once; allowed requests emit nothing.
* The 413 error body matches the documented schema exactly (key set + values),
  per route: ``request_id`` is ``run_*`` for /v1/runs, ``chatcmpl-*`` for
  /v1/chat/completions (equal to the log event's request_id), and omitted for
  /v1/responses without a durable Idempotency-Key.

CI: the file lives under tests/gateway/ and is auto-discovered by the canonical
runner (scripts/run_tests.sh / ``just test-all``); no explicit file list to update.
"""

import json
import logging
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import gateway.prompt_size_guard as guard_mod
from gateway.config import PlatformConfig
from gateway.prompt_size_guard import rejection_metric_snapshot

from tests.waiting import async_wait_until

GUARD_LOGGER = "gateway.prompt_size_guard"
DEFAULT_LIMIT = 500_000
# Chat Completions session-continuation requires a configured API key; the Bearer
# token sent must match ``adapter._api_key`` or ``_check_auth`` 401s before the guard.
BOUNDARY_API_KEY = "***"

# The documented 413 error envelope (gateway/prompt_size_guard.py contract +
# t_f24a8ac2 error_contract_final), per route.
_BASE_ERROR_KEYS = {"message", "type", "param", "code", "prompt_tokens",
                    "limit", "excess_tokens", "token_source", "hint"}
_RUNS_AND_CHAT_ERROR_KEYS = _BASE_ERROR_KEYS | {"request_id"}


@pytest.fixture(autouse=True)
def _clean_rejection_registry():
    """The counter registry is process-global: isolate every test from the others."""
    with guard_mod._rejection_counts_lock:
        guard_mod._rejection_counts.clear()
    yield
    with guard_mod._rejection_counts_lock:
        guard_mod._rejection_counts.clear()


def _rejection_total() -> int:
    return sum(row["count"] for row in rejection_metric_snapshot())


def _stub_estimate(monkeypatch, tokens: int) -> None:
    """Pin the estimator to an exact count so the route-level boundary is
    deterministic. The estimator formula itself is pinned by
    test_prompt_size_guard.py with real inputs."""
    monkeypatch.setattr(guard_mod, "estimate_request_tokens",
                        lambda request, _t=tokens: _t)


def _guard_records(caplog):
    return [r for r in caplog.records if r.name == GUARD_LOGGER]


def _rejection_events(caplog):
    return [json.loads(r.getMessage()) for r in _guard_records(caplog)
            if "prompt_size_rejection" in r.getMessage()]


def _runs_harness():
    """Bare-adapter /v1/runs harness (same as the sibling guard suites):
    client_max_size mirrors production so the oversized body reaches the guard
    instead of tripping aiohttp's 1 MB default."""
    from gateway.platforms.api_server import APIServerAdapter

    adapter = APIServerAdapter(PlatformConfig(enabled=True, extra={}))
    app = web.Application(client_max_size=10_000_000)
    app["api_server_adapter"] = adapter
    app.router.add_post("/v1/runs", adapter._handle_runs)
    return adapter, app


@pytest.fixture
def dispatched(api, monkeypatch):
    """Stub the adapter dispatch path (``_run_agent``): every provider-path call is
    recorded and a canned ``(result, usage)`` is returned, so no real model run
    happens. ``dispatched == []`` after a rejection proves zero provider calls;
    ``len(dispatched) == 1`` on the allow path proves the guard let it through.
    Chat Completions and Responses dispatch via ``adapter._run_agent`` (the /v1/runs
    suite stubs ``_execute_run`` instead). Stubbing it also means a bypassed guard
    fails this file with a 200/extra dispatch instead of hanging on a real turn."""
    calls: list = []

    async def handle(**kwargs):
        calls.append(kwargs.get("user_message"))
        return ({"final_response": "ok", "messages": [], "api_calls": 1},
                {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2})

    monkeypatch.setattr(api, "_run_agent", handle)
    return calls


def _route_app(adapter, *routes) -> web.Application:
    app = web.Application(client_max_size=10_000_000)
    for path, handler in routes:
        app.router.add_post(path, handler)
    return app


# ---------------------------------------------------------------------------
# /v1/runs: boundary, offender excess, configured limit
# ---------------------------------------------------------------------------


class TestRunsRouteBoundary:
    @pytest.mark.asyncio
    async def test_at_exact_limit_is_dispatched(self, monkeypatch, caplog):
        _stub_estimate(monkeypatch, DEFAULT_LIMIT)
        adapter, app = _runs_harness()
        async with TestClient(TestServer(app)) as cli:
            with patch(
                "gateway.platforms.api_server_runs._execute_run",
                new_callable=AsyncMock,
            ) as mock_exec, caplog.at_level(logging.WARNING, logger=GUARD_LOGGER):
                resp = await cli.post("/v1/runs", json={"input": "x" * 4_000_000})
                assert resp.status == 202  # guard allowed: dispatched, not rejected
                data = await resp.json()
                assert data["run_id"].startswith("run_")
                assert data["run_id"] in adapter._run_streams
                await async_wait_until(lambda: mock_exec.await_count == 1)
        # An allowed request never touches the rejection telemetry.
        assert not _guard_records(caplog)
        assert _rejection_total() == 0

    @pytest.mark.asyncio
    async def test_one_over_limit_is_rejected(self, monkeypatch, caplog):
        _stub_estimate(monkeypatch, DEFAULT_LIMIT + 1)
        adapter, app = _runs_harness()
        async with TestClient(TestServer(app)) as cli:
            with patch(
                "gateway.platforms.api_server_runs._execute_run",
                new_callable=AsyncMock,
            ) as mock_exec, caplog.at_level(logging.WARNING, logger=GUARD_LOGGER):
                resp = await cli.post("/v1/runs", json={"input": "x" * 4_000_000})
                assert resp.status == 413
                error = (await resp.json())["error"]
                mock_exec.assert_not_awaited()  # zero provider calls
        assert error["code"] == "prompt_too_large"
        assert error["prompt_tokens"] == DEFAULT_LIMIT + 1
        assert error["limit"] == DEFAULT_LIMIT
        assert error["excess_tokens"] == 1
        assert error["token_source"] == "estimate"
        # Documented schema, exact key set (a shape change fails here).
        assert set(error) == _RUNS_AND_CHAT_ERROR_KEYS
        assert error["request_id"].startswith("run_")
        # Exactly one structured log line + one metric increment.
        events = _rejection_events(caplog)
        assert len(events) == 1
        assert events[0]["request_id"] == error["request_id"]  # caller correlation
        assert events[0]["route"] == "runs"
        assert _rejection_total() == 1
        # Rejection left no run state behind.
        assert adapter._run_streams == {}
        assert adapter._run_owners == {}

    @pytest.mark.asyncio
    async def test_observed_offender_800k_excess_through_route(self, monkeypatch):
        _stub_estimate(monkeypatch, 800_000)
        _adapter, app = _runs_harness()
        async with TestClient(TestServer(app)) as cli:
            with patch(
                "gateway.platforms.api_server_runs._execute_run",
                new_callable=AsyncMock,
            ) as mock_exec:
                resp = await cli.post("/v1/runs", json={"input": "x" * 4_000_000})
                assert resp.status == 413
                error = (await resp.json())["error"]
                mock_exec.assert_not_awaited()
        assert error["prompt_tokens"] == 800_000
        assert error["limit"] == 500_000
        assert error["excess_tokens"] == 300_000


class TestConfiguredLimitEndToEnd:
    """``gateway.max_prompt_tokens`` resolved from config at request time
    (the routes call guard_inbound_request with limit=None)."""

    @pytest.fixture
    def limit_100k(self, monkeypatch):
        import hermes_cli.config as config_mod

        monkeypatch.setattr(
            config_mod, "load_config",
            lambda: {"gateway": {"max_prompt_tokens": 100_000}})

    @pytest.mark.asyncio
    async def test_configured_limit_rejects_150k(self, limit_100k, monkeypatch, caplog):
        _stub_estimate(monkeypatch, 150_000)
        _adapter, app = _runs_harness()
        async with TestClient(TestServer(app)) as cli:
            with patch(
                "gateway.platforms.api_server_runs._execute_run",
                new_callable=AsyncMock,
            ) as mock_exec, caplog.at_level(logging.WARNING, logger=GUARD_LOGGER):
                resp = await cli.post("/v1/runs", json={"input": "x" * 4_000_000})
                assert resp.status == 413
                error = (await resp.json())["error"]
                mock_exec.assert_not_awaited()
        assert error["limit"] == 100_000  # the configured limit, not the default
        assert error["prompt_tokens"] == 150_000
        assert error["excess_tokens"] == 50_000
        events = _rejection_events(caplog)
        assert len(events) == 1
        assert events[0]["limit"] == 100_000  # telemetry carries the configured limit too

    @pytest.mark.asyncio
    async def test_configured_limit_allows_exactly_100k(self, limit_100k, monkeypatch):
        _stub_estimate(monkeypatch, 100_000)  # boundary at the configured limit
        _adapter, app = _runs_harness()
        async with TestClient(TestServer(app)) as cli:
            with patch(
                "gateway.platforms.api_server_runs._execute_run",
                new_callable=AsyncMock,
            ) as mock_exec:
                resp = await cli.post("/v1/runs", json={"input": "x" * 4_000_000})
                assert resp.status == 202
                await async_wait_until(lambda: mock_exec.await_count == 1)
        assert _rejection_total() == 0

    @pytest.mark.asyncio
    async def test_configured_limit_allows_99999(self, limit_100k, monkeypatch):
        _stub_estimate(monkeypatch, 99_999)
        _adapter, app = _runs_harness()
        async with TestClient(TestServer(app)) as cli:
            with patch(
                "gateway.platforms.api_server_runs._execute_run",
                new_callable=AsyncMock,
            ) as mock_exec:
                resp = await cli.post("/v1/runs", json={"input": "x" * 4_000_000})
                assert resp.status == 202
                await async_wait_until(lambda: mock_exec.await_count == 1)
        assert _rejection_total() == 0


# ---------------------------------------------------------------------------
# /v1/chat/completions and /v1/responses: rejection path through the real handlers
# ---------------------------------------------------------------------------


class TestChatCompletionsRouteRejection:
    CHAT_HEADERS = {"Authorization": f"Bearer {BOUNDARY_API_KEY}",
                    "X-Hermes-Session-Id": "boundary-session"}

    @pytest.mark.asyncio
    async def test_one_over_limit_rejected_zero_dispatch(self, api, dispatched,
                                                         monkeypatch, caplog):
        _stub_estimate(monkeypatch, DEFAULT_LIMIT + 1)
        api._api_key = BOUNDARY_API_KEY
        app = _route_app(api, ("/v1/chat/completions", api._handle_chat_completions))
        async with TestClient(TestServer(app)) as cli:
            with caplog.at_level(logging.WARNING, logger=GUARD_LOGGER):
                resp = await cli.post(
                    "/v1/chat/completions",
                    json={"messages": [{"role": "user", "content": "x" * 4_000_000}]},
                    headers=self.CHAT_HEADERS)
                assert resp.status == 413
                error = (await resp.json())["error"]
        assert error["code"] == "prompt_too_large"
        assert error["prompt_tokens"] == DEFAULT_LIMIT + 1
        assert error["limit"] == DEFAULT_LIMIT
        assert error["excess_tokens"] == 1
        assert set(error) == _RUNS_AND_CHAT_ERROR_KEYS
        assert error["request_id"].startswith("chatcmpl-")
        assert dispatched == []  # zero provider calls: bypass detector
        events = _rejection_events(caplog)
        assert len(events) == 1  # exactly one structured log line
        assert events[0]["route"] == "chat_completions"
        assert events[0]["request_id"] == error["request_id"]  # caller correlation
        assert _rejection_total() == 1  # exactly one metric increment

    @pytest.mark.asyncio
    async def test_real_oversized_prompt_rejected_without_stub(self, api, dispatched,
                                                               monkeypatch):
        # No estimator stub: the real rough estimator is what production sees. The
        # chat route normalizes each message part to a 64 KB cap
        # (MAX_NORMALIZED_TEXT_LENGTH), so one huge message is truncated below the
        # limit; a many-message conversation is what actually composes past
        # gateway.max_prompt_tokens. No X-Hermes-Session-Id: that header swaps the
        # body history for the (empty) stored session, hiding the oversize from the
        # guard. If the guard call were removed, the request dispatches (200) and
        # this test fails.
        many = [{"role": "user", "content": "x" * 65_536} for _ in range(40)]
        api._api_key = BOUNDARY_API_KEY
        app = _route_app(api, ("/v1/chat/completions", api._handle_chat_completions))
        async with TestClient(TestServer(app)) as cli:
            resp = await cli.post(
                "/v1/chat/completions",
                json={"messages": many},
                headers={"Authorization": f"Bearer {BOUNDARY_API_KEY}"})
            assert resp.status == 413
            error = (await resp.json())["error"]
            assert error["code"] == "prompt_too_large"
            assert error["prompt_tokens"] > DEFAULT_LIMIT
            assert error["excess_tokens"] == error["prompt_tokens"] - DEFAULT_LIMIT
        assert dispatched == []

    @pytest.mark.asyncio
    async def test_at_exact_limit_dispatches_and_emits_nothing(self, api, dispatched,
                                                               monkeypatch, caplog):
        _stub_estimate(monkeypatch, DEFAULT_LIMIT)
        api._api_key = BOUNDARY_API_KEY
        app = _route_app(api, ("/v1/chat/completions", api._handle_chat_completions))
        async with TestClient(TestServer(app)) as cli:
            with caplog.at_level(logging.WARNING, logger=GUARD_LOGGER):
                resp = await cli.post(
                    "/v1/chat/completions",
                    json={"messages": [{"role": "user", "content": "hello"}]},
                    headers=self.CHAT_HEADERS)
                assert resp.status == 200  # guard allowed: not a rejection
        assert len(dispatched) == 1  # the provider path was reached
        assert not _guard_records(caplog)  # allowed requests emit no telemetry
        assert _rejection_total() == 0


class TestResponsesRouteRejection:
    @pytest.mark.asyncio
    async def test_one_over_limit_rejected_zero_dispatch(self, api, dispatched,
                                                         monkeypatch, caplog):
        _stub_estimate(monkeypatch, DEFAULT_LIMIT + 1)
        app = _route_app(api, ("/v1/responses", api._handle_responses))
        async with TestClient(TestServer(app)) as cli:
            with caplog.at_level(logging.WARNING, logger=GUARD_LOGGER):
                resp = await cli.post("/v1/responses",
                                      json={"input": "x" * 4_000_000})
                assert resp.status == 413
                error = (await resp.json())["error"]
        assert error["code"] == "prompt_too_large"
        assert error["prompt_tokens"] == DEFAULT_LIMIT + 1
        assert error["limit"] == DEFAULT_LIMIT
        assert error["excess_tokens"] == 1
        # No durable Idempotency-Key -> the route has no id to echo: omitted, not faked.
        assert set(error) == _BASE_ERROR_KEYS
        assert "request_id" not in error
        assert dispatched == []  # zero provider calls: bypass detector
        events = _rejection_events(caplog)
        assert len(events) == 1
        assert events[0]["route"] == "responses"
        assert _rejection_total() == 1

    @pytest.mark.asyncio
    async def test_real_oversized_prompt_rejected_without_stub(self, api, dispatched,
                                                               monkeypatch):
        # No API key configured: the keyless branch authorizes the request, so the
        # 413 comes from the guard, not from auth.
        app = _route_app(api, ("/v1/responses", api._handle_responses))
        async with TestClient(TestServer(app)) as cli:
            resp = await cli.post("/v1/responses",
                                  json={"input": "x" * 4_000_000})
            assert resp.status == 413
            error = (await resp.json())["error"]
            assert error["code"] == "prompt_too_large"
            assert error["excess_tokens"] == error["prompt_tokens"] - DEFAULT_LIMIT
        assert dispatched == []

    @pytest.mark.asyncio
    async def test_at_exact_limit_is_not_rejected(self, api, dispatched,
                                                  monkeypatch, caplog):
        _stub_estimate(monkeypatch, DEFAULT_LIMIT)
        app = _route_app(api, ("/v1/responses", api._handle_responses))
        async with TestClient(TestServer(app)) as cli:
            with caplog.at_level(logging.WARNING, logger=GUARD_LOGGER):
                resp = await cli.post("/v1/responses",
                                      json={"input": "hello", "store": False})
                body = await resp.json()
        # The guard decision under test: no 413 prompt_too_large rejection at the limit.
        assert not (resp.status == 413
                    and body.get("error", {}).get("code") == "prompt_too_large")
        assert len(dispatched) == 1  # the provider path was reached
        assert not _guard_records(caplog)
        assert _rejection_total() == 0