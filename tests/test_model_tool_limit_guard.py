"""Tests for MODEL_TOOL_LIMIT = 128 pre-flight warning guard in model_tools."""

from __future__ import annotations

import logging

import model_tools


def _fake_tool(idx: int) -> dict:
    return {"type": "function", "function": {"name": f"tool_{idx}", "parameters": {"type": "object"}}}


def test_under_and_at_limit_does_not_warn(caplog):
    tools = [_fake_tool(i) for i in range(model_tools.MODEL_TOOL_LIMIT)]
    with caplog.at_level(logging.WARNING, logger="model_tools"):
        assert model_tools.warn_if_over_model_tool_limit(tools, quiet_mode=True) is False
    assert not caplog.records


def test_over_limit_warns_without_dropping_tools(caplog, capsys):
    tools = [_fake_tool(i) for i in range(model_tools.MODEL_TOOL_LIMIT + 1)]
    with caplog.at_level(logging.WARNING, logger="model_tools"):
        assert model_tools.warn_if_over_model_tool_limit(tools, quiet_mode=False) is True
    assert any("MODEL_TOOL_LIMIT=128" in r.message for r in caplog.records)
    captured = capsys.readouterr()
    assert "129 tools enabled" in captured.out
    assert len(tools) == model_tools.MODEL_TOOL_LIMIT + 1
