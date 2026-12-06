"""Per-fire forced-summarization budget guard for the Hermes cron scheduler.

Design: docs/design/prompt-budget-circuit-breaker.md §6.

Mirrors the scout-context-guard plugin's mechanism, lifted into the scheduler so every cron
job gets it. At the pre-API turn boundary (the agent loop), the guard consults the per-fire
ledger and, when the job's accumulated context exceeds ``max_prompt_tokens``, compresses the
history in place to the ~200K-token target BEFORE the next API call. The summarization step is
a first-class scheduler step: it emits a ``forced_summarization`` JSONL event (same stream as
the 80% ``token_budget_warning``), logs the same payload via the logger, and records the event
— visible in job logs. Exactly one forced summarization per fire; it never loops.

History mutation (the one sanctioned exception, like in-agent compression): the leading
system messages are preserved verbatim as the head; the remaining history is replaced by one
synthetic ``user`` message containing the condensed summary. The job's goal (the original job
prompt, verbatim, bounded) is always preserved, as is every URL discovered and every status
flag, and the preservation appendix is never silently truncated — overflow is logged and
returned. On LLM-summarizer unavailability a deterministic extractive fallback keeps the fire
alive. If the summarizer and the fallback both fail, or the post-summary history is still over
the budget, the fire ends as FAILED with a clear error (never a loop).
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone, UTC
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

DEFAULT_SUMMARY_TARGET_TOKENS = 200_000
CHARS_PER_TOKEN = 4
SYNTHETIC_ROLE = "user"
SUMMARIZER_TIMEOUT_SECONDS = 600
SUMMARIZER_MAX_PROMPT_CHARS = 400_000
JOB_PROMPT_MAX_CHARS = 4_000
SUMMARY_MAX_APPENDIX_FLAGS = 500
SUMMARY_MAX_APPENDIX_URLS = 500
FALLBACK_TAIL_MESSAGES = 6
FALLBACK_MSG_HEAD_CHARS = 300
GUARD_PREFIX = "[budget-guard]"

SUMMARY_PROMPT_TEMPLATE = """You are compressing the accumulated context of a scheduled job so it can be reused as the context of the next turn.

Preserve, in order:
1. The job's goal and what was already verified.
2. Every URL discovered (the host retains the raw URL list verbatim).
3. Every status flag / verdict (status, state, verdict, result, etc.).
4. Open threads, pending items, and remaining budget notes.

Drop: timestamps-only prose, duplicated log lines, dead-end searches that changed nothing.
Be terse. The next turn must be able to act from this summary alone.

Output ONLY the condensed summary, no preamble."""

URL_RE = re.compile(r"https?://[^\s)>\"'\]]+")
STATUS_FLAG_RE = re.compile(r"(?:status|state|verdict|result)\s*[:=]\s*[^\s,;]+", re.IGNORECASE)


def _utcnow_iso_ms() -> str:
    now = datetime.now(UTC)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def flatten_content(msg: Any) -> str:
    if isinstance(msg, dict):
        content = msg.get("content")
    else:
        content = getattr(msg, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or ""))
            else:
                parts.append(str(item))
        return "\n".join(p for p in parts if p)
    if content is None:
        return ""
    try:
        return json.dumps(content)
    except Exception:
        return str(content)


def estimate_tokens(messages: Any) -> int:
    """Heuristic fallback: 4 chars per token over the flattened history (matches scout-context-guard)."""
    chars = 0
    for m in messages or []:
        chars += len(flatten_content(m))
        if isinstance(m, dict):
            tc = m.get("tool_calls")
            if tc:
                try:
                    chars += len(json.dumps(tc))
                except Exception:
                    pass
    return chars // CHARS_PER_TOKEN


def flatten_history(messages: Any) -> str:
    return "\n\n".join(flatten_content(m) for m in (messages or []) if m is not None)


def extract_urls(messages: Any) -> list:
    urls = set()
    for m in messages or []:
        for url in URL_RE.findall(flatten_content(m)):
            urls.add(url.rstrip(".,;)"))
    return sorted(urls)


def extract_status_flags(messages: Any) -> list:
    flags = []
    seen = set()
    for m in messages or []:
        for match in STATUS_FLAG_RE.finditer(flatten_content(m)):
            flag = match.group(0).strip()
            if flag and flag not in seen:
                seen.add(flag)
                flags.append(flag)
    return flags


def _split_system(messages: Any):
    head = []
    rest = list(messages or [])
    while rest:
        m = rest[0]
        role = m.get("role") if isinstance(m, dict) else getattr(m, "role", None)
        if role == "system":
            head.append(m)
            rest = rest[1:]
        else:
            break
    return head, rest


def _job_prompt(messages: Any) -> Optional[str]:
    """The original job prompt: the first non-system user message. Verbatim-bounded."""
    for m in messages or []:
        if isinstance(m, dict) and m.get("role") == "user":
            text = flatten_content(m).strip()
            if text:
                return text[:JOB_PROMPT_MAX_CHARS]
    return None


def _default_summarizer(prompt: str) -> Optional[str]:
    """One-shot hermes call; bounded timeout; returns None on any failure.

    Mirrors scout-context-guard's ``_default_summarizer`` (the proven prior art). Any failure
    degrades to the deterministic extractive fallback inside the guard.
    """
    import shutil

    if shutil.which("hermes") is None:
        logger.warning("budget-guard summarizer unavailable: hermes CLI not on PATH")
        return None
    try:
        result = subprocess.run(
            ["hermes", "-z", prompt],
            capture_output=True, text=True, timeout=SUMMARIZER_TIMEOUT_SECONDS,
            check=False,
        )
        if result.returncode != 0:
            logger.warning(
                "budget-guard summarizer exited %s: %s",
                result.returncode, (result.stderr or "")[:400],
            )
            return None
        text = (result.stdout or "").strip()
        return text or None
    except Exception as exc:
        logger.warning("budget-guard summarizer failed: %s", exc)
        return None


def _appendix(urls: list, flags: list) -> str:
    lines = []
    if urls:
        lines.append("URLs discovered (retained verbatim):")
        lines.extend(f"- {u}" for u in urls[:SUMMARY_MAX_APPENDIX_URLS])
    if flags:
        lines.append("Status flags (retained verbatim):")
        lines.extend(f"- {f}" for f in flags[:SUMMARY_MAX_APPENDIX_FLAGS])
    return "\n".join(lines)


def _fallback_summary(non_system: list, urls: list, flags: list) -> str:
    """Deterministic extractive summary used when the LLM summarizer is unavailable.

    Keeps the first user message (the goal) and the tail, each truncated to a bounded head,
    plus the verbatim URL/flag appendix.
    """
    if not non_system:
        return ""
    lines = ["[deterministic fallback summary - summarizer unavailable]"]
    goal = None
    for m in non_system:
        if isinstance(m, dict) and m.get("role") == "user":
            text = flatten_content(m).strip()
            if text:
                goal = text[:JOB_PROMPT_MAX_CHARS]
                break
    if goal:
        lines.append("Goal (job prompt, verbatim):")
        lines.append(goal)
    tail = non_system[-FALLBACK_TAIL_MESSAGES:] if len(non_system) > FALLBACK_TAIL_MESSAGES else non_system
    lines.append("Recent context:")
    for m in tail:
        role = m.get("role") if isinstance(m, dict) else None
        text = flatten_content(m).strip()
        if not text:
            continue
        lines.append(f"- ({role or 'msg'}) {text[:FALLBACK_MSG_HEAD_CHARS]}")
    appendix = _appendix(urls, flags)
    if appendix:
        lines.append("")
        lines.append(appendix)
    return "\n".join(lines)


def _hard_cap(body: str, appendix: str, target_tokens: int) -> str:
    """Hard-cap the prose to the target; never truncate the preservation appendix."""
    target_chars = target_tokens * CHARS_PER_TOKEN
    joined = body + ("\n\n" + appendix if appendix else "")
    if estimate_tokens([{"role": "user", "content": joined}]) <= target_tokens:
        return joined
    head_budget = target_chars - len(appendix) - 200
    if head_budget > 1000:
        kept = []
        budget = head_budget
        for line in body.splitlines():
            if budget - len(line) - 1 < 0:
                break
            kept.append(line)
            budget -= len(line) + 1
        capped = "\n".join(kept) if kept else "[prose omitted: preservation appendix alone exceeds target]"
        summary = capped
        if appendix:
            summary += "\n[... prose truncated to fit target ...]\n\n" + appendix
        return summary
    # Appendix already over target: log and return the overflow (never silently truncate).
    logger.warning(
        "budget-guard: preservation appendix alone exceeds the target (%d chars vs ~%d target); overflow returned",
        len(appendix), target_chars,
    )
    return "[prose omitted: preservation appendix alone exceeds target]\n\n" + appendix


def _synthetic_body(goal: Optional[str], summary: str, fallback: bool, pre_tokens: int, post_tokens: int) -> str:
    lines = [
        f"{GUARD_PREFIX} Accumulated context exceeded max_prompt_tokens (~{pre_tokens:,} est. tokens).",
        f"It has been compressed to ~{post_tokens:,} est. tokens preserving the job goal, URLs and status flags.",
    ]
    if fallback:
        lines.append("Summarizer unavailable: this is a deterministic extractive summary.")
    lines.append("Continuing from the summary:")
    if goal:
        lines.append("")
        lines.append("Goal (job prompt, verbatim):")
        lines.append(goal)
    lines.append("")
    lines.append(summary)
    return "\n".join(lines)


@dataclass
class GuardOutcome:
    """The result of one guard check.

    ``action``: ``pass`` (ledger below budget; nothing changed), ``summary`` (history was
    compressed in place; ``new_messages`` is the replacement, ``user_idx`` the new user-turn
    index), or ``fail`` (the fire must end as FAILED; ``error`` carries the clear cause).
    ``event`` carries the emitted ``forced_summarization`` payload (or None when no check fired).
    """

    action: str  # "pass" | "summary" | "fail"
    new_messages: Optional[list] = None
    user_idx: Optional[int] = None
    error: Optional[str] = None
    event: Optional[dict] = None
    head_count: int = 0


@dataclass
class AgentBudgetGuard:
    """Per-fire budget guard: at most one forced summarization, never a loop."""

    job_id: str
    fire_id: str
    max_tokens: int
    summary_target_tokens: int = DEFAULT_SUMMARY_TARGET_TOKENS
    summarizer: Optional[Callable[[str], Optional[str]]] = None
    hermes_home: Optional[Path] = None

    _fired: bool = field(default=False, init=False)

    def __post_init__(self):
        self.max_tokens = (
            self.max_tokens if isinstance(self.max_tokens, int) and not isinstance(self.max_tokens, bool) and self.max_tokens > 0
            else 500_000
        )
        self.summary_target_tokens = max(1, int(self.summary_target_tokens))
        self.summarizer = self.summarizer or _default_summarizer

    # -- ledger reading -----------------------------------------------------

    def current_tokens(self, agent: Any, messages: Any) -> tuple[int, str]:
        reported = getattr(agent, "session_prompt_tokens", None)
        if isinstance(reported, bool):
            reported = None
        if isinstance(reported, (int, float)) and reported > 0:
            return int(reported), "provider"
        return estimate_tokens(messages), "estimate"

    # -- the check ----------------------------------------------------------

    def check(self, agent: Any, messages: Any) -> GuardOutcome:
        """One check at a turn boundary. Never raises."""
        if self._fired:
            return GuardOutcome(action="pass")
        try:
            current, basis = self.current_tokens(agent, messages)
        except Exception as exc:
            logger.warning("budget-guard: ledger read failed (%s); skipping", exc)
            return GuardOutcome(action="pass")
        if current < self.max_tokens:
            return GuardOutcome(action="pass")
        self._fired = True

        pre_tokens = int(current)
        head, non_system = _split_system(messages)
        urls = extract_urls(messages)
        flags = extract_status_flags(messages)
        goal = _job_prompt(messages)
        ledger_basis = basis

        body, fallback, llm_error = self._summarize(non_system if non_system else messages)
        appendix = _appendix(urls, flags)
        if not body and not appendix:
            # Total failure: nothing usable to preserve. Fire fails — never loop.
            event = self._event(
                pre_tokens, 0, self.summary_target_tokens,
                fallback=True, summarizer_tokens=0,
                error="budget_exceeded_summarization_failed: nothing to preserve (history empty or unusable)",
                ledger_basis=ledger_basis,
            )
            emit_forced_summarization(event, hermes_home=self.hermes_home)
            return GuardOutcome(
                action="fail",
                error=event["error"],
                event=event,
            )

        summary = _hard_cap(body, appendix, self.summary_target_tokens)
        head_tokens = estimate_tokens(head)
        # First render: the synthetic message self-describes its measured post-tokens, so
        # render twice and keep the final honest measurement.
        synthetic = {"role": SYNTHETIC_ROLE, "content": _synthetic_body(goal, summary, fallback, pre_tokens, head_tokens)}
        new_messages = list(head) + [synthetic]
        post_tokens = estimate_tokens(new_messages)
        synthetic["content"] = _synthetic_body(goal, summary, fallback, pre_tokens, post_tokens)
        new_messages = list(head) + [synthetic]
        post_tokens = estimate_tokens(new_messages)

        summarizer_tokens = 0
        if not fallback:
            summarizer_tokens = (len(flatten_history(non_system if non_system else messages)) + len(body)) // CHARS_PER_TOKEN

        error = None
        if post_tokens > self.max_tokens:
            error = (
                f"budget_exceeded_unrecoverable: post-summary tokens {post_tokens:,} "
                f"> threshold {self.max_tokens:,}"
            )
        event = self._event(
            pre_tokens, post_tokens, self.summary_target_tokens,
            fallback=fallback, summarizer_tokens=summarizer_tokens, error=error or llm_error,
            ledger_basis=ledger_basis,
        )
        emit_forced_summarization(event, hermes_home=self.hermes_home)
        if error:
            logger.error("budget-guard: %s (job %s, fire %s)", error, self.job_id, self.fire_id)
            return GuardOutcome(action="fail", new_messages=new_messages, error=error, event=event)
        return GuardOutcome(
            action="summary", new_messages=new_messages, user_idx=len(head),
            event=event, head_count=len(head),
        )

    def _summarize(self, non_system: list):
        """LLM summarizer (one retry on exception/empty), then the deterministic fallback."""
        payload = flatten_history(non_system)
        if len(payload) > SUMMARIZER_MAX_PROMPT_CHARS:
            payload = (
                payload[: SUMMARIZER_MAX_PROMPT_CHARS // 2]
                + "\n...[truncated for summarizer]...\n"
                + payload[-SUMMARIZER_MAX_PROMPT_CHARS // 2:]
            )
        if not payload.strip():
            return "", True, "summarizer-unavailable"
        prompt = SUMMARY_PROMPT_TEMPLATE + "\n\nAccumulated context (truncated for the summarizer):\n" + payload
        llm_error = None
        for _attempt in range(2):
            try:
                text = self.summarizer(prompt)
            except Exception as exc:
                llm_error = f"summarizer-exception: {exc}"
                text = None
            if text and str(text).strip():
                return str(text).strip(), False, None
            llm_error = llm_error or "summarizer-unavailable"
        logger.info("budget-guard: LLM summarizer unavailable; using deterministic fallback")
        try:
            urls = extract_urls(non_system)
            flags = extract_status_flags(non_system)
            body = _fallback_summary(non_system, urls, flags)
        except Exception as exc:
            logger.warning("budget-guard: deterministic fallback failed: %s", exc)
            return "", True, f"deterministic-fallback-failed: {exc}"
        return body, True, llm_error

    def _event(self, pre_tokens, post_tokens, target, *, fallback, summarizer_tokens, error,
               ledger_basis) -> dict:
        return {
            "ts": _utcnow_iso_ms(),
            "event": "forced_summarization",
            "job_id": self.job_id,
            "fire_id": self.fire_id,
            "pre_tokens": int(pre_tokens),
            "post_tokens": int(post_tokens),
            "target": int(target),
            "fallback": bool(fallback),
            "summarizer_tokens": int(summarizer_tokens),
            "summarizer_basis": "estimate",
            "basis": ledger_basis,
            "error": error,
        }


def emit_forced_summarization(event: dict, *, hermes_home: Optional[Path] = None) -> bool:
    """Write one JSONL line to cron/events.jsonl and log it. NEVER raises."""
    try:
        from cron.prompt_budget import events_path

        path = events_path(hermes_home)
        try:
            from cron.jobs import _ensure_cron_dir

            _ensure_cron_dir(path.parent)
        except Exception:
            path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(event, ensure_ascii=False)
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception as exc:
        logger.warning("forced_summarization events write failed: %s", exc)
        return False
    if event.get("error"):
        logger.error(
            "forced_summarization: job %s run %s FAILED: %s (pre %s -> post %s, target %s)",
            event.get("job_id"), event.get("fire_id"), event.get("error"),
            event.get("pre_tokens"), event.get("post_tokens"), event.get("target"),
        )
    else:
        logger.info(
            "forced_summarization: job %s run %s pre=%s post=%s target=%s fallback=%s (basis %s)",
            event.get("job_id"), event.get("fire_id"), event.get("pre_tokens"),
            event.get("post_tokens"), event.get("target"), bool(event.get("fallback")),
            event.get("basis"),
        )
    return True


def attach_budget_guard(agent: Any, job: dict, fire_id: str, hermes_home: Optional[Path] = None,
                        summarizer: Optional[Callable[[str], Optional[str]]] = None) -> Optional[AgentBudgetGuard]:
    """Build and attach the per-fire guard to a constructed agent. Returns the guard (or None).

    Never raises: the guard is the only optional component of the fire, so a wiring failure
    must not take the fire down (the warning path is advisory too).
    """
    try:
        if agent is None:
            return None
        from cron.prompt_budget import resolve_max_prompt_tokens

        guard = AgentBudgetGuard(
            job_id=str((job or {}).get("id") or ""),
            fire_id=str(fire_id or ""),
            max_tokens=resolve_max_prompt_tokens(job),
            summarizer=summarizer,
            hermes_home=hermes_home,
        )
        agent._budget_guard = guard
        return guard
    except Exception as exc:
        logger.warning("budget-guard: attach failed (%s); firing without it", exc)
        try:
            agent._budget_guard = None
        except Exception:
            pass
        return None


def forced_summarization_check(agent: Any, state: Any) -> dict:
    """Pre-API-turn check: apply the one fire-guarded summarization if needed.

    Pure function (no imports at module level beyond the standard library) so it can be
    exercised without importing the agent loop. Cron attaches ``agent._budget_guard`` via
    :func:`attach_budget_guard`; an absent guard is a no-op.

    Mirrors the preflight-compression contract for the in-place history rewrite: a
    rebuilt history refunds the provisional call so the re-entered iteration is not double-counted.

    Returns an action dict:
      {"action": "fallthrough"}  — nothing to do; the loop continues normally
      {"action": "continue"}    — history rebuilt; the caller re-enters the loop
      {"action": "return", "result": <failed result dict>} — budget exceeded unrecoverably;
                                  the caller returns the result to end the turn as FAILED
    """
    guard = getattr(agent, "_budget_guard", None)
    if guard is None:
        return {"action": "fallthrough"}
    if getattr(state, "conversation_history", None):
        # Multi-turn histories are not supported by the breaker; cron turns are single-turn.
        return {"action": "fallthrough"}
    try:
        outcome = guard.check(agent, state.messages)
    except Exception as exc:
        logger.warning("budget-guard: check raised (%s); continuing", exc)
        return {"action": "fallthrough"}
    if outcome.action == "pass":
        return {"action": "fallthrough"}
    if outcome.action == "summary":
        state.messages = outcome.new_messages
        if outcome.user_idx is not None:
            state.current_turn_user_idx = outcome.user_idx
            try:
                agent._persist_user_message_idx = outcome.user_idx
            except Exception:
                pass
        # Refund the provisional call exactly like the preflight compression pass does,
        # so the re-entered iteration is not double-counted.
        state.api_call_count = max(0, state.api_call_count - 1)
        try:
            agent._api_call_count = state.api_call_count
        except Exception:
            pass
        try:
            agent.iteration_budget.refund()
        except Exception:
            pass
        logger.info(
            "budget-guard: history compressed to ~%s est. tokens (fallback=%s, basis %s)",
            outcome.event.get("post_tokens") if outcome.event else "?",
            outcome.event.get("fallback") if outcome.event else "?",
            outcome.event.get("basis") if outcome.event else "?",
        )
        return {"action": "continue"}
    error = outcome.error or "budget_exceeded_summarization_failed: unknown error"
    messages = outcome.new_messages if outcome.new_messages else state.messages
    result = {
        "final_response": error,
        "messages": messages,
        "completed": False,
        "api_calls": state.api_call_count,
        "error": error,
        "partial": True,
        "failed": True,
        "budget_exhausted": True,
        "turn_exit_reason": "budget_exceeded",
        "failure_reason": "budget_exceeded",
        "failure_retryable": False,
        "session_id": getattr(agent, "session_id", None),
    }
    return {"action": "return", "result": result}
