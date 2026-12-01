"""Tests for subagent approval handback collection and result propagation."""

from __future__ import annotations

from types import SimpleNamespace

from agent.subagents.child_run import _SchemaOutcome, _build_result_entry
from agent.subagents.config import (
    _get_subagent_approval_callback,
    _subagent_auto_deny,
    collect_subagent_handbacks,
)


def test_subagent_auto_deny_outside_and_inside_collector():
    # Identity invariant expected by existing delegation tests
    assert _get_subagent_approval_callback() is _subagent_auto_deny

    # Outside collector: still returns "deny" cleanly
    assert _subagent_auto_deny("rm -rf /tmp/test", "dangerous") == "deny"

    # Inside collector: records handback metadata while returning "deny"
    with collect_subagent_handbacks() as handbacks:
        assert _subagent_auto_deny("git push --force", "force push", tool="terminal") == "deny"
        assert _subagent_auto_deny("curl https://x.test --password=supersecret", "api call") == "deny"

    assert len(handbacks) == 2
    assert handbacks[0] == {
        "tool": "terminal",
        "command": "git push --force",
        "description": "force push",
    }
    assert handbacks[1]["command"] == "curl https://x.test --password=supersecret"

    # Collector does not leak across context exit
    with collect_subagent_handbacks() as fresh:
        pass
    assert fresh == []


def test_build_result_entry_attaches_redacted_handed_back():
    schema = _SchemaOutcome(schema=None, valid=True, errors=[], retries=0)

    clean_child = SimpleNamespace(
        model="gpt-5",
        session_prompt_tokens=10,
        session_completion_tokens=5,
        session_estimated_cost_usd=0.0,
        session_cost_status="ok",
    )
    clean_entry = _build_result_entry(
        clean_child,
        {"final_response": "All done", "completed": True, "messages": []},
        task_index=0,
        duration=1.0,
        schema=schema,
    )
    assert "handed_back" not in clean_entry
    assert clean_entry["summary"] == "All done"

    handed_child = SimpleNamespace(
        model="gpt-5",
        session_prompt_tokens=10,
        session_completion_tokens=5,
        session_estimated_cost_usd=0.0,
        session_cost_status="ok",
        _delegate_handed_back=[
            {
                "tool": "terminal",
                "command": "deploy --password=supersecret --env=prod",
                "description": "Deploy with --token=secretvalue123",
            }
        ],
    )
    handed_entry = _build_result_entry(
        handed_child,
        {"final_response": "Blocked on deploy.", "completed": True, "messages": []},
        task_index=0,
        duration=2.0,
        schema=schema,
    )
    assert len(handed_entry["handed_back"]) == 1
    item = handed_entry["handed_back"][0]
    assert item["tool"] == "terminal"
    assert "supersecret" not in item["command"]
    assert "secretvalue123" not in item["description"]
    assert "[APPROVAL HANDBACK:" in handed_entry["summary"]
