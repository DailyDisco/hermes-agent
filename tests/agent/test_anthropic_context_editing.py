"""Tests for Anthropic server-side context editing and proxy fallback."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent.anthropic_adapter import build_anthropic_kwargs, create_anthropic_message
from agent.anthropic_context_editing import (
    CLEAR_TOOL_USES_TYPE,
    CONTEXT_EDITING_BETA,
    clear_refused_endpoints,
    is_context_editing_refused,
    is_context_editing_rejection,
    resolve_anthropic_context_editing_payload,
)


@pytest.fixture(autouse=True)
def _reset_refusals():
    clear_refused_endpoints()
    yield
    clear_refused_endpoints()


def test_payload_gating_and_local_trigger_clamping():
    # Non-Claude and third-party endpoints are skipped
    assert resolve_anthropic_context_editing_payload(model="minimax-m2", base_url=None) is None
    assert (
        resolve_anthropic_context_editing_payload(
            model="claude-sonnet-4-6",
            base_url="https://api.minimax.io/anthropic",
        )
        is None
    )

    payload = resolve_anthropic_context_editing_payload(
        model="claude-sonnet-4-6",
        local_trigger_tokens=90_000,
    )
    assert payload is not None
    edit = payload["edits"][0]
    assert edit["type"] == CLEAR_TOOL_USES_TYPE
    assert edit["trigger"]["value"] == 90_000 - 8_192
    assert edit["keep"]["value"] == 10
    assert edit["clear_at_least"]["value"] == 20_000
    assert "tool_search" in edit["exclude_tools"]
    assert "recall_earlier_results" in edit["exclude_tools"]


def test_build_anthropic_kwargs_composes_fast_mode_and_context_editing():
    kwargs = build_anthropic_kwargs(
        model="claude-opus-4-8",
        messages=[{"role": "user", "content": "hi"}],
        tools=None,
        max_tokens=1024,
        reasoning_config=None,
        fast_mode=True,
        context_editing=True,
    )
    assert kwargs["extra_body"]["speed"] == "fast"
    assert kwargs["extra_body"]["context_management"]["edits"][0]["type"] == CLEAR_TOOL_USES_TYPE
    betas = kwargs["extra_headers"]["anthropic-beta"].split(",")
    assert CONTEXT_EDITING_BETA in betas
    assert "fast-mode-2026-02-01" in betas


def test_is_context_editing_rejection_status_filtering():
    class ProxyBadRequest(Exception):
        def __init__(self, msg: str, status_code: int):
            super().__init__(msg)
            self.status_code = status_code

    assert is_context_editing_rejection(ProxyBadRequest("unknown field context_management", 400))
    assert not is_context_editing_rejection(ProxyBadRequest("context_management upstream timeout", 502))
    assert not is_context_editing_rejection(ProxyBadRequest("invalid model id", 400))


def test_create_anthropic_message_retries_without_context_editing_on_4xx():
    class ProxyBadRequest(Exception):
        def __init__(self, msg: str, status_code: int):
            super().__init__(msg)
            self.status_code = status_code

    calls = []

    class FakeMessages:
        def create(self, **kwargs):
            calls.append(kwargs)
            if "context_management" in (kwargs.get("extra_body") or {}):
                raise ProxyBadRequest("Unsupported parameter: context_management", 400)
            return SimpleNamespace(content=[], stop_reason="end_turn")

    client = SimpleNamespace(
        base_url="https://proxy.anthropic.com/v1",
        messages=FakeMessages(),
    )
    kwargs = build_anthropic_kwargs(
        model="claude-sonnet-4-6",
        messages=[{"role": "user", "content": "hi"}],
        tools=None,
        max_tokens=1024,
        reasoning_config=None,
        base_url="https://proxy.anthropic.com/v1",
        context_editing=True,
    )

    resp = create_anthropic_message(client, kwargs, prefer_stream=False)
    assert resp.stop_reason == "end_turn"
    assert len(calls) == 2
    assert "context_management" in calls[0]["extra_body"]
    assert "extra_body" not in calls[1]
    assert is_context_editing_refused("https://proxy.anthropic.com/v1")

    # Subsequent kwargs builds omit context_management for the refused endpoint
    next_kwargs = build_anthropic_kwargs(
        model="claude-sonnet-4-6",
        messages=[{"role": "user", "content": "hi again"}],
        tools=None,
        max_tokens=1024,
        reasoning_config=None,
        base_url="https://proxy.anthropic.com/v1",
        context_editing=True,
    )
    assert "extra_body" not in next_kwargs
