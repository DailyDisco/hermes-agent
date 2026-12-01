"""Tests for multi-part routine checklist closure and unattended cron framing."""

from __future__ import annotations

from cron import scheduler_prompt
from cron.routine_checklist import (
    MOST_PARTS,
    OpenPart,
    checklist_closure_note,
    format_open_parts_nudge,
    open_parts,
    routine_parts,
)


def test_routine_parts_lists_inline_and_bounds():
    numbered = "1. Pull open Linear issues\n  - ignore nested bullet\n2. Compare with Notion\n3. Rank priorities"
    assert routine_parts(numbered) == [
        "Pull open Linear issues",
        "Compare with Notion",
        "Rank priorities",
    ]

    bulleted = "- Check disk space\n* Verify backups"
    assert routine_parts(bulleted) == ["Check disk space", "Verify backups"]

    inline = "Steps: 1) read metrics 2) check error logs 3) summarize findings"
    assert routine_parts(inline) == [
        "read metrics",
        "check error logs",
        "summarize findings",
    ]

    assert routine_parts("1. Single item only") == []
    eleven = "\n".join(f"{i}. Item {i}" for i in range(1, MOST_PARTS + 2))
    assert routine_parts(eleven) == []


def test_open_parts_number_and_prefix_closure():
    parts = [
        "Pull open Linear issues from engineering board",
        "Compare findings against release checklist",
        "Post summary to team status channel",
    ]
    reply = (
        "1. Done - pulled 12 issues.\n"
        "- **#2** Blocked (no access to release page)\n"
    )
    missing = open_parts(parts, reply)
    assert missing == [OpenPart(number=3, text="Post summary to team status channel")]

    # Prefix-word closure without leading number
    reply_by_words = reply + "Post summary to team status channel: Skipped because nothing changed."
    assert open_parts(parts, reply_by_words) == []

    # Nudge formatting
    nudge = format_open_parts_nudge(missing)
    assert "3) Post summary to team status channel" in nudge
    assert format_open_parts_nudge([]) == ""


def test_build_job_prompt_includes_unattended_and_conditional_checklist(monkeypatch):
    monkeypatch.setattr(
        scheduler_prompt,
        "_scan_assembled_cron_prompt",
        lambda assembled, *a, **kw: assembled,
    )

    single_prompt = scheduler_prompt._build_job_prompt(
        {"id": "j1", "name": "Single", "prompt": "Check service health."},
    )
    assert "UNATTENDED: Nobody is watching this run" in single_prompt
    assert "CHECKLIST CLOSURE" not in single_prompt

    multi_prompt = scheduler_prompt._build_job_prompt(
        {
            "id": "j2",
            "name": "Multi",
            "prompt": "1. Pull metrics\n2. Check errors\n3. Summarize",
        },
    )
    assert "UNATTENDED: Nobody is watching this run" in multi_prompt
    assert "CHECKLIST CLOSURE (3 parts)" in multi_prompt
    assert checklist_closure_note(["a"]) == ""
