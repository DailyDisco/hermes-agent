"""Section-priority token-budget enforcement for cron prompt assembly (t_8b2de70e).

Single enforcement point: the cron prompt assembler declares each section with a
priority and a max budget (``PromptSection.max_fraction`` of the total cap), and
``assemble_prompt_sections`` fills from highest priority down, truncating the rest
with explicit markers.

Design constraints:

- **Deterministic**: same ``(sections, budget)`` → byte-identical output. No
  clocks, no randomness, stable sort on ``(-priority, declaration index)``.
- **No silent drops**: every truncated, omitted, or deduplicated section leaves a
  visible ``[... prompt-budget: ...]`` marker in the assembled prompt, matching
  the ``[... N chars omitted ...]`` style already used by
  ``scheduler_prompt._clip_to_context_budget``.
- **Observable**: every call logs the final prompt token count (INFO), and any
  binding cap additionally logs a WARNING naming the trimmed sections.
- **Byte-identical when the budget is not binding**: with sufficient budget each
  section is emitted verbatim, so the join equals the legacy string
  concatenation (prompt-cache / drift safety, cf. ``cron/notepad.py``).
- **Hard assertion**: ``PromptBudgetViolation`` is raised if enforcement ever
  emits more than ``budget + MARKER_SLACK_TOKENS`` — a loud failure for an
  enforcement bug or a misconfigured (absurdly small) budget, never a silent
  oversized prompt.

Token basis: ``len(text) // 4`` — the same heuristic as ``cron/prompt_budget.py``
(``CHARS_PER_TOKEN``). This is an assembly-time estimate, not a provider count;
the runtime budget guard (``cron/budget_guard.py``, accumulated context during
the run) remains a separate gate and is unchanged by this module.

Budget resolution (per fire, ``resolve_prompt_budget``):

    job["prompt_budget_tokens"]   new optional field; positive int; caps ONLY the
                                  assembled initial prompt
    → job["max_prompt_tokens"]    existing field (backward compat; also feeds the
                                  runtime forced-summarization guard)
    → DEFAULT_PROMPT_BUDGET_TOKENS (400_000, the t_8b2de70e hard cap)

``prompt_budget_tokens`` and ``max_prompt_tokens`` are deliberately distinct
knobs (cf. docs/design/prompt-size-circuit-breaker.md): the assembly cap bounds
the initial prompt; the runtime guard bounds accumulated context mid-run.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Optional

logger = logging.getLogger(__name__)

DEFAULT_PROMPT_BUDGET_TOKENS = 400_000
CHARS_PER_TOKEN = 4
# Omission/duplicate markers are structural notices emitted even when the
# budget is exhausted; the hard assertion accounts for their measured size and
# allows this slack for truncation-marker digit drift only.
MARKER_SLACK_TOKENS = 8

LOG_PREFIX = "[prompt-budget]"

TRUNCATION_MARKER = (
    "\n\n[... prompt-budget: section '{name}' truncated, "
    "{omitted_chars} chars omitted to fit {alloc_tokens} token cap ...]"
)
OMISSION_MARKER = (
    "[... prompt-budget: section '{name}' omitted entirely "
    "({orig_chars} chars, {orig_tokens} tokens) to fit budget ...]"
)
DUPLICATE_MARKER = (
    "[... prompt-budget: duplicate section '{name}' "
    "(identical to '{kept}') omitted ...]"
)


class PromptBudgetViolation(RuntimeError):
    """The assembled prompt exceeded the enforced cap. Indicates an enforcement
    bug or a misconfigured budget; never raised by a well-formed assembly."""


@dataclass(frozen=True)
class PromptSection:
    """One declared section of the assembled prompt.

    ``priority`` decides who keeps budget when the cap binds (higher is kept
    longer); ``max_fraction`` caps a single section's share of the total budget
    so no section can starve the others. Declaration order is the structural
    (top-to-bottom) order of the final prompt and is preserved on output.
    """

    name: str
    priority: int
    content: str
    max_fraction: float = 1.0


@dataclass(frozen=True)
class SectionBudgetEntry:
    name: str
    priority: int
    content_tokens: int
    allocated_tokens: int
    emitted_tokens: int
    truncated: bool
    omitted: bool
    duplicated: bool


@dataclass(frozen=True)
class PromptBudgetReport:
    budget_tokens: int
    final_tokens: int
    entries: tuple
    truncated_names: tuple
    omitted_names: tuple
    duplicated_names: tuple


def estimate_text_tokens(text: Any) -> int:
    """chars // 4 over a plain string (same basis as cron.prompt_budget)."""
    return len(text or "") // CHARS_PER_TOKEN


def _normalize_budget(raw: Any) -> Optional[int]:
    """Positive int or None. ``bool`` is rejected (it is an int subclass)."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, str):
        try:
            val = int(raw.strip())
        except ValueError:
            return None
        return val if val > 0 else None
    return None


def resolve_prompt_budget(job: Any) -> int:
    """Per-fire assembly cap. Never raises: an invalid or missing field falls
    back through the chain with a warning rather than killing the fire."""
    if not isinstance(job, dict):
        return DEFAULT_PROMPT_BUDGET_TOKENS
    job_label = job.get("id") or job.get("name") or "?"
    for field_name in ("prompt_budget_tokens", "max_prompt_tokens"):
        raw = job.get(field_name)
        if raw is None:
            continue
        val = _normalize_budget(raw)
        if val is not None:
            return val
        logger.warning(
            "Job %s: invalid %s %r — ignoring it for prompt-budget resolution",
            job_label, field_name, raw,
        )
    return DEFAULT_PROMPT_BUDGET_TOKENS


def _truncate_with_marker(content: str, name: str, alloc_tokens: int) -> str:
    """Head-preserving truncation whose marker is counted inside the allocation.

    The marker carries the omitted-char count, which depends on the marker's
    own length; a small fixed-point loop (max 3 passes) converges immediately.
    """
    alloc_chars = alloc_tokens * CHARS_PER_TOKEN
    marker = TRUNCATION_MARKER.format(name=name, omitted_chars=0, alloc_tokens=alloc_tokens)
    for _ in range(3):
        keep = max(0, alloc_chars - len(marker))
        omitted = max(0, len(content) - keep)
        candidate = TRUNCATION_MARKER.format(
            name=name, omitted_chars=omitted, alloc_tokens=alloc_tokens)
        if len(candidate) == len(marker):
            marker = candidate
            break
        marker = candidate
    keep = max(0, alloc_chars - len(marker))
    return content[:keep] + marker


def _dedupe(sections: list) -> dict:
    """First declaration with identical (non-empty) content keeps it; later
    duplicates map to the keeper's name and render as a marker instead.
    Deterministic: depends only on declaration order."""
    keeper_by_content: dict = {}
    dedup_map: dict = {}
    for idx, sec in enumerate(sections):
        if not sec.content:
            continue
        keeper = keeper_by_content.setdefault(sec.content, sec.name)
        if keeper != sec.name:
            dedup_map[idx] = keeper
    return dedup_map


def assemble_prompt_sections(
    sections: list,
    budget_tokens: int,
    *,
    job_label: str = "",
) -> tuple:
    """Fill sections from highest priority down within ``budget_tokens``.

    Returns ``(assembled_prompt, report)``. When the budget is not binding the
    output is the verbatim concatenation of the section contents in declaration
    order (byte-identical to the legacy assembly). Truncated/omitted/duplicated
    sections always leave a marker — nothing is dropped silently.
    """
    budget = budget_tokens if isinstance(budget_tokens, int) and not isinstance(budget_tokens, bool) and budget_tokens > 0 else DEFAULT_PROMPT_BUDGET_TOKENS
    if budget != budget_tokens:
        logger.warning(
            "%s job '%s': non-positive budget %r — using default %d",
            LOG_PREFIX, job_label, budget_tokens, DEFAULT_PROMPT_BUDGET_TOKENS,
        )

    dedup_map = _dedupe(list(sections))

    # --- Allocation: highest priority first, per-section fraction caps ---
    order = sorted(range(len(sections)), key=lambda i: (-sections[i].priority, i))
    allocated = [0] * len(sections)
    remaining = budget
    for i in order:
        if i in dedup_map:
            continue  # duplicate renders as a structural marker, unbudgeted
        sec = sections[i]
        cap = max(0, int(sec.max_fraction * budget))
        content_tokens = estimate_text_tokens(sec.content)
        alloc = min(content_tokens, cap, remaining)
        allocated[i] = max(0, alloc)
        remaining -= allocated[i]

    # --- Render in declaration order (structural order of the final prompt) ---
    fragments: list = []
    entries: list = []
    truncated_names: list = []
    omitted_names: list = []
    duplicated_names: list = []
    for i, sec in enumerate(sections):
        content = sec.content
        content_tokens = estimate_text_tokens(content)
        if i in dedup_map:
            frag = DUPLICATE_MARKER.format(name=sec.name, kept=dedup_map[i])
            truncated = omitted = False
            duplicated = True
            duplicated_names.append(sec.name)
            alloc = 0
        else:
            alloc = allocated[i]
            if not content or content_tokens <= alloc:
                frag = content  # verbatim — budget not binding for this section
                truncated = omitted = duplicated = False
            elif alloc > 0:
                frag = _truncate_with_marker(content, sec.name, alloc)
                truncated = True
                omitted = duplicated = False
                truncated_names.append(sec.name)
            else:
                frag = OMISSION_MARKER.format(
                    name=sec.name, orig_chars=len(content), orig_tokens=content_tokens)
                truncated = duplicated = False
                omitted = True
                omitted_names.append(sec.name)
        fragments.append(frag)
        entries.append(SectionBudgetEntry(
            name=sec.name,
            priority=sec.priority,
            content_tokens=content_tokens,
            allocated_tokens=alloc,
            emitted_tokens=estimate_text_tokens(frag),
            truncated=truncated,
            omitted=omitted,
            duplicated=duplicated,
        ))

    assembled = "".join(fragments)
    final_tokens = estimate_text_tokens(assembled)

    # Hard assertion: budgeted content must never exceed the cap. Omission and
    # duplicate markers are structural overhead emitted even at zero remaining
    # budget, so they are accounted for by their measured size; the small slack
    # absorbs truncation-marker digit drift only.
    structural_tokens = sum(e.emitted_tokens for e in entries if e.omitted or e.duplicated)
    if final_tokens > budget + structural_tokens + MARKER_SLACK_TOKENS:
        raise PromptBudgetViolation(
            f"job '{job_label}': assembled prompt {final_tokens} tokens exceeds "
            f"budget {budget} + structural markers {structural_tokens} + slack "
            f"{MARKER_SLACK_TOKENS} — enforcement bug"
        )

    # Observable on every run: the final prompt token count is always logged.
    trimmed_note = ""
    if truncated_names or omitted_names:
        trimmed_note = "; TRIMMED sections: " + ", ".join(
            [n for n in truncated_names + omitted_names if n])
    logger.info(
        "%s job '%s': assembled prompt %d tokens (cap %d, basis chars//%d)%s",
        LOG_PREFIX, job_label, final_tokens, budget, CHARS_PER_TOKEN, trimmed_note,
    )
    if truncated_names or omitted_names:
        logger.warning(
            "%s job '%s': prompt budget cap %d bound — truncated: %s; omitted: %s; deduplicated: %s",
            LOG_PREFIX, job_label, budget,
            truncated_names or "[]", omitted_names or "[]", duplicated_names or "[]",
        )

    report = PromptBudgetReport(
        budget_tokens=budget,
        final_tokens=final_tokens,
        entries=tuple(entries),
        truncated_names=tuple(truncated_names),
        omitted_names=tuple(omitted_names),
        duplicated_names=tuple(duplicated_names),
    )
    return assembled, report