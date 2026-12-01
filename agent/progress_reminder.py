"""Sticky, non-persisted progress reminders for long silent tool-calling runs.

Adapted from CopilotKit/openbot's ``progress_reminder.py`` rule: when an interactive
turn executes ``SILENT_STEPS`` (5) consecutive tool-calling steps without emitting any
user-visible text, insert one non-persisted reminder right after the 5th step's tool
results and leave it deterministically in place for the remainder of that silent
stretch (resetting only when the model emits visible text or a new user turn starts).

Always emits a ``role="user"`` turn wrapper (``REMINDER_IN_TURN``) rather than
mid-thread ``role="system"``, because ``convert_messages_to_anthropic()`` overwrites
``kwargs["system"]`` with any mid-thread system message.
"""

from __future__ import annotations

from typing import Any, Sequence

SILENT_STEPS = 5

REMINDER_TEXT = (
    "The user hasn't heard from you in a while: say in a few words what you're doing, "
    "then continue. If your instructions say nobody is watching this run, just continue."
)

REMINDER_IN_TURN = (
    "(A note from the app running this conversation, not a message from the user.) "
    + REMINDER_TEXT
)

PERSON = "person"
RESULT = "result"
SAID = "said"
CALLED = "called"
QUIET = "quiet"
OTHER = "other"

_NON_INTERACTIVE_PLATFORMS = frozenset({
    "cron",
    "subagent",
    "batch",
    "webhook",
    "api",
    "acp",
    "eval",
    "headless",
})


def _has_visible_text(content: Any) -> bool:
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        return any(
            isinstance(part, dict)
            and part.get("type") == "text"
            and isinstance(part.get("text"), str)
            and bool(part["text"].strip())
            for part in content
        )
    return False


def _is_reminder_message(message: dict[str, Any]) -> bool:
    if message.get("role") != "user":
        return False
    content = message.get("content")
    if isinstance(content, str):
        return content == REMINDER_IN_TURN
    if isinstance(content, list) and len(content) == 1:
        part = content[0]
        return (
            isinstance(part, dict)
            and part.get("type") == "text"
            and part.get("text") == REMINDER_IN_TURN
        )
    return False


def message_kind(message: dict[str, Any]) -> str:
    """Classify one API message for silent-step progress tracking."""
    if not isinstance(message, dict):
        return OTHER
    if _is_reminder_message(message):
        return OTHER
    role = message.get("role")
    if role == "user":
        return PERSON
    if role == "tool":
        return RESULT
    if role != "assistant":
        return OTHER
    if _has_visible_text(message.get("content")):
        return SAID
    return CALLED if message.get("tool_calls") else QUIET


def reminder_places(kinds: Sequence[str], *, threshold: int = SILENT_STEPS) -> list[int]:
    """Return message indices after which a progress reminder should appear.

    Uses ``join_steps=False`` and ``only_after_results=True`` semantics: a reminder is
    placed after the final tool result of the ``threshold``-th consecutive silent
    tool-calling step, never immediately before a user message, and stays pinned at
    that exact index across subsequent silent steps so prefix caches remain intact.
    """
    if threshold < 1:
        return []
    places: list[int] = []
    silent = 0
    reminded = False
    due = False
    for index, kind in enumerate(kinds):
        if due and kind != RESULT:
            if kind != PERSON and index > 0 and kinds[index - 1] == RESULT:
                places.append(index - 1)
            due = False
        if kind in (PERSON, SAID):
            silent = 0
            reminded = False
            continue
        if kind != CALLED:
            continue
        silent += 1
        if silent >= threshold and not reminded:
            due = True
            reminded = True
    if due and kinds and kinds[-1] == RESULT:
        places.append(len(kinds) - 1)
    return places


def should_apply_progress_reminders(agent: Any) -> bool:
    """Return True for interactive agent runs; suppress for cron/subagent/headless runs."""
    if getattr(agent, "_disable_progress_reminder", False):
        return False
    if getattr(agent, "_is_subagent", False):
        return False
    platform = str(getattr(agent, "platform", "") or "").strip().lower()
    if platform in _NON_INTERACTIVE_PLATFORMS:
        return False
    if not platform and getattr(agent, "quiet_mode", False):
        return False
    return True


def apply_silent_step_reminders(
    agent: Any,
    api_messages: list[dict[str, Any]],
    *,
    threshold: int = SILENT_STEPS,
) -> list[dict[str, Any]]:
    """Return a shallow-copied request list with non-persisted reminders inserted.

    Leaves ``api_messages`` and its message dicts unmodified. Safe across repeated
    calls (idempotent if a reminder already immediately follows a target index).
    """
    if not api_messages or not should_apply_progress_reminders(agent):
        return api_messages
    places = set(reminder_places([message_kind(m) for m in api_messages], threshold=threshold))
    if not places:
        return api_messages
    sent: list[dict[str, Any]] = []
    total = len(api_messages)
    for index, message in enumerate(api_messages):
        sent.append(message)
        if index in places:
            already_present = index + 1 < total and _is_reminder_message(api_messages[index + 1])
            if not already_present:
                sent.append({"role": "user", "content": REMINDER_IN_TURN})
    return sent
