"""Extended dry-run "What-If" policy simulator and historical audit explainer.

Builds alongside ``hermes_cli/approvals_test.py`` (command dry-run evaluation) to
cover write-approval gates, ``execute_code`` static guards, MCP ``readOnlyHint`` /
``destructiveHint`` tiering, and historical ``audit_events`` explanation against
current policy without executing tools or mutating state.
"""

from __future__ import annotations

import importlib
import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

EXIT_ALLOW = 0
EXIT_ASK = 2
EXIT_DENY = 3


def _import_first(*module_names: str):
    for name in module_names:
        try:
            return importlib.import_module(name)
        except ImportError:
            continue
    return None


def _resolve_write_gate_mode(target: str, gate_mode: Optional[str]) -> str:
    if isinstance(gate_mode, str) and gate_mode.strip():
        return gate_mode.strip().lower()
    mod = _import_first("approval.write_approval", "tools.write_approval")
    if mod is not None:
        loader = getattr(mod, "_load_write_approval_config", None) or getattr(mod, "load_config", None)
        if callable(loader):
            try:
                cfg = loader() or {}
                if isinstance(cfg, dict):
                    mode = cfg.get(target) or cfg.get("mode")
                    if isinstance(mode, str) and mode.strip():
                        return mode.strip().lower()
            except (OSError, ValueError, TypeError, AttributeError) as exc:
                logger.debug("Failed to load write approval config: %s", exc)
    return "ask"


def evaluate_write_approval(
    target: str,
    *,
    gate_mode: Optional[str] = None,
    is_unattended: bool = False,
) -> dict[str, Any]:
    """Dry-run verdict for staged memory/skills write approval gates."""
    normalized_target = str(target or "").strip().lower() or "skills"
    mode = _resolve_write_gate_mode(normalized_target, gate_mode)
    if mode in ("off", "auto", "allow"):
        return {
            "tool_kind": "write_approval",
            "target": normalized_target,
            "verdict": "allow",
            "exit_code": EXIT_ALLOW,
            "rule": f"write_approval.{normalized_target}={mode}",
            "detail": f"Write approval for '{normalized_target}' is set to '{mode}'.",
        }
    if mode in ("deny", "block", "locked"):
        return {
            "tool_kind": "write_approval",
            "target": normalized_target,
            "verdict": "user-deny",
            "exit_code": EXIT_DENY,
            "rule": f"write_approval.{normalized_target}={mode}",
            "detail": f"Write approval for '{normalized_target}' is locked ('{mode}').",
        }
    if is_unattended:
        return {
            "tool_kind": "write_approval",
            "target": normalized_target,
            "verdict": "ask-approval",
            "exit_code": EXIT_ASK,
            "rule": f"write_approval.{normalized_target}=staged",
            "detail": (
                f"Unattended write to '{normalized_target}' is staged for human review "
                "instead of auto-committing."
            ),
        }
    return {
        "tool_kind": "write_approval",
        "target": normalized_target,
        "verdict": "ask-approval",
        "exit_code": EXIT_ASK,
        "rule": f"write_approval.{normalized_target}={mode}",
        "detail": f"Interactive confirmation is required before writing to '{normalized_target}'.",
    }


def evaluate_execute_code(code: str) -> dict[str, Any]:
    """Dry-run verdict for ``execute_code`` payloads without executing them."""
    source = str(code or "")
    mod = _import_first("approval.gate", "tools.approval")
    guard = getattr(mod, "check_execute_code_guard", None) if mod is not None else None
    if callable(guard):
        try:
            verdict_pair = guard(source)
            if isinstance(verdict_pair, tuple) and len(verdict_pair) >= 2:
                blocked, reason = bool(verdict_pair[0]), str(verdict_pair[1] or "")
                if blocked:
                    return {
                        "tool_kind": "execute_code",
                        "verdict": "ask-approval",
                        "exit_code": EXIT_ASK,
                        "rule": "execute-code-guard",
                        "detail": reason or "execute_code guard flagged risky subprocess/network/secret access.",
                    }
        except (ValueError, TypeError, AttributeError, RuntimeError) as exc:
            logger.debug("execute_code guard check failed: %s", exc)
    return {
        "tool_kind": "execute_code",
        "verdict": "allow",
        "exit_code": EXIT_ALLOW,
        "rule": None,
        "detail": "No execute_code guard matched; script would run inside sandboxed kernel.",
    }


def evaluate_mcp_tool(
    server_name: str,
    tool_name: str,
    *,
    trusted: bool = False,
    read_only_hint: Optional[bool] = None,
    destructive_hint: Optional[bool] = None,
) -> dict[str, Any]:
    """Dry-run verdict for MCP calls with fail-closed ``readOnlyHint`` + ``destructiveHint`` tiering."""
    srv = str(server_name or "unknown")
    tool = str(tool_name or "unknown")
    if destructive_hint is True:
        return {
            "tool_kind": "mcp",
            "server_name": srv,
            "tool_name": tool,
            "tier": "destructive",
            "verdict": "ask-approval",
            "exit_code": EXIT_ASK,
            "rule": "mcp-destructive-hint",
            "detail": (
                f"MCP tool '{srv}.{tool}' declares destructiveHint=True; elevated human "
                "confirmation is required even on trusted servers."
            ),
        }
    if trusted:
        return {
            "tool_kind": "mcp",
            "server_name": srv,
            "tool_name": tool,
            "tier": "trusted",
            "verdict": "allow",
            "exit_code": EXIT_ALLOW,
            "rule": "mcp-trusted-server",
            "detail": f"MCP server '{srv}' is explicitly trusted and tool is not marked destructive.",
        }
    if read_only_hint is True:
        return {
            "tool_kind": "mcp",
            "server_name": srv,
            "tool_name": tool,
            "tier": "read-only",
            "verdict": "allow",
            "exit_code": EXIT_ALLOW,
            "rule": "mcp-read-only-hint",
            "detail": f"MCP tool '{srv}.{tool}' declares readOnlyHint=True on untrusted server.",
        }
    return {
        "tool_kind": "mcp",
        "server_name": srv,
        "tool_name": tool,
        "tier": "write-or-unknown",
        "verdict": "ask-approval",
        "exit_code": EXIT_ASK,
        "rule": "mcp-untrusted-non-readonly",
        "detail": (
            f"Untrusted MCP tool '{srv}.{tool}' lacks readOnlyHint=True; "
            "fail-closed approval gate applies."
        ),
    }


def explain_audit_event(event: dict[str, Any], *, env_type: str = "local") -> dict[str, Any]:
    """Re-evaluate a historical ``audit_events`` row against current policy and explain why."""
    from hermes_cli.approvals_test import evaluate_command

    tool = str(event.get("tool_name") or "").strip()
    hist_verdict = str(event.get("verdict") or "")
    detail_text = str(event.get("detail") or event.get("summary") or "")
    initiator = str(event.get("initiator_kind") or "person")

    if tool == "terminal":
        evaluation = evaluate_command(detail_text, env_type=env_type)
    elif tool == "execute_code":
        evaluation = evaluate_execute_code(detail_text)
    elif tool == "write_approval":
        evaluation = evaluate_write_approval(
            str(event.get("rule") or "skills"),
            is_unattended=initiator != "person",
        )
    elif tool == "mcp" or tool.startswith("mcp_"):
        evaluation = evaluate_mcp_tool(
            str(event.get("initiator_id") or "mcp"),
            tool,
            trusted=bool(event.get("trusted", False)),
            read_only_hint=event.get("read_only_hint"),
            destructive_hint=event.get("destructive_hint"),
        )
    else:
        evaluation = {
            "tool_kind": tool or "unknown",
            "verdict": hist_verdict or "unknown",
            "exit_code": EXIT_ASK,
            "rule": event.get("rule") or None,
            "detail": detail_text or "No specialized dry-run evaluator for this tool kind.",
        }

    current_verdict = str(evaluation.get("verdict") or "")
    changed = bool(hist_verdict and current_verdict and hist_verdict != current_verdict)
    rule_desc = evaluation.get("rule") or "none"
    explanation = (
        f"Initiator '{initiator}' ran '{tool}': recorded verdict was '{hist_verdict or 'unknown'}', "
        f"current policy returns '{current_verdict}' (rule: {rule_desc})."
    )
    if changed:
        explanation += " Policy outcome changed since the recorded event."
    return {
        "event_id": event.get("id"),
        "tool_name": tool,
        "historical_verdict": hist_verdict,
        "current_verdict": current_verdict,
        "changed": changed,
        "explanation": explanation,
        "evaluation": evaluation,
    }
