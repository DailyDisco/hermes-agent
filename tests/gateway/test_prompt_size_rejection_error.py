"""Error-contract tests for prompt-size guard rejections (card t_f24a8ac2).

Pins what the CALLER receives when the guard rejects, distinct from the telemetry
contract in test_prompt_size_rejection_telemetry.py (what the OPERATOR sees):

* the 413 body carries ``error.request_id`` — the route's identifier for the
  request (run id / completion id) — and it equals the ``request_id`` on the
  structured log event for the same rejection, so a caller can correlate;
* the full documented envelope is present and correct: ``code``, ``message``,
  ``prompt_tokens``, ``limit``, ``excess_tokens``, ``hint``;
* oversized prompts fail fast and are never retried or swallowed:
  - ``/v1/runs`` rejection consumes NO idempotency key (the guard runs before
    ``reserve``), so a client retry with the same key is a fresh rejection, not
    a replay/conflict of a run that never existed;
  - the wake self-post client (the gateway's only internal HTTP caller of
    ``/v1/chat/completions``) retries ONLY 429; a 413 raises on the first
    attempt with no backoff sleeps.

The boundary/excess-math tests live in test_prompt_size_guard.py; this file owns
the correlation-id and no-retry-storm criteria.
"""

import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import aiohttp as aiohttp_module
import gateway.wake as wake_mod
from gateway.config import PlatformConfig
from gateway.platforms.api_server_run_idempotency import RunIdempotencyStore

GUARD_LOGGER = "gateway.prompt_size_guard"


def _make_adapter():
    from gateway.platforms.api_server import APIServerAdapter

    return APIServerAdapter(PlatformConfig(enabled=True, extra={}))


def _create_app(adapter, *routes) -> web.Application:
    # client_max_size mirrors production (MAX_REQUEST_BYTES = 10 MB) so the
    # oversized body reaches the prompt-size guard instead of tripping aiohttp's
    # 1 MB default (same harness as the guard suites).
    app = web.Application(client_max_size=10_000_000)
    app["api_server_adapter"] = adapter
    for path, handler in routes:
        app.router.add_post(path, handler)
    return app


class TestRejectionErrorEnvelope:
    """The 413 body a caller branches on."""

    _CHECK = {"allowed": False, "prompt_tokens": 800_000,
              "limit": 500_000, "source": "estimate"}

    def test_full_documented_schema(self):
        from gateway.platforms.api_server import _prompt_size_rejection_response

        response = _prompt_size_rejection_response(
            self._CHECK, route="runs", request_id="run_abc123")
        assert response.status == 413
        error = json.loads(response.text)["error"]
        assert error["code"] == "prompt_too_large"
        assert error["prompt_tokens"] == 800_000
        assert error["limit"] == 500_000
        assert error["excess_tokens"] == 300_000
        assert error["token_source"] == "estimate"
        assert error["hint"] == "chunk the prompt and retry"
        assert "Chunk the prompt and retry" in error["message"]
        assert error["request_id"] == "run_abc123"

    def test_request_id_omitted_when_route_has_none(self):
        # /v1/responses without a durable admission key has no id to echo; the
        # field is omitted rather than faked (callers must treat it as optional).
        from gateway.platforms.api_server import _prompt_size_rejection_response

        response = _prompt_size_rejection_response(self._CHECK, route="responses")
        error = json.loads(response.text)["error"]
        assert "request_id" not in error
        assert error["code"] == "prompt_too_large"

    def test_empty_request_id_omitted(self):
        from gateway.platforms.api_server import _prompt_size_rejection_response

        response = _prompt_size_rejection_response(
            self._CHECK, route="runs", request_id="")
        assert "request_id" not in json.loads(response.text)["error"]


class TestRunsCorrelationEndToEnd:
    """Through /v1/runs: body request_id == log-event request_id, zero dispatch."""

    @pytest.mark.asyncio
    async def test_body_request_id_matches_log_event(self, caplog):
        adapter = _make_adapter()
        app = _create_app(adapter, ("/v1/runs", adapter._handle_runs))
        async with TestClient(TestServer(app)) as cli:
            with patch(
                "gateway.platforms.api_server_runs._execute_run",
                new_callable=AsyncMock,
            ) as mock_exec, caplog.at_level(logging.WARNING, logger=GUARD_LOGGER):
                resp = await cli.post("/v1/runs", json={"input": "x" * 4_000_000})
                assert resp.status == 413
                error = (await resp.json())["error"]
                mock_exec.assert_not_awaited()
            events = [json.loads(r.getMessage()) for r in caplog.records
                      if r.name == GUARD_LOGGER and "prompt_size_rejection" in r.getMessage()]
            assert len(events) == 1
            # The caller-correlatable id: same value in the 413 body and the log.
            assert error["request_id"].startswith("run_")
            assert events[0]["request_id"] == error["request_id"]
            assert events[0]["route"] == "runs"
        assert adapter._run_streams == {}
        assert adapter._run_owners == {}

    @pytest.mark.asyncio
    async def test_rejection_consumes_no_idempotency_key(self):
        # Fail-fast contract: the guard runs BEFORE reserve, so a rejected request
        # leaves no reservation. A client that retries with the same Idempotency-Key
        # gets a fresh 413 (not a 409 conflict / 202 replay of a run that never ran).
        adapter = _make_adapter()
        adapter._run_idempotency_store = RunIdempotencyStore(":memory:")
        app = _create_app(adapter, ("/v1/runs", adapter._handle_runs))
        async with TestClient(TestServer(app)) as cli:
            with patch(
                "gateway.platforms.api_server_runs._execute_run",
                new_callable=AsyncMock,
            ) as mock_exec:
                for _ in range(2):  # simulate the client retrying once
                    resp = await cli.post(
                        "/v1/runs", json={"input": "x" * 4_000_000},
                        headers={"Idempotency-Key": "key-1"})
                    assert resp.status == 413
                    assert (await resp.json())["error"]["code"] == "prompt_too_large"
                    mock_exec.assert_not_awaited()
            rows = adapter._run_idempotency_store._conn.execute(
                "SELECT COUNT(*) FROM run_idempotency").fetchone()[0]
            assert rows == 0  # neither rejection reserved the key
        assert not adapter._run_idempotency_ids


class _FakeResponse:
    def __init__(self, status):
        self.status = status

    async def text(self):
        return '{"error":{"code":"prompt_too_large"}}'

    async def read(self):
        return b""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeSession:
    instances = 0
    post_count = 0
    status = 413

    def __init__(self, timeout=None):
        _FakeSession.instances += 1

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def post(self, url, json=None, headers=None):
        _FakeSession.post_count += 1
        return _FakeResponse(_FakeSession.status)


class TestWakeSelfPostFailFast:
    """The gateway's only internal HTTP caller of /v1/chat/completions must not
    retry a 413: only 429 (concurrency cap) is in its retry class."""

    @pytest.fixture(autouse=True)
    def _reset_fake(self, monkeypatch):
        _FakeSession.instances = 0
        _FakeSession.post_count = 0
        _FakeSession.status = 413
        monkeypatch.setattr(aiohttp_module, "ClientSession", _FakeSession)
        # Zero out backoff so a would-be retry loop cannot make the test slow.
        monkeypatch.setattr(wake_mod, "_RETRY_DELAYS_SECONDS", (0.0, 0.0, 0.0))

    def _adapter(self):
        return SimpleNamespace(_host="127.0.0.1", _port=8642,
                               _api_key="test-key", _model_name="m")

    @pytest.mark.asyncio
    async def test_413_raises_on_first_attempt_without_retry(self):
        _FakeSession.status = 413
        with pytest.raises(RuntimeError, match="HTTP 413"):
            await wake_mod._self_post_chat_completion(
                self._adapter(), text="hi", session_id="s1")
        assert _FakeSession.instances == 1  # one session, one attempt
        assert _FakeSession.post_count == 1

    @pytest.mark.asyncio
    async def test_429_still_retries_through_the_ladder(self):
        # Contrast case: the retry class is exactly {429}; a 429 walks all
        # 1 + len(_RETRY_DELAYS_SECONDS) attempts before giving up.
        _FakeSession.status = 429
        with pytest.raises(RuntimeError, match="gave up"):
            await wake_mod._self_post_chat_completion(
                self._adapter(), text="hi", session_id="s1")
        assert _FakeSession.post_count == 4  # 1 + 3 retry delays