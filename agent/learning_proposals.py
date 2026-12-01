"""Evidence-linked Skill proposal staging for automatic/curated learning.

Models structured ``LearningProposal`` payloads inspired by OpenBot's
``shared/learning.ts`` schema: typed sharing modes (``closed``, ``open``,
``choose``), safe single-segment skill names, redaction of cited conversation
and recording evidence, and staging into ``<HERMES_HOME>/pending/skills/<name>``
before any human approval promotes the skill.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Optional

from hermes_constants import get_hermes_home
from utils import atomic_json_write

LEARNING_SHARING_MODES: tuple[str, ...] = ("closed", "open", "choose")
PROPOSAL_OPERATIONS: tuple[str, ...] = ("add", "update", "remove")
PROPOSAL_STATUSES: tuple[str, ...] = ("pending_review", "approved", "rejected")


def is_learning_sharing_mode(value: Any) -> bool:
    """Return True if *value* is a supported learning sharing mode."""
    return isinstance(value, str) and value in LEARNING_SHARING_MODES


def is_learned_skill_name(value: Any) -> bool:
    """Return True if *value* is a safe single path segment for a skill directory."""
    if not isinstance(value, str):
        return False
    if not value or len(value) > 200 or value.strip() != value:
        return False
    if value in (".", "..") or "/" in value or "\\" in value:
        return False
    return not any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


@dataclass(frozen=True)
class EvidenceMessage:
    id: str
    role: str
    content: str


@dataclass(frozen=True)
class LearningEvidence:
    kind: str  # "conversation" | "recording"
    id: str
    title: Optional[str] = None
    available: bool = True
    messages: tuple[EvidenceMessage, ...] = ()
    events: tuple[str, ...] = ()


@dataclass(frozen=True)
class LearningInsight:
    id: str
    statement: str
    impact: str
    evidence: tuple[LearningEvidence, ...] = ()


@dataclass(frozen=True)
class LearningProposal:
    id: str
    skill_name: str
    title: str
    description: str
    reason: str
    operation: str = "add"
    status: str = "pending_review"
    sharing_mode: str = "closed"
    skill_markdown: str = ""
    insights: tuple[LearningInsight, ...] = ()
    created_at: str = ""
    reviewed_at: Optional[str] = None


_FALLBACK_SECRET_RE = re.compile(
    r"(?:sk-ant-[A-Za-z0-9_-]{8,}|sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{10,})"
)


def _redact(text: str) -> str:
    value = str(text or "")
    if not value:
        return ""
    try:
        from agent.redact import redact_sensitive_text

        return redact_sensitive_text(value)
    except Exception:
        return _FALLBACK_SECRET_RE.sub("[REDACTED]", value)


def _redact_evidence(ev: LearningEvidence) -> LearningEvidence:
    return LearningEvidence(
        kind=ev.kind,
        id=ev.id,
        title=_redact(ev.title) if ev.title is not None else None,
        available=ev.available,
        messages=tuple(
            EvidenceMessage(id=m.id, role=m.role, content=_redact(m.content))
            for m in ev.messages
        ),
        events=tuple(_redact(e) for e in ev.events),
    )


def redact_proposal(proposal: LearningProposal) -> LearningProposal:
    """Return a copy of *proposal* with all free-text fields and evidence scrubbed."""
    return LearningProposal(
        id=proposal.id,
        skill_name=proposal.skill_name,
        title=_redact(proposal.title),
        description=_redact(proposal.description),
        reason=_redact(proposal.reason),
        operation=proposal.operation,
        status=proposal.status,
        sharing_mode=proposal.sharing_mode,
        skill_markdown=_redact(proposal.skill_markdown),
        insights=tuple(
            LearningInsight(
                id=ins.id,
                statement=_redact(ins.statement),
                impact=_redact(ins.impact),
                evidence=tuple(_redact_evidence(ev) for ev in ins.evidence),
            )
            for ins in proposal.insights
        ),
        created_at=proposal.created_at,
        reviewed_at=proposal.reviewed_at,
    )


def validate_proposal(proposal: LearningProposal) -> list[str]:
    """Validate a ``LearningProposal`` and return a list of error messages."""
    errors: list[str] = []
    if not isinstance(proposal.id, str) or not proposal.id.strip():
        errors.append("proposal.id must be a non-empty string")
    if not is_learned_skill_name(proposal.skill_name):
        errors.append("proposal.skill_name must be a valid single-segment skill name")
    if proposal.operation not in PROPOSAL_OPERATIONS:
        errors.append(f"proposal.operation must be one of {PROPOSAL_OPERATIONS}")
    if proposal.status not in PROPOSAL_STATUSES:
        errors.append(f"proposal.status must be one of {PROPOSAL_STATUSES}")
    if not is_learning_sharing_mode(proposal.sharing_mode):
        errors.append(f"proposal.sharing_mode must be one of {LEARNING_SHARING_MODES}")
    if not isinstance(proposal.title, str) or not proposal.title.strip():
        errors.append("proposal.title must be non-empty")
    if not isinstance(proposal.reason, str) or not proposal.reason.strip():
        errors.append("proposal.reason must be non-empty")
    if proposal.operation in ("add", "update"):
        has_markdown = isinstance(proposal.skill_markdown, str) and bool(proposal.skill_markdown.strip())
        if not has_markdown and not proposal.insights:
            errors.append(
                "add/update proposals must provide skill_markdown or at least one insight"
            )
    return errors


def _default_pending_dir() -> Path:
    return get_hermes_home() / "pending" / "skills"


def render_skill_markdown(proposal: LearningProposal) -> str:
    """Render YAML frontmatter, skill body, and cited evidence references."""
    safe = redact_proposal(proposal)
    lines = [
        "---",
        f"name: {safe.skill_name}",
        f"description: {json.dumps(safe.description or safe.title)}",
        f"proposal_id: {safe.id}",
        f"operation: {safe.operation}",
        f"sharing_mode: {safe.sharing_mode}",
        "---",
        "",
    ]
    if safe.skill_markdown.strip():
        lines.append(safe.skill_markdown.rstrip())
    else:
        lines.append(f"# {safe.title}")
        lines.append("")
        lines.append(f"Reason: {safe.reason}")
        if safe.insights:
            lines.append("")
            lines.append("## Insights")
            for ins in safe.insights:
                lines.append(f"- **{ins.id}**: {ins.statement} (Impact: {ins.impact})")

    evidence_lines: list[str] = []
    for ins in safe.insights:
        for ev in ins.evidence:
            label = ev.title or ev.id
            status_tag = "available" if ev.available else "unavailable"
            evidence_lines.append(f"- [{ev.kind}] {ev.id} ({label}, {status_tag})")
    if evidence_lines:
        lines.append("")
        lines.append("## Evidence")
        lines.extend(evidence_lines)

    return "\n".join(lines).rstrip() + "\n"


def stage_learning_proposal(
    proposal: LearningProposal,
    *,
    base_dir: Optional[Path] = None,
) -> Path:
    """Validate, redact, and stage *proposal* under ``pending/skills/<skill_name>``."""
    errors = validate_proposal(proposal)
    if errors:
        raise ValueError("; ".join(errors))

    safe = redact_proposal(proposal)
    created_at = safe.created_at or datetime.now(UTC).isoformat()
    safe = LearningProposal(
        id=safe.id,
        skill_name=safe.skill_name,
        title=safe.title,
        description=safe.description,
        reason=safe.reason,
        operation=safe.operation,
        status=safe.status,
        sharing_mode=safe.sharing_mode,
        skill_markdown=safe.skill_markdown,
        insights=safe.insights,
        created_at=created_at,
        reviewed_at=safe.reviewed_at,
    )

    root = Path(base_dir) if base_dir is not None else _default_pending_dir()
    proposal_dir = root / safe.skill_name
    proposal_dir.mkdir(parents=True, exist_ok=True)
    (proposal_dir / "SKILL.md").write_text(render_skill_markdown(safe), encoding="utf-8")
    atomic_json_write(proposal_dir / "evidence.json", asdict(safe), indent=2, sort_keys=True)
    return proposal_dir


def list_staged_proposals(*, base_dir: Optional[Path] = None) -> list[dict[str, Any]]:
    """Return staged proposal manifests sorted newest-first by ``created_at``."""
    root = Path(base_dir) if base_dir is not None else _default_pending_dir()
    if not root.exists():
        return []
    items: list[dict[str, Any]] = []
    for entry in root.iterdir():
        if not entry.is_dir():
            continue
        evidence_path = entry / "evidence.json"
        if not evidence_path.is_file():
            continue
        try:
            payload = json.loads(evidence_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict):
            payload.setdefault("skill_name", entry.name)
            items.append(payload)
    items.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
    return items


def review_staged_proposal(
    skill_name: str,
    *,
    decision: str,
    base_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Record ``approved`` or ``rejected`` decision on a staged proposal."""
    if not is_learned_skill_name(skill_name):
        raise ValueError(f"Invalid skill_name: {skill_name!r}")
    if decision not in ("approved", "rejected"):
        raise ValueError(f"Decision must be 'approved' or 'rejected', got {decision!r}")

    root = Path(base_dir) if base_dir is not None else _default_pending_dir()
    evidence_path = root / skill_name / "evidence.json"
    if not evidence_path.is_file():
        raise FileNotFoundError(f"No staged proposal found for {skill_name!r}")

    payload = json.loads(evidence_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"Corrupt proposal manifest at {evidence_path}")

    payload["status"] = decision
    payload["reviewed_at"] = datetime.now(UTC).isoformat()
    atomic_json_write(evidence_path, payload, indent=2, sort_keys=True)
    return payload
