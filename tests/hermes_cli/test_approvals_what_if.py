"""Tests for extended What-If policy simulator and historical audit explainer."""

from __future__ import annotations

from hermes_cli.approvals_test import (
    evaluate_execute_code,
    evaluate_mcp_tool,
    evaluate_write_approval,
    explain_audit_event,
)


def test_evaluate_write_approval_modes():
    assert evaluate_write_approval("skills", gate_mode="off")["verdict"] == "allow"
    assert evaluate_write_approval("memory", gate_mode="locked")["verdict"] == "user-deny"
    unattended = evaluate_write_approval("skills", gate_mode="ask", is_unattended=True)
    assert unattended["verdict"] == "ask-approval"
    assert "staged" in unattended["rule"]


def test_evaluate_mcp_tool_readonly_and_destructive_tiering():
    ro = evaluate_mcp_tool("linear", "get_issue", trusted=False, read_only_hint=True)
    assert ro["verdict"] == "allow"
    assert ro["tier"] == "read-only"

    unknown = evaluate_mcp_tool("linear", "create_issue", trusted=False, read_only_hint=False)
    assert unknown["verdict"] == "ask-approval"
    assert unknown["tier"] == "write-or-unknown"

    destructive = evaluate_mcp_tool("linear", "delete_issue", trusted=True, destructive_hint=True)
    assert destructive["verdict"] == "ask-approval"
    assert destructive["tier"] == "destructive"
    assert destructive["rule"] == "mcp-destructive-hint"


def test_evaluate_execute_code_and_explain_audit_event():
    safe_exec = evaluate_execute_code("print(2 + 2)")
    assert safe_exec["tool_kind"] == "execute_code"
    assert safe_exec["verdict"] == "allow"

    explained_terminal = explain_audit_event({
        "id": 42,
        "tool_name": "terminal",
        "initiator_kind": "cron",
        "verdict": "allow",
        "detail": "ls -la",
    })
    assert explained_terminal["event_id"] == 42
    assert explained_terminal["current_verdict"] == "allow"
    assert explained_terminal["changed"] is False

    explained_mcp = explain_audit_event({
        "id": 43,
        "tool_name": "mcp_delete_repo",
        "initiator_kind": "person",
        "initiator_id": "github",
        "verdict": "allow",
        "trusted": True,
        "destructive_hint": True,
    })
    assert explained_mcp["current_verdict"] == "ask-approval"
    assert explained_mcp["changed"] is True
    assert "Policy outcome changed" in explained_mcp["explanation"]
