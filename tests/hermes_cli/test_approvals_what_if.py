"""Tests for extended What-If policy simulator and historical audit explainer."""

from __future__ import annotations

import argparse
import json

from hermes_cli.approvals_test import (
    approvals_test_command,
    evaluate_execute_code,
    evaluate_mcp_tool,
    evaluate_write_approval,
    explain_audit_event,
)
from hermes_cli.subcommands.approvals import build_approvals_parser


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


def _parse_approvals_args(*cli_args: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    build_approvals_parser(subparsers, cmd_approvals=lambda a: 0)
    return parser.parse_args(["approvals", "test", *cli_args])


def test_cli_tool_kind_what_if_dispatch(capsys):
    rc_write = approvals_test_command(
        _parse_approvals_args("--tool-kind", "write-approval", "--gate-mode", "locked", "--", "memory")
    )
    out_write = capsys.readouterr().out
    assert rc_write == 3
    assert "tool-kind: write_approval" in out_write
    assert "user-deny" in out_write

    rc_unattended = approvals_test_command(
        _parse_approvals_args("--tool-kind", "write-approval", "--unattended", "--json", "--", "skills")
    )
    payload_unattended = json.loads(capsys.readouterr().out)
    assert rc_unattended == 2
    assert payload_unattended["tool_kind"] == "write_approval"
    assert payload_unattended["target"] == "skills"
    assert "staged" in payload_unattended["rule"]

    rc_exec = approvals_test_command(
        _parse_approvals_args("--tool-kind", "execute-code", "--", "print(1+1)")
    )
    assert rc_exec == 0
    assert "execute_code" in capsys.readouterr().out

    rc_mcp_destr = approvals_test_command(
        _parse_approvals_args(
            "--tool-kind", "mcp", "--server", "linear", "--trusted", "--destructive-hint",
            "--", "delete_issue",
        )
    )
    out_destr = capsys.readouterr().out
    assert rc_mcp_destr == 2
    assert "tier     : destructive" in out_destr

    rc_mcp_ro = approvals_test_command(
        _parse_approvals_args(
            "--tool-kind", "mcp", "--server", "linear", "--read-only-hint", "--", "get_issue",
        )
    )
    out_ro = capsys.readouterr().out
    assert rc_mcp_ro == 0
    assert "tier     : read-only" in out_ro
