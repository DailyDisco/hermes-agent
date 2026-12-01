"""Anthropic server-side context editing (``clear_tool_uses_20250919``) and proxy fallback.

Adapted from CopilotKit/openbot's ``context-room.ts``: attaches Anthropic's
``context-management-2025-06-27`` beta and ``clear_tool_uses_20250919`` edit on
supported Claude endpoints, coordinates trigger thresholds below Hermes's local
compressor trigger, and remembers proxies/endpoints that reject
``context_management`` with a 4xx so the process falls back cleanly.
"""

from __future__ import annotations

import re
import threading
from typing import Any, Optional, Sequence
from urllib.parse import urlsplit

from agent.anthropic_endpoints import _is_third_party_anthropic_endpoint

CONTEXT_EDITING_BETA = "context-management-2025-06-27"
CLEAR_TOOL_USES_TYPE = "clear_tool_uses_20250919"
DEFAULT_ANTHROPIC_ENDPOINT = "https://api.anthropic.com"

DEFAULT_TRIGGER_TOKENS = 100_000
DEFAULT_KEEP_TOOL_USES = 10
DEFAULT_CLEAR_AT_LEAST_TOKENS = 20_000
LOCAL_TRIGGER_SAFETY_MARGIN = 8_192

DEFAULT_EXCLUDE_TOOLS: tuple[str, ...] = (
    "tool_search",
    "tool_describe",
    "recall_earlier_results",
)

_REJECTION_TEXT_RE = re.compile(r"context[_-]management|clear_tool_uses", re.IGNORECASE)
_BAD_STATUS_TEXT_RE = re.compile(r"\b(?:400|404|422|bad request)\b", re.IGNORECASE)

_REFUSED_LOCK = threading.Lock()
_REFUSED_ENDPOINTS: set[str] = set()


def normalize_endpoint_key(base_url: Optional[str]) -> str:
    """Canonical key for endpoint refusal tracking (defaulting to Anthropic API)."""
    raw = str(base_url or "").strip()
    if not raw:
        return DEFAULT_ANTHROPIC_ENDPOINT
    try:
        parsed = urlsplit(raw)
        if parsed.scheme and parsed.netloc:
            path = parsed.path.rstrip("/")
            return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{path}"
    except ValueError:
        pass
    return raw.rstrip("/").lower()


def is_context_editing_refused(base_url: Optional[str]) -> bool:
    """Return True if *base_url* previously rejected ``context_management`` with 4xx."""
    key = normalize_endpoint_key(base_url)
    with _REFUSED_LOCK:
        return key in _REFUSED_ENDPOINTS


def mark_context_editing_refused(base_url: Optional[str]) -> None:
    """Remember *base_url* as refusing ``context_management`` for this process."""
    key = normalize_endpoint_key(base_url)
    with _REFUSED_LOCK:
        _REFUSED_ENDPOINTS.add(key)


def clear_refused_endpoints() -> None:
    """Reset process-wide endpoint refusal cache (intended for tests)."""
    with _REFUSED_LOCK:
        _REFUSED_ENDPOINTS.clear()


def _error_status(err: BaseException) -> Optional[int]:
    status = getattr(err, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return status
    resp = getattr(err, "response", None)
    resp_status = getattr(resp, "status_code", None)
    if isinstance(resp_status, int) and not isinstance(resp_status, bool):
        return resp_status
    return None


def _error_text(err: BaseException) -> str:
    parts = [str(err)]
    body = getattr(err, "body", None)
    if body is not None:
        parts.append(str(body))
    resp = getattr(err, "response", None)
    if resp is not None:
        resp_text = getattr(resp, "text", None)
        if isinstance(resp_text, str) and resp_text:
            parts.append(resp_text)
    return " ".join(parts)


def is_context_editing_rejection(exc: BaseException) -> bool:
    """True when an exception is a 4xx rejecting ``context_management`` / ``clear_tool_uses``."""
    seen: set[int] = set()
    cur: Optional[BaseException] = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        status = _error_status(cur)
        text = _error_text(cur)
        if _REJECTION_TEXT_RE.search(text):
            if status is not None:
                if 400 <= status < 500:
                    return True
            elif _BAD_STATUS_TEXT_RE.search(text):
                return True
        cur = cur.__cause__ or cur.__context__
    return False


def resolve_anthropic_context_editing_payload(
    *,
    model: str,
    base_url: Optional[str] = None,
    local_trigger_tokens: Optional[int] = None,
    trigger_tokens: Optional[int] = None,
    keep_tool_uses: int = DEFAULT_KEEP_TOOL_USES,
    clear_at_least_tokens: int = DEFAULT_CLEAR_AT_LEAST_TOKENS,
    exclude_tools: Sequence[str] = DEFAULT_EXCLUDE_TOOLS,
) -> Optional[dict[str, Any]]:
    """Build the ``context_management`` body for Anthropic Messages, or None when ineligible."""
    if "claude" not in (model or "").lower():
        return None
    if _is_third_party_anthropic_endpoint(base_url):
        return None
    if is_context_editing_refused(base_url):
        return None

    if isinstance(trigger_tokens, int) and not isinstance(trigger_tokens, bool) and trigger_tokens > 0:
        effective_trigger = trigger_tokens
    else:
        effective_trigger = DEFAULT_TRIGGER_TOKENS

    if isinstance(local_trigger_tokens, int) and not isinstance(local_trigger_tokens, bool) and local_trigger_tokens > 0:
        upper = max(16_000, local_trigger_tokens - LOCAL_TRIGGER_SAFETY_MARGIN)
        effective_trigger = min(effective_trigger, upper)

    return {
        "edits": [
            {
                "type": CLEAR_TOOL_USES_TYPE,
                "trigger": {"type": "input_tokens", "value": effective_trigger},
                "keep": {"type": "tool_uses", "value": max(0, int(keep_tool_uses))},
                "clear_at_least": {"type": "input_tokens", "value": max(0, int(clear_at_least_tokens))},
                "exclude_tools": list(dict.fromkeys(str(t) for t in exclude_tools if t)),
            }
        ]
    }


def strip_context_editing_from_kwargs(api_kwargs: dict[str, Any]) -> bool:
    """Remove ``context_management`` and its beta header from *api_kwargs* without mutating nested containers."""
    changed = False
    extra_body = api_kwargs.get("extra_body")
    if isinstance(extra_body, dict) and "context_management" in extra_body:
        new_body = {k: v for k, v in extra_body.items() if k != "context_management"}
        changed = True
        if new_body:
            api_kwargs["extra_body"] = new_body
        else:
            api_kwargs.pop("extra_body", None)

    extra_headers = api_kwargs.get("extra_headers")
    if isinstance(extra_headers, dict) and isinstance(extra_headers.get("anthropic-beta"), str):
        betas = [b.strip() for b in extra_headers["anthropic-beta"].split(",") if b.strip()]
        filtered = [b for b in betas if b != CONTEXT_EDITING_BETA]
        if len(filtered) != len(betas):
            changed = True
            new_headers = dict(extra_headers)
            if filtered:
                new_headers["anthropic-beta"] = ",".join(filtered)
                api_kwargs["extra_headers"] = new_headers
            else:
                new_headers.pop("anthropic-beta", None)
                if new_headers:
                    api_kwargs["extra_headers"] = new_headers
                else:
                    api_kwargs.pop("extra_headers", None)
    return changed
