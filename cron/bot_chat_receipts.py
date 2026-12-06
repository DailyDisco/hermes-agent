"""Project terminal Bot Chat receipts onto script cron runs without delivering anything."""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection
from typing import Any, Mapping

from cron import executions
from cron.jobs_error_text import sanitize_persisted_error
from hermes_constants import get_hermes_home

_VERIFICATION_FIELDS = ("last_delivery_queued", "last_delivery_unverified", "last_delivery_reached_none")
_BOT_CHAT_FAILURES = ("failed", "cancelled", "ambiguous")


def delivery_key(source: Path, job_id: str, execution_id: str, target: Path) -> str:
    """Stable id shared by the producer and the legacy-record execution fence."""
    return hashlib.sha256(json.dumps(
        [str(source), job_id, execution_id, str(target)], ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()


def verification_fields(job: dict[str, Any], *, include_delivery: bool = True) -> dict[str, Any]:
    fields = {key: job.get(key) if include_delivery else None for key in _VERIFICATION_FIELDS}
    if fields["last_delivery_queued"]:
        fields["_bot_chat_other_delivered"] = bool(job.get("_bot_chat_other_delivered"))
    return fields


def pending_metadata(job: dict[str, Any]) -> dict[str, Any] | None:
    targets = job.get("last_delivery_queued")
    if not job.get("no_agent") or not isinstance(targets, dict) or not targets:
        return None
    return {"targets": targets, "other_delivered": bool(job.get("_bot_chat_other_delivered"))}


def _target_home(source: Path, target: str) -> Path:
    from hermes_cli.profiles import get_profile_dir

    if target == "bot-chat:(own)":
        return source
    return get_profile_dir(target.removeprefix("bot-chat:")).resolve()


def _bound_targets(source: Path, job_id: str, execution_id: str, targets: Any) -> list[tuple[Path, str]]:
    """Reject an entire group when any receipt is not bound to this exact execution."""
    if not isinstance(targets, dict) or not targets:
        return []
    bound = []
    try:
        for name, metadata in targets.items():
            if not isinstance(name, str) or not name.startswith("bot-chat:") or not isinstance(metadata, dict):
                return []
            home = _target_home(source, name)
            key = delivery_key(source, job_id, execution_id, home)
            if metadata.get("delivery_id") != key or metadata.get("status") not in ("queued", "claimed"):
                return []
            bound.append((home, key))
    except (OSError, ValueError):
        return []
    return bound


def _deferred_status(source: Path, target: Path, key: str) -> str | None:
    """The legacy handoff can close as suppressed/unverified without a mailbox admission."""
    path = source / "cron" / "bot_chat_pending" / f"{key}.json"
    try:
        record = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or (record.get("id"), record.get("home")) != (key, str(target)):
        return None
    status = record.get("status")
    return status if status in ("suppressed", "ambiguous") else None


def _receipt_status(source: Path, target: Path, key: str) -> str | None:
    from tools.bot_live_delivery import _read, _root, read_delivery_result

    try:
        # POSIX mailbox publication is atomic. Avoid the poller's lock preparation, which
        # creates a lockfile and chmods the mailbox. Windows may fall back to in-place writes.
        record = (read_delivery_result(target, key) if os.name == "nt"
                  else _read(_root(target) / f"{key}.json"))
    except (OSError, ValueError):
        return None  # unreadable is not an outcome
    if record is None:
        return _deferred_status(source, target, key)
    owner = record.get("owner")
    profile = record.get("profile_home") or (owner.get("profile_home") if isinstance(owner, dict) else None)
    if (record.get("delivery_id"), profile) != (key, str(target)):
        return None
    status = record.get("status")
    if status == "ambiguous" and record.get("principal_id") and not record.get("admission_id"):
        return None  # a canonical pre-admission pin is not a terminal receipt
    return status if status in ("settled", *_BOT_CHAT_FAILURES) else None


def _aggregate(source: Path, job_id: str, execution_id: str, pending: dict[str, Any]) -> tuple[str, str | None] | None:
    metadata = pending.get("targets")
    if not isinstance(metadata, dict):
        return None
    if canonical := metadata.get("canonical"):
        return _gateway_handoff(source, job_id, execution_id, canonical)
    targets = _bound_targets(source, job_id, execution_id, metadata)
    if not targets:
        return None
    statuses = [_receipt_status(source, target, key) for target, key in targets]
    if None in statuses:
        return None
    failures = [f"{status}: {statuses.count(status)}" for status in _BOT_CHAT_FAILURES if status in statuses]
    if failures:
        return "failed", f"Bot Chat delivery not confirmed ({', '.join(failures)})"
    if "settled" in statuses or pending.get("other_delivered"):
        return "delivered", None
    return "suppressed", None


def _bookkeeping_time_matches(job: dict[str, Any], execution: dict[str, Any]) -> bool:
    """Legacy scripts did not stamp completion IDs; require their run time inside the attempt."""
    try:
        lower = datetime.fromisoformat(execution["started_at"] or execution["claimed_at"])
        last_run = datetime.fromisoformat(job["last_run_at"])
        upper = datetime.fromisoformat(execution["finished_at"])
        return lower <= last_run <= upper
    except (KeyError, TypeError, ValueError):
        return False


def _is_current_report(job: dict[str, Any], execution: dict[str, Any], targets: Any) -> bool:
    if not job.get("no_agent") or job.get("fire_claim") or job.get("last_delivery_queued") != targets:
        return False
    if job.get("last_status") not in ("delivery_queued", "delivery_failed", "error", "blocked_config"):
        return False
    stamp = job.get("last_delivery_queued_execution_id")
    if stamp is not None:
        return stamp == execution["id"]
    # On older builds the last mark had no script execution ID. Never bypass an existing
    # completion fence, and require the exact target hashes as well as the run timestamp.
    return not job.get("canonical_completions") and _bookkeeping_time_matches(job, execution)


def _apply_report(job: dict[str, Any], error: str | None) -> None:
    if job["last_status"] == "delivery_queued":
        job["last_status"] = "delivery_failed" if error or job.get("last_delivery_error") else "ok"
    if error:
        # The generic marker contains status only; do not write target reply or provider errors.
        prior = job.get("last_delivery_error")
        job["last_delivery_error"] = sanitize_persisted_error(f"{error}; {prior}" if prior else error)
    job["last_delivery_queued"] = None
    job.pop("last_delivery_queued_execution_id", None)


def _adopt_legacy(source: Path, jobs: dict[str, dict[str, Any]], expected: Mapping[str, str] | None) -> None:
    legacy = [job_id for job_id, job in jobs.items()
              if (expected is None or job_id in expected) and job.get("no_agent")
              and job.get("last_delivery_queued") and not job.get("last_delivery_queued_execution_id")]
    if not legacy:
        return
    with executions.bot_chat_reconciliation() as conn:
        latest = executions.latest_bot_chat_attempts(conn, legacy)
    for job_id in legacy:
        row = latest.get(job_id)
        if (not row or row.get("bot_chat_pending") or row["status"] not in ("completed", "failed")
                or row["delivery_outcome"] not in ("queued", "failed")
                or (expected is not None and expected[job_id] != row["id"])):
            continue
        job = jobs[job_id]
        metadata = pending_metadata(job)
        if not metadata or not _is_current_report(job, row, metadata["targets"]):
            continue
        if expected is not None and (row["status"] != "completed" or row["delivery_outcome"] != "queued"
                or job.get("last_status") != "delivery_queued"
                or job.get("last_delivery_error") or _aggregate(source, job_id, row["id"], metadata) != ("delivered", None)):
            continue  # narrow maintenance never writes pending or unsuccessful legacy records
        if _bound_targets(source, job_id, row["id"], metadata["targets"]):
            executions.remember_legacy_bot_chat(row["id"], metadata)


def _gateway_handoff(
    source: Path, job_id: str, execution_id: str, canonical: Any,
) -> tuple[str, str | None] | None:
    from cron.delivery_queue import get_status, queue_path

    if not isinstance(canonical, dict) or canonical.get("execution_id") != execution_id or not queue_path().is_file():
        return None
    queued = get_status(execution_id)
    if not queued or queued["status"] in ("pending", "delivering"):
        return None
    verification = queued.get("bot_chat_verification") or {}
    status = queued["status"]
    if targets := verification.get("last_delivery_queued"):
        if "canonical" in targets:
            return None
        result = _aggregate(source, job_id, execution_id, {
            "targets": targets, "other_delivered": verification.get("_bot_chat_other_delivered"),
        })
        if result is None or result[0] == "failed":
            return result
        status = result[0] if status != "failed" else status
    if status in ("failed", "unknown"):
        return "failed", "Cron delivery was not confirmed by the gateway"
    return (status, None) if status in ("delivered", "suppressed") else None


def _apply_terminal_reports(
    conn: Connection, stored: list[dict[str, Any]], jobs: dict[str, dict[str, Any]],
    finished: list[tuple[str, str, dict[str, Any], str, str | None]],
) -> int:
    from cron.jobs import save_jobs

    latest = executions.latest_bot_chat_attempts(conn, [job_id for job_id, *_ in finished])
    settled = 0
    report_changed = False
    for job_id, execution_id, metadata, outcome, error in finished:
        if not executions.settle_bot_chat_execution(conn, execution_id, outcome):
            continue
        settled += 1
        job = jobs.get(job_id)
        current = latest.get(job_id)
        if (job and current and current["id"] == execution_id
                and _is_current_report(job, current, metadata["targets"])):
            _apply_report(job, error)
            report_changed = True
    # Commit the ledger after the report. If this process dies during either write, the
    # ledger rolls back and its already-committed receipt link is available to the next pass.
    if report_changed:
        save_jobs(stored)
    return settled


def _reconcile(source: Path, stored: list[dict[str, Any]], expected: Mapping[str, str] | None) -> int:
    jobs = {job["id"]: job for job in stored if isinstance(job, dict) and isinstance(job.get("id"), str)}
    _adopt_legacy(source, jobs, expected)
    finished = []
    for row in executions.pending_bot_chat_executions(expected):
        job_id, execution_id = row["job_id"], row["id"]
        try:
            metadata = json.loads(row["bot_chat_pending"])
        except (TypeError, ValueError):
            continue
        if not isinstance(metadata, dict) or (result := _aggregate(source, job_id, execution_id, metadata)) is None:
            continue
        if expected is None or result == ("delivered", None):
            finished.append((job_id, execution_id, metadata, *result))
    if not finished:
        return 0
    with executions.bot_chat_reconciliation() as conn:
        return _apply_terminal_reports(conn, stored, jobs, finished)


def reconcile_bot_chat_receipts(expected: Mapping[str, str] | None = None) -> int:
    """Reconcile local receipt metadata; a maintenance allowlist pins job IDs to execution IDs.

    The normal path does not run jobs. A supplied allowlist limits observation and writeback to
    those exact executions with successful receipts, and never attempts to repair a corrupt store.
    """
    from cron.jobs import _jobs_lock, _peek_jobs_unlocked

    if expected is not None and not expected:
        return 0
    source = get_hermes_home().resolve()
    if not (executions.EXECUTIONS_FILE or source / "cron" / "executions.db").is_file():
        return 0
    with _jobs_lock(require_cross_process=True) as acquired:
        if not acquired:
            return 0
        jobs = _peek_jobs_unlocked()
        if jobs is None:
            return 0
        return _reconcile(source, jobs, expected)
