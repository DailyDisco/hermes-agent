"""Tests for unified audit_events provenance ledger and formula-safe CSV export."""

from __future__ import annotations

import sqlite3

from persistence.sqlite._schema_ddl import SCHEMA_SQL
from persistence.sqlite.audit_events import (
    csv_formula_safe,
    ensure_audit_events_table,
    export_audit_events_csv,
    query_audit_events,
    record_audit_event,
)


def test_schema_ddl_and_record_with_unattended_filter():
    conn = sqlite3.connect(":memory:")
    conn.executescript(SCHEMA_SQL)
    ensure_audit_events_table(conn)

    id1 = record_audit_event(
        conn,
        tool_name="terminal",
        verdict="allow",
        initiator_kind="person",
        initiator_id="user-1",
        session_id="s1",
        detail="ls -la",
        created_at=100.0,
    )
    id2 = record_audit_event(
        conn,
        tool_name="terminal",
        verdict="user-deny",
        initiator_kind="cron",
        initiator_id="job-nightly",
        session_id="s2",
        rule="approvals.deny",
        detail="curl https://x.test --password=supersecret",
        summary="Blocked unattended command",
        created_at=200.0,
    )
    id3 = record_audit_event(
        conn,
        tool_name="mcp",
        verdict="ask-approval",
        initiator_kind="delegation",
        initiator_id="child-1",
        session_id="s3",
        detail="mcp_linear_delete_issue",
        created_at=300.0,
    )

    assert id1 < id2 < id3
    all_rows = query_audit_events(conn)
    assert [r["id"] for r in all_rows] == [id3, id2, id1]
    # Secret scrubbed before persisting
    cron_row = next(r for r in all_rows if r["id"] == id2)
    assert "supersecret" not in cron_row["detail"]

    # "Nobody watching" filter excludes person-initiated events
    unattended = query_audit_events(conn, unattended_only=True)
    assert [r["initiator_kind"] for r in unattended] == ["delegation", "cron"]


def test_csv_formula_safe_and_export():
    assert csv_formula_safe("=CMD('calc')") == "'=CMD('calc')"
    assert csv_formula_safe("+1+1") == "'+1+1"
    assert csv_formula_safe("-2+3") == "'-2+3"
    assert csv_formula_safe("@SUM(A1:A2)") == "'@SUM(A1:A2)"
    assert csv_formula_safe("  =1+1") == "'  =1+1"
    assert csv_formula_safe("normal text") == "normal text"

    csv_text = export_audit_events_csv([
        {
            "id": 1,
            "created_at": 123.0,
            "initiator_kind": "cron",
            "initiator_id": "=bad",
            "session_id": "s1",
            "tool_name": "terminal",
            "verdict": "user-deny",
            "rule": "+rule",
            "detail": "@detail",
            "summary": "-summary",
        }
    ])
    lines = csv_text.strip().splitlines()
    assert lines[0].startswith("id,created_at,initiator_kind")
    assert "'=bad" in lines[1]
    assert "'+rule" in lines[1]
    assert "'@detail" in lines[1]
    assert "'-summary" in lines[1]
