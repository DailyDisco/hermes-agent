"""Tests for evidence-linked LearningProposal staging and review."""

from __future__ import annotations

import json

import pytest

from agent.learning_proposals import (
    EvidenceMessage,
    LearningEvidence,
    LearningInsight,
    LearningProposal,
    is_learned_skill_name,
    is_learning_sharing_mode,
    list_staged_proposals,
    review_staged_proposal,
    stage_learning_proposal,
    validate_proposal,
)


def test_validators_enforce_safe_names_and_modes():
    assert is_learned_skill_name("deploy-checks") is True
    for bad in ("", ".", "..", "a/b", "a\\b", " leading", "trailing ", "bad\nname", "x" * 201):
        assert is_learned_skill_name(bad) is False

    assert is_learning_sharing_mode("closed") is True
    assert is_learning_sharing_mode("open") is True
    assert is_learning_sharing_mode("choose") is True
    assert is_learning_sharing_mode("public") is False

    bad_prop = LearningProposal(
        id="",
        skill_name="../escape",
        title="",
        description="",
        reason="",
        operation="merge",
        sharing_mode="invalid",
    )
    errors = validate_proposal(bad_prop)
    assert len(errors) >= 6


def test_stage_list_and_review_redacts_secrets(tmp_path):
    secret_ant = "sk-ant-api03-secretvalue1234567890"
    secret_gh = "ghp_abcdefghijklmnopqrstuvwxyz1234567890"

    older = LearningProposal(
        id="prop-1",
        skill_name="older-skill",
        title="Older workflow",
        description="Checks build logs",
        reason="Seen twice",
        created_at="2026-01-01T00:00:00+00:00",
        skill_markdown="# Older\nRun pytest cleanly.",
    )
    stage_learning_proposal(older, base_dir=tmp_path)

    newer = LearningProposal(
        id="prop-2",
        skill_name="token-safe-deploy",
        title=f"Deploy with {secret_ant}",
        description="Safe deploy checklist",
        reason="Avoid leaking secrets",
        sharing_mode="choose",
        created_at="2026-02-01T00:00:00+00:00",
        skill_markdown=f"# Safe deploy\nNever print {secret_ant} or {secret_gh}.",
        insights=(
            LearningInsight(
                id="ins-1",
                statement=f"User pasted {secret_gh}",
                impact="high",
                evidence=(
                    LearningEvidence(
                        kind="conversation",
                        id="conv-9",
                        title=f"Chat {secret_ant}",
                        messages=(
                            EvidenceMessage(
                                id="m1",
                                role="user",
                                content=f"Use token {secret_ant}",
                            ),
                        ),
                    ),
                ),
            ),
        ),
    )
    staged_dir = stage_learning_proposal(newer, base_dir=tmp_path)

    skill_md = (staged_dir / "SKILL.md").read_text(encoding="utf-8")
    evidence_raw = (staged_dir / "evidence.json").read_text(encoding="utf-8")
    assert secret_ant not in skill_md
    assert secret_gh not in skill_md
    assert secret_ant not in evidence_raw
    assert secret_gh not in evidence_raw
    assert "## Evidence" in skill_md
    assert "conv-9" in skill_md

    staged = list_staged_proposals(base_dir=tmp_path)
    assert [item["skill_name"] for item in staged] == ["token-safe-deploy", "older-skill"]
    assert staged[0]["sharing_mode"] == "choose"
    assert staged[0]["status"] == "pending_review"

    updated = review_staged_proposal("token-safe-deploy", decision="approved", base_dir=tmp_path)
    assert updated["status"] == "approved"
    assert updated["reviewed_at"] is not None

    reloaded = json.loads((staged_dir / "evidence.json").read_text(encoding="utf-8"))
    assert reloaded["status"] == "approved"

    with pytest.raises(ValueError):
        review_staged_proposal("token-safe-deploy", decision="ship", base_dir=tmp_path)
    with pytest.raises(FileNotFoundError):
        review_staged_proposal("missing-skill", decision="rejected", base_dir=tmp_path)
