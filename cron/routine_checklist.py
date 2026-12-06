"""Multi-part routine checklist parsing and explicit closure verification.

Adapted from CopilotKit/openbot's ``shared/routine-checklist.ts``: detects
2-to-10-part checklists in scheduled job instructions and checks whether every
part was explicitly closed as ``Done``, ``Blocked``, or ``Skipped``.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Sequence

MOST_PARTS = 10
_PART_SHOWN = 80

_LIST_ITEM_RE = re.compile(r"^(\s*)(?:[-*•+]|\d{1,2}[.)]|[a-z][.)])\s+(\S.*)$", re.IGNORECASE)
_INLINE_STEP_RE = re.compile(r"(?:^|\s)(\d{1,2})[.)]\s+")
_STATUS_RE = re.compile(r"\b(?:done|blocked|skipped)\b", re.IGNORECASE)
_NUMBERED_RE = re.compile(
    r"^(?:part|item|step)?\s*#?(\d{1,2})[*_]*(?:[.):|\]\u2013\u2014-]+|\s+(?=done|blocked|skipped))",
    re.IGNORECASE,
)
_LEADING_PUNCT_RE = re.compile(r"^[\W_]+")
_NON_WORD_RE = re.compile(r"[^\w]+")


@dataclass(frozen=True)
class OpenPart:
    """One checklist item (1-based) not yet explicitly closed in a run response."""

    number: int
    text: str


def _shorten(text: str) -> str:
    return text if len(text) <= _PART_SHOWN else f"{text[: _PART_SHOWN - 1]}..."


def _normal(text: str) -> str:
    return _NON_WORD_RE.sub(" ", text.replace("_", " ").lower()).strip()


def _inline_steps(instruction: str) -> list[str]:
    text = re.sub(r"\s+", " ", instruction)
    steps: list[tuple[int, int]] = []
    for match in _INLINE_STEP_RE.finditer(text):
        if int(match.group(1)) != len(steps) + 1:
            continue
        steps.append((match.start(), match.end()))
    if not (2 <= len(steps) <= MOST_PARTS):
        return []
    out: list[str] = []
    for idx, (_at, start_pos) in enumerate(steps):
        end_pos = steps[idx + 1][0] if idx + 1 < len(steps) else len(text)
        item = text[start_pos:end_pos].strip()
        if item:
            out.append(_shorten(item))
    return out if 2 <= len(out) <= MOST_PARTS else []


def routine_parts(instruction: str) -> list[str]:
    """Return 2..MOST_PARTS outermost checklist parts from *instruction*, else ``[]``."""
    if not instruction or not instruction.strip():
        return []
    items: list[tuple[int, str]] = []
    for line in instruction.splitlines():
        match = _LIST_ITEM_RE.match(line)
        if not match:
            continue
        indent = len(match.group(1).replace("\t", "    "))
        text = re.sub(r"\s+", " ", match.group(2)).strip()
        if text:
            items.append((indent, text))
    if not items:
        return _inline_steps(instruction)
    outer = min(indent for indent, _ in items)
    parts = [_shorten(text) for indent, text in items if indent == outer]
    return parts if 2 <= len(parts) <= MOST_PARTS else []


def open_parts(parts: Sequence[str], said: str) -> list[OpenPart]:
    """Return parts from *parts* not closed as ``Done``, ``Blocked``, or ``Skipped`` in *said*."""
    if not parts:
        return []
    closed: set[int] = set()
    for raw in (said or "").splitlines():
        if not _STATUS_RE.search(raw):
            continue
        line = _LEADING_PUNCT_RE.sub("", raw)
        numbered = _NUMBERED_RE.match(line)
        if numbered:
            closed.add(int(numbered.group(1)))
            continue
        words = _normal(line)
        for idx, part in enumerate(parts):
            prefix = _normal(part)[:30]
            if len(prefix) >= 8 and prefix in words:
                closed.add(idx + 1)
    return [
        OpenPart(number=idx + 1, text=part)
        for idx, part in enumerate(parts)
        if (idx + 1) not in closed
    ]


def checklist_closure_note(parts: Sequence[str]) -> str:
    """Prompt instruction requiring explicit closure of each multi-part routine step."""
    if len(parts) < 2:
        return ""
    lines = [
        f"CHECKLIST CLOSURE ({len(parts)} parts): This task has {len(parts)} parts. "
        "Before finishing (unless returning exact [SILENT]), account for every part "
        "1..N in your final response, marking each explicitly as Done, Blocked (with reason), "
        "or Skipped (with reason):"
    ]
    for idx, part in enumerate(parts, start=1):
        lines.append(f"  {idx}. {part}")
    return "\n".join(lines)


def format_open_parts_nudge(missing: Sequence[OpenPart]) -> str:
    """Format a short follow-up nudge listing unclosed checklist items."""
    if not missing:
        return ""
    items = "; ".join(f"{part.number}) {part.text}" for part in missing)
    return (
        "Your response did not explicitly close every part of this routine as "
        f"Done, Blocked, or Skipped. Still open: {items}."
    )


def annotate_incomplete_checklist(prompt: str, output: str) -> str:
    """Append a concise footer naming unclosed checklist items, or return *output* unchanged."""
    text = output or ""
    parts = routine_parts(prompt)
    if not parts or text.strip() == "[SILENT]":
        return text
    missing = open_parts(parts, text)
    if not missing:
        return text
    items = "; ".join(f"#{part.number} ({part.text})" for part in missing)
    sep = "\n\n" if text.strip() else ""
    return f"{text.rstrip()}{sep}Unclosed checklist items: {items}."
