"""Unified action-provenance audit ledger and formula-safe CSV export.

Adapted from CopilotKit/openbot's ``docs/architecture.md`` and ``app/src/lib/computers/activity.ts``
patterns: records tool/policy decisions with ``initiator_kind`` / ``initiator_id`` provenance,
supports "Nobody watching" (unattended initiator) filtering, and neutralizes spreadsheet
formula-injection characters on CSV export.
"""

from __future__ import annotations

import csv
import io
import sqlite3
import time
from typing import Any, Optional, Sequence

INITIATOR_KINDS: frozenset[str] = frozenset({
    "person",
    "cron",
    "kanban",
    "goal",
    "delegation",
    "webhook",
    "api",
})

UNATTENDED_INITIATOR_KINDS: frozenset[str] = frozenset({
    "cron",
    "kanban",
    "goal",
    "delegation",
    "webhook",
    "api",
})

AUDIT_EVENTS_DDL = """
CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at REAL NOT NULL,
    initiator_kind TEXT NOT NULL DEFAULT 'person',
    initiator_id TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    tool_name TEXT NOT NULL,
    verdict TEXT NOT NULL,
    rule TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_audit_events_created_at ON audit_events(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_events_initiator ON audit_events(initiator_kind, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_events_tool ON audit_events(tool_name, created_at DESC);
"""

_CSV_COLUMNS = (
    "id",
    "created_at",
    "initiator_kind",
    "initiator_id",
    "session_id",
    "tool_name",
    "verdict",
    "rule",
    "detail",
    "summary",
)
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def normalize_initiator_kind(kind: Optional[str]) -> str:
    """Normalize *kind* to a known initiator category, defaulting to ``'person'``."""
    raw = str(kind or "").strip().lower()
    return raw if raw in INITIATOR_KINDS else "person"


def ensure_audit_events_table(conn: sqlite3.Connection) -> None:
    """Create the ``audit_events`` table and indexes if not already present."""
    conn.executescript(AUDIT_EVENTS_DDL)


def record_audit_event(
    conn: sqlite3.Connection,
    *,
    tool_name: str,
    verdict: str,
    initiator_kind: str = "person",
    initiator_id: str = "",
    session_id: str = "",
    rule: str = "",
    detail: str = "",
    summary: str = "",
    created_at: Optional[float] = None,
) -> int:
    """Persist one redacted tool/policy audit event and return its row id."""
    from agent.redact import redact_sensitive_text

    ts = float(created_at) if created_at is not None else time.time()
    kind = normalize_initiator_kind(initiator_kind)
    safe_detail = redact_sensitive_text(str(detail or ""), force=False)
    safe_summary = redact_sensitive_text(str(summary or ""), force=False)

    cur = conn.execute(
        """
        INSERT INTO audit_events (
            created_at, initiator_kind, initiator_id, session_id,
            tool_name, verdict, rule, detail, summary
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            ts,
            kind,
            str(initiator_id or ""),
            str(session_id or ""),
            str(tool_name or ""),
            str(verdict or ""),
            str(rule or ""),
            safe_detail,
            safe_summary,
        ),
    )
    conn.commit()
    return int(cur.lastrowid or 0)


def query_audit_events(
    conn: sqlite3.Connection,
    *,
    initiator_kind: Optional[str] = None,
    unattended_only: bool = False,
    tool_name: Optional[str] = None,
    verdict: Optional[str] = None,
    session_id: Optional[str] = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Query ``audit_events`` newest-first with optional provenance and tool filters."""
    clauses: list[str] = []
    params: list[Any] = []
    if unattended_only:
        kinds = sorted(UNATTENDED_INITIATOR_KINDS)
        placeholders = ",".join("?" for _ in kinds)
        clauses.append(f"initiator_kind IN ({placeholders})")
        params.extend(kinds)
    elif initiator_kind is not None:
        clauses.append("initiator_kind = ?")
        params.append(normalize_initiator_kind(initiator_kind))

    if tool_name:
        clauses.append("tool_name = ?")
        params.append(str(tool_name))
    if verdict:
        clauses.append("verdict = ?")
        params.append(str(verdict))
    if session_id:
        clauses.append("session_id = ?")
        params.append(str(session_id))

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    safe_limit = max(1, min(int(limit), 10_000))
    params.append(safe_limit)

    prev_factory = conn.row_factory
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            f"""
            SELECT id, created_at, initiator_kind, initiator_id, session_id,
                   tool_name, verdict, rule, detail, summary
            FROM audit_events
            {where_sql}
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.row_factory = prev_factory


def csv_formula_safe(value: Any) -> str:
    """Prefix leading spreadsheet formula triggers (``=``, ``+``, ``-``, ``@``) with ``'``."""
    text = "" if value is None else str(value)
    stripped = text.lstrip(" ")
    if text.startswith(_FORMULA_PREFIXES) or (stripped and stripped[0] in _FORMULA_PREFIXES):
        return f"'{text}"
    return text


def export_audit_events_csv(events: Sequence[dict[str, Any]]) -> str:
    """Serialize *events* to formula-safe CSV text."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(_CSV_COLUMNS)
    for event in events:
        writer.writerow([csv_formula_safe(event.get(col, "")) for col in _CSV_COLUMNS])
    return buf.getvalue()
