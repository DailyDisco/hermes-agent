"""Request-only progressive overflow stages and in-memory ``recall_earlier_results``.

Adapted from CopilotKit/openbot's ``context-room.ts``: clears older tool outputs
ephemerally in request order across progressive stages (leaving persisted history
and active tool-loop thinking/signatures intact), and provides ``recall_earlier_results``
to retrieve evicted outputs from the unmutated message list by ``call_id`` or keywords.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Optional, Sequence

RECALL_EARLIER_RESULTS = "recall_earlier_results"

CLEAR_TRIGGER_TOKENS = 100_000
KEEP_RESULTS = 10
CLEAR_AT_LEAST_TOKENS = 20_000
CHARS_PER_TOKEN = 2.3
IMAGE_TOKENS = 1_600
CUT_AT = 2_000
CUT_NOTE = "[The rest of this message was cut to make room in the conversation.]"
RECALL_LIMIT = 20_000
RECALL_MATCHES = 3

NEVER_CLEARED: frozenset[str] = frozenset({
    "tool_search",
    "tool_describe",
    RECALL_EARLIER_RESULTS,
})

_IMAGE_PART_TYPES = frozenset({"image_url", "image", "input_image"})
_REASONING_PART_TYPES = frozenset({"thinking", "redacted_thinking", "reasoning"})
_REASONING_MSG_KEYS = (
    "reasoning",
    "reasoning_content",
    "reasoning_details",
    "anthropic_content_blocks",
    "thinking_blocks",
)


@dataclass(frozen=True)
class OverflowStage:
    """One ephemeral clearing/truncation threshold stage."""

    keep: int
    trigger: int
    at_least: int
    cut: bool


STAGES: tuple[OverflowStage, ...] = (
    OverflowStage(keep=KEEP_RESULTS, trigger=CLEAR_TRIGGER_TOKENS, at_least=CLEAR_AT_LEAST_TOKENS, cut=False),
    OverflowStage(keep=3, trigger=0, at_least=0, cut=False),
    OverflowStage(keep=1, trigger=0, at_least=0, cut=True),
    OverflowStage(keep=0, trigger=0, at_least=0, cut=True),
)
LAST_STAGE = len(STAGES) - 1


def cleared_note(call_id: str) -> str:
    """Placeholder text left in place of an ephemerally cleared tool result."""
    return (
        f"[This result was cleared to make room in the conversation. "
        f'Call {RECALL_EARLIER_RESULTS} with call_id "{call_id}" to read it again.]'
    )


def _message_size(message: dict[str, Any]) -> tuple[int, int]:
    chars = 0
    images = 0
    content = message.get("content")
    if isinstance(content, str):
        chars += len(content)
    elif isinstance(content, list):
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") in _IMAGE_PART_TYPES:
                images += 1
            elif isinstance(part.get("text"), str):
                chars += len(part["text"])
            else:
                chars += len(json.dumps(part, default=str))
    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, list) and tool_calls:
        chars += len(json.dumps(tool_calls, default=str))
    return chars, images


def _tokens_of(chars: int, images: int = 0) -> float:
    return chars / CHARS_PER_TOKEN + images * IMAGE_TOKENS


def estimate_messages_tokens(
    messages: Sequence[dict[str, Any]],
    *,
    extra_chars: int = 0,
) -> float:
    """Estimate input tokens across *messages* using ``CHARS_PER_TOKEN`` and ``IMAGE_TOKENS``."""
    chars = max(0, int(extra_chars))
    images = 0
    for message in messages:
        if isinstance(message, dict):
            c, img = _message_size(message)
            chars += c
            images += img
    return _tokens_of(chars, images)


def _calls_by_id(messages: Sequence[dict[str, Any]]) -> dict[str, tuple[str, Any]]:
    calls: dict[str, tuple[str, Any]] = {}
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        for tc in message.get("tool_calls") or ():
            if not isinstance(tc, dict):
                continue
            call_id = tc.get("id")
            if not isinstance(call_id, str) or not call_id:
                continue
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            name = str(fn.get("name") or tc.get("name") or "")
            args = fn.get("arguments") if "arguments" in fn else tc.get("arguments")
            calls[call_id] = (name, args)
    return calls


def clear_old_results(
    messages: Sequence[dict[str, Any]],
    stage: OverflowStage,
    *,
    extra_chars: int = 0,
    protected_start_idx: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Return a copy of *messages* with older tool results replaced by ``cleared_note``.

    Never mutates *messages* or any contained dict. Preserves the newest ``stage.keep``
    tool results, any message at ``index >= protected_start_idx``, and tools in
    ``NEVER_CLEARED``.
    """
    if stage.trigger > 0 and estimate_messages_tokens(messages, extra_chars=extra_chars) < stage.trigger:
        return list(messages)

    calls = _calls_by_id(messages)
    tool_indices = [
        idx for idx, msg in enumerate(messages)
        if isinstance(msg, dict) and msg.get("role") == "tool"
    ]
    kept = set(tool_indices[-stage.keep:]) if stage.keep > 0 else set()
    replacements: dict[int, dict[str, Any]] = {}
    freed = 0.0

    for idx in tool_indices:
        if idx in kept:
            continue
        if protected_start_idx is not None and idx >= protected_start_idx:
            continue
        msg = messages[idx]
        call_id = str(msg.get("tool_call_id") or "")
        tool_name = str(msg.get("name") or (calls.get(call_id, ("", None))[0]))
        if tool_name in NEVER_CLEARED:
            continue
        note = cleared_note(call_id)
        chars, images = _message_size(msg)
        saved = _tokens_of(chars, images) - _tokens_of(len(note))
        if saved <= 0:
            continue
        freed += saved
        replacements[idx] = {**msg, "content": note}

    if not replacements or freed < stage.at_least:
        return list(messages)
    return [replacements.get(idx, msg) for idx, msg in enumerate(messages)]


def _cut_text(text: str) -> str:
    return f"{text[:CUT_AT]}\n\n{CUT_NOTE}" if len(text) > CUT_AT else text


def _cut_content(content: Any, *, drop_reasoning: bool) -> Any:
    if isinstance(content, str):
        return _cut_text(content)
    if not isinstance(content, list):
        return content
    out: list[Any] = []
    for part in content:
        if not isinstance(part, dict):
            out.append(part)
            continue
        if drop_reasoning and str(part.get("type") or "") in _REASONING_PART_TYPES:
            continue
        if part.get("type") == "text" and isinstance(part.get("text"), str):
            out.append({**part, "text": _cut_text(part["text"])})
        elif part.get("type") == "tool_use" and len(json.dumps(part.get("input") or {}, default=str)) > CUT_AT:
            out.append({**part, "input": {}})
        else:
            out.append(part)
    return out


def _cut_tool_calls(tool_calls: Any) -> Any:
    if not isinstance(tool_calls, list):
        return tool_calls
    out: list[Any] = []
    for tc in tool_calls:
        if not isinstance(tc, dict):
            out.append(tc)
            continue
        fn = tc.get("function")
        if isinstance(fn, dict):
            raw_args = fn.get("arguments")
            args_text = raw_args if isinstance(raw_args, str) else json.dumps(raw_args or {}, default=str)
            if len(args_text) > CUT_AT:
                out.append({**tc, "function": {**fn, "arguments": "{}"}})
                continue
        out.append(tc)
    return out


def cut_earlier(
    messages: Sequence[dict[str, Any]],
    *,
    protected_start_idx: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Truncate old turns strictly before the latest user message / active tool loop.

    Never mutates input dicts; preserves system messages and everything at or after
    ``boundary`` so active thinking signatures and Gemini ``thought_signature`` stay valid.
    """
    latest_user = max(
        (idx for idx, msg in enumerate(messages) if isinstance(msg, dict) and msg.get("role") == "user"),
        default=-1,
    )
    if protected_start_idx is None:
        boundary = latest_user
    elif latest_user >= 0:
        boundary = min(latest_user, protected_start_idx)
    else:
        boundary = protected_start_idx

    if boundary <= 0:
        return list(messages)

    out: list[dict[str, Any]] = []
    for idx, msg in enumerate(messages):
        if idx >= boundary or not isinstance(msg, dict):
            out.append(msg)
            continue
        role = msg.get("role")
        if role == "user":
            out.append({**msg, "content": _cut_content(msg.get("content"), drop_reasoning=False)})
        elif role == "assistant":
            trimmed = {k: v for k, v in msg.items() if k not in _REASONING_MSG_KEYS}
            if "content" in trimmed:
                trimmed["content"] = _cut_content(trimmed.get("content"), drop_reasoning=True)
            if "tool_calls" in trimmed:
                trimmed["tool_calls"] = _cut_tool_calls(trimmed.get("tool_calls"))
            out.append(trimmed)
        else:
            out.append(msg)
    return out


def build_stage_view(
    messages: Sequence[dict[str, Any]],
    *,
    stage: int,
    clears_on_server: bool = False,
    extra_chars: int = 0,
    protected_start_idx: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Build the request-only message list for progressive overflow *stage*."""
    clamped = max(0, min(int(stage), LAST_STAGE))
    if clamped == 0 and clears_on_server:
        return list(messages)
    spec = STAGES[clamped]
    cleared = clear_old_results(
        messages,
        spec,
        extra_chars=extra_chars,
        protected_start_idx=protected_start_idx,
    )
    if spec.cut:
        return cut_earlier(cleared, protected_start_idx=protected_start_idx)
    return cleared


def _flatten_tool_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
            else:
                parts.append(json.dumps(part, default=str))
        return "\n".join(parts)
    return json.dumps(content if content is not None else "", default=str)


def recall_earlier_results(
    messages: Sequence[dict[str, Any]],
    *,
    call_id: Optional[str] = None,
    words: Optional[str] = None,
    limit: int = RECALL_LIMIT,
    max_matches: int = RECALL_MATCHES,
) -> str:
    """Recall evicted tool results from unmutated *messages* by ``call_id`` or keywords."""
    calls = _calls_by_id(messages)
    entries: list[tuple[str, str, Any, str]] = []
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "tool":
            continue
        cid = str(msg.get("tool_call_id") or "")
        call_name, call_args = calls.get(cid, ("", None))
        name = str(call_name or msg.get("name") or "a tool")
        if name == RECALL_EARLIER_RESULTS:
            continue
        entries.append((cid, name, call_args, _flatten_tool_content(msg.get("content"))))

    cid_query = call_id.strip() if isinstance(call_id, str) else ""
    tokens = [w for w in words.lower().split() if w] if isinstance(words, str) else []

    if cid_query:
        found = [entry for entry in entries if entry[0] == cid_query]
        if not found:
            return f'No earlier result in this conversation has call_id "{cid_query}".'
    elif tokens:
        matched = [
            entry for entry in entries
            if all(
                tok in f"{entry[1]}\n{json.dumps(entry[2] or {}, default=str)}\n{entry[3]}".lower()
                for tok in tokens
            )
        ]
        if not matched:
            return f"No earlier result in this conversation contains all of: {' '.join(tokens)}."
        found = list(reversed(matched))[: max(1, int(max_matches))]
    else:
        return "Give the call_id a cleared result names, or a few words to look for."

    text = "\n\n".join(
        f'Result of {name} (call_id "{cid}"):\n{body}'
        for cid, name, _args, body in found
    )
    if len(text) > limit:
        return f"{text[:limit]}\n\n[Cut here: what was recalled ran past {limit:,} characters.]"
    return text
