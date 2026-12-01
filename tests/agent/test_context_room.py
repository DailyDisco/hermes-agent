"""Tests for request-only progressive overflow stages and recall_earlier_results."""

from __future__ import annotations

from types import SimpleNamespace

from agent.context_room import (
    CLEAR_AT_LEAST_TOKENS,
    CUT_AT,
    CUT_NOTE,
    RECALL_EARLIER_RESULTS,
    RECALL_LIMIT,
    STAGES,
    OverflowStage,
    build_stage_view,
    clear_old_results,
    cleared_note,
    cut_earlier,
    recall_earlier_results,
)
from agent.turn_request_assembly import assemble_api_request


def _tool_turn(idx: int, body: str, name: str = "read_file", args: str = "{}") -> list[dict]:
    return [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": f"call_{idx}",
                    "type": "function",
                    "function": {"name": name, "arguments": args},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": f"call_{idx}",
            "name": name,
            "content": body,
        },
    ]


def test_clear_old_results_respects_keep_never_cleared_and_at_least():
    big = "x" * 60_000
    msgs = [{"role": "user", "content": "start"}]
    msgs.extend(_tool_turn(0, big, name="read_file"))
    msgs.extend(_tool_turn(1, big, name="tool_search"))
    msgs.extend(_tool_turn(2, big, name="terminal"))
    msgs.extend(_tool_turn(3, "latest", name="read_file"))

    stage = OverflowStage(keep=1, trigger=0, at_least=CLEAR_AT_LEAST_TOKENS, cut=False)
    out = clear_old_results(msgs, stage)

    # Original list & dicts never mutated
    assert msgs[2]["content"] == big
    # call_0 and call_2 cleared; tool_search (never cleared) and call_3 (kept) intact
    assert out[2]["content"] == cleared_note("call_0")
    assert out[4]["content"] == big
    assert out[6]["content"] == cleared_note("call_2")
    assert out[8]["content"] == "latest"


def test_cut_earlier_preserves_latest_user_and_protected_loop():
    long_text = "A" * (CUT_AT + 500)
    msgs = [
        {"role": "system", "content": long_text},
        {"role": "user", "content": long_text},
        {
            "role": "assistant",
            "content": [{"type": "thinking", "thinking": "secret", "signature": "sig"}, {"type": "text", "text": long_text}],
            "reasoning_content": "old reasoning",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "write_file", "arguments": long_text}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
        {"role": "user", "content": long_text},
        {
            "role": "assistant",
            "content": [{"type": "thinking", "thinking": "active", "signature": "sig_active"}],
            "reasoning_content": "active reasoning",
        },
    ]

    out = cut_earlier(msgs, protected_start_idx=5)

    # System prompt untouched
    assert out[0]["content"] == long_text
    # Earlier user truncated
    assert out[1]["content"].endswith(CUT_NOTE)
    # Earlier assistant lost reasoning & oversized args, text cut
    assert "reasoning_content" not in out[2]
    assert [b["type"] for b in out[2]["content"]] == ["text"]
    assert out[2]["content"][0]["text"].endswith(CUT_NOTE)
    assert out[2]["tool_calls"][0]["function"]["arguments"] == "{}"
    # Latest user & protected active loop untouched
    assert out[4]["content"] == long_text
    assert out[5]["reasoning_content"] == "active reasoning"
    assert out[5]["content"][0]["signature"] == "sig_active"


def test_build_stage_view_and_clears_on_server():
    big = "z" * 10_000
    msgs = [{"role": "user", "content": "go"}]
    for i in range(5):
        msgs.extend(_tool_turn(i, big))

    assert build_stage_view(msgs, stage=0, clears_on_server=True) == msgs
    stage3 = build_stage_view(msgs, stage=len(STAGES) - 1, clears_on_server=False)
    cleared_count = sum(1 for m in stage3 if m.get("role") == "tool" and "recall_earlier_results" in m.get("content", ""))
    assert cleared_count == 5


def test_recall_earlier_results_by_id_keywords_and_limit():
    msgs = [{"role": "user", "content": "go"}]
    msgs.extend(_tool_turn(1, "alpha needle beta", name="read_file", args='{"path": "foo.py"}'))
    msgs.extend(_tool_turn(2, "gamma needle delta", name="terminal", args='{"cmd": "ls"}'))
    msgs.extend(_tool_turn(3, "call_1 output copy", name=RECALL_EARLIER_RESULTS))
    msgs.extend(_tool_turn(4, "huge " + ("q" * (RECALL_LIMIT + 500)), name="read_file"))

    by_id = recall_earlier_results(msgs, call_id="call_1")
    assert 'Result of read_file (call_id "call_1")' in by_id
    assert "alpha needle beta" in by_id

    by_words = recall_earlier_results(msgs, words="needle delta")
    assert "gamma needle delta" in by_words
    assert "alpha needle beta" not in by_words

    missing = recall_earlier_results(msgs, call_id="nope")
    assert 'No earlier result in this conversation has call_id "nope".' == missing

    capped = recall_earlier_results(msgs, call_id="call_4")
    assert "Cut here: what was recalled ran past" in capped


def test_assemble_api_request_applies_overflow_stage_only_when_nonzero(monkeypatch):
    # Minimal smoke check for assemble_api_request hook without altering persisted history
    import sys

    import agent.turn_request_assembly as tra

    monkeypatch.setattr(
        tra,
        "build_api_messages",
        lambda agent, messages, **kw: ([dict(m) for m in messages], "sys"),
    )
    monkeypatch.setattr(tra, "add_empty_response_retry_hint", lambda agent, api_messages: "")
    monkeypatch.setattr(tra, "anchored_context_tokens", lambda *a, **kw: 100)

    agent = SimpleNamespace(
        prefill_messages=[],
        api_mode="anthropic_messages",
        provider="anthropic",
        model="claude-sonnet-4-6",
        base_url="",
        tools=[],
        _use_prompt_caching=False,
        _overflow_stage=3,
        _current_tool_loop_start=None,
        platform="cli",
        quiet_mode=False,
        _sanitize_api_messages=lambda msgs: msgs,
        _drop_thinking_only_and_merge_users=lambda msgs, **kw: msgs,
    )
    monkeypatch.setattr("agent.anthropic_thinking_replay.apply_rejected_thinking_suppression", lambda a, m: None)
    monkeypatch.setattr("agent.context_compressor.evict_stale_outbound_tool_images", lambda m, ids: None)
    monkeypatch.setattr("agent.image_eviction_policy.outbound_retired_image_ids", lambda a: set())
    fake_loop = SimpleNamespace(
        _CODEX_INCOMPLETE_NUDGE="__codex_nudge__",
        _apply_context_engine_selection=lambda a, am, m, s, **kw: am,
        _canonicalize_api_tool_calls=lambda m: None,
        _clone_message_for_send=lambda m: dict(m),
        _midturn_request_pressure_tokens=lambda *a: 100,
        _pressure_with_real_floor=lambda c, t: t,
    )
    monkeypatch.setitem(sys.modules, "agent.conversation_loop", fake_loop)
    monkeypatch.setattr("agent.model_metadata.estimate_messages_tokens_rough", lambda *a, **kw: 100)
    monkeypatch.setattr("agent.model_metadata.estimate_tokens_rough", lambda *a: 0)
    monkeypatch.setattr("agent.turn_context._agent_stale_thinking_on_wire", lambda a: False)

    msgs = [{"role": "user", "content": "start"}] + _tool_turn(0, "X" * 500) + [{"role": "user", "content": "next"}]
    assembled = assemble_api_request(
        agent,
        messages=msgs,
        current_turn_user_idx=3,
        _ext_prefetch_cache=None,
        _plugin_user_context=None,
        moa_config=None,
        active_system_prompt="sys",
        original_user_message="next",
        pending_moa_prepared_request=None,
        request_logger=None,
    )
    assert assembled.api_messages[2]["content"] == cleared_note("call_0")
    assert msgs[2]["content"] == "X" * 500
