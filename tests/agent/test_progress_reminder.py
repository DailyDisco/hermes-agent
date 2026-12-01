"""Tests for sticky, non-persisted silent-step progress reminders."""

from __future__ import annotations

from types import SimpleNamespace

from agent.anthropic_message_convert import convert_messages_to_anthropic
from agent.progress_reminder import (
    REMINDER_IN_TURN,
    SILENT_STEPS,
    apply_silent_step_reminders,
    message_kind,
    reminder_places,
    should_apply_progress_reminders,
)


def _silent_step(idx: int) -> list[dict]:
    return [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": f"call_{idx}",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{}"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": f"call_{idx}",
            "content": f"result {idx}",
        },
    ]


def _agent(**kwargs):
    defaults = {"platform": "cli", "quiet_mode": False}
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


def test_under_threshold_adds_no_reminder():
    msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]
    for i in range(SILENT_STEPS - 1):
        msgs.extend(_silent_step(i))

    out = apply_silent_step_reminders(_agent(), msgs)
    assert out == msgs
    assert all(m.get("content") != REMINDER_IN_TURN for m in out)


def test_five_silent_steps_inserts_user_reminder_pinned_across_later_steps():
    msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "go"}]
    for i in range(SILENT_STEPS):
        msgs.extend(_silent_step(i))

    snapshot = [dict(m) for m in msgs]
    out_step5 = apply_silent_step_reminders(_agent(), msgs)

    # Original list untouched
    assert msgs == snapshot
    # Reminder placed after 5th step's last tool result as role=user (never role=system)
    expected_idx = len(msgs)
    assert len(out_step5) == len(msgs) + 1
    assert out_step5[expected_idx] == {"role": "user", "content": REMINDER_IN_TURN}

    # Steps 6 and 7 keep the reminder pinned at the exact same position (prefix-cache safe)
    msgs_step6 = list(msgs) + _silent_step(5)
    out_step6 = apply_silent_step_reminders(_agent(), msgs_step6)
    assert out_step6[expected_idx] == {"role": "user", "content": REMINDER_IN_TURN}
    assert sum(1 for m in out_step6 if m.get("content") == REMINDER_IN_TURN) == 1

    msgs_step7 = list(msgs_step6) + _silent_step(6)
    out_step7 = apply_silent_step_reminders(_agent(), msgs_step7)
    assert out_step7[expected_idx] == {"role": "user", "content": REMINDER_IN_TURN}
    assert sum(1 for m in out_step7 if m.get("content") == REMINDER_IN_TURN) == 1
    assert out_step7[: expected_idx + 1] == out_step5


def test_visible_text_or_user_turn_resets_counter():
    msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "go"}]
    for i in range(5):
        msgs.extend(_silent_step(i))
    # Model speaks to user -> resets silent counter
    msgs.append({"role": "assistant", "content": "Working on the second half now."})
    # Another 5 silent steps -> triggers a second reminder
    for i in range(5, 10):
        msgs.extend(_silent_step(i))

    out = apply_silent_step_reminders(_agent(), msgs)
    reminder_indices = [i for i, m in enumerate(out) if m.get("content") == REMINDER_IN_TURN]
    assert len(reminder_indices) == 2

    # Also test user message reset after 4 silent steps
    msgs2 = [{"role": "user", "content": "start"}]
    for i in range(4):
        msgs2.extend(_silent_step(i))
    msgs2.append({"role": "user", "content": "next"})
    for i in range(4, 8):
        msgs2.extend(_silent_step(i))
    assert apply_silent_step_reminders(_agent(), msgs2) == msgs2


def test_never_inserts_reminder_directly_before_person_message():
    msgs = [{"role": "user", "content": "go"}]
    for i in range(5):
        msgs.extend(_silent_step(i))
    msgs.append({"role": "user", "content": "actually stop"})

    kinds = [message_kind(m) for m in msgs]
    assert reminder_places(kinds) == []
    assert apply_silent_step_reminders(_agent(), msgs) == msgs


def test_parallel_tool_results_place_reminder_after_last_result():
    msgs = [{"role": "user", "content": "go"}]
    for i in range(4):
        msgs.extend(_silent_step(i))
    msgs.append(
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "p1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
                {"id": "p2", "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
            ],
        }
    )
    msgs.append({"role": "tool", "tool_call_id": "p1", "content": "r1"})
    msgs.append({"role": "tool", "tool_call_id": "p2", "content": "r2"})

    out = apply_silent_step_reminders(_agent(), msgs)
    assert out[-1] == {"role": "user", "content": REMINDER_IN_TURN}
    assert out[-2]["tool_call_id"] == "p2"


def test_surface_filtering_and_idempotency():
    for plat in ("cron", "subagent", "batch", "webhook", "api", "acp", "eval", "headless"):
        assert not should_apply_progress_reminders(_agent(platform=plat))
    assert not should_apply_progress_reminders(_agent(platform="", quiet_mode=True))
    assert not should_apply_progress_reminders(_agent(_is_subagent=True))
    assert not should_apply_progress_reminders(_agent(_disable_progress_reminder=True))
    for plat in ("cli", "telegram", "web", "desktop", "discord"):
        assert should_apply_progress_reminders(_agent(platform=plat))

    msgs = [{"role": "user", "content": "go"}]
    for i in range(5):
        msgs.extend(_silent_step(i))

    once = apply_silent_step_reminders(_agent(platform="cli"), msgs)
    twice = apply_silent_step_reminders(_agent(platform="cli"), once)
    assert twice == once


def test_anthropic_conversion_preserves_system_prompt():
    msgs = [{"role": "system", "content": "ORIGINAL_SYSTEM_PROMPT"}, {"role": "user", "content": "go"}]
    for i in range(5):
        msgs.extend(_silent_step(i))

    out = apply_silent_step_reminders(_agent(), msgs)
    system_prompt, anthropic_msgs = convert_messages_to_anthropic(out)

    assert system_prompt == "ORIGINAL_SYSTEM_PROMPT"
    assert any(
        isinstance(m.get("content"), list)
        and any(b.get("type") == "text" and REMINDER_IN_TURN in b.get("text", "") for b in m["content"])
        for m in anthropic_msgs
        if m.get("role") == "user"
    )
