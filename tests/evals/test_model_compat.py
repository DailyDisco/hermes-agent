"""Tests for model_compat reasoning-leak detection and model-lock regression guard."""

from __future__ import annotations

import json

from evals.model_compat import (
    build_lock_from_results,
    check_lock_regressions,
    empty_locked_pairs,
    has_reasoning_leak,
    judge_compat_reply,
    lock_allows,
    lock_verdict,
    main,
)


def test_reasoning_leak_and_reply_judging():
    assert has_reasoning_leak("OK") is False
    assert has_reasoning_leak("<thought>secret</thought>OK") is True
    assert has_reasoning_leak("<think>chain</think>Okay") is True
    assert has_reasoning_leak("<|thought|>steps") is True

    clean = judge_compat_reply("Okay, ready.")
    assert clean["status"] == "pass"
    assert clean["code"] == "ok"

    leaked = judge_compat_reply("<thought>plan</thought>OK")
    assert leaked["status"] == "fail"
    assert leaked["code"] == "reasoning_leak"

    missing_ok = judge_compat_reply("Sure thing")
    assert missing_ok["status"] == "fail"
    assert missing_ok["code"] == "missing_ok"

    empty = judge_compat_reply("   ", silence_reason="stream ended early")
    assert empty["status"] == "fail"
    assert empty["code"] == "empty"
    assert "stream ended early" in empty["detail"]


def test_lock_verdict_allows_and_empty_pairs():
    lock = {
        "checkedAt": "2026-12-01",
        "engines": {
            "hermes": {
                "clients": {"anthropic": "0.50.0"},
                "providers": {
                    "anthropic": {
                        "verified": ["claude-sonnet-4-6"],
                        "refused": {"claude-opus-4-0": "upgrade required"},
                    },
                    "xai": {
                        "verified": [],
                        "refused": {"grok-3": "timeout"},
                    },
                },
            }
        },
    }

    assert lock_verdict(lock, "hermes", "anthropic", "claude-sonnet-4-6") == {"status": "verified"}
    assert lock_verdict(lock, "hermes", "anthropic", "claude-opus-4-0") == {
        "status": "refused",
        "said": "upgrade required",
    }
    assert lock_verdict(lock, "hermes", "anthropic", "claude-new") == {"status": "unchecked"}
    assert lock_verdict(lock, "hermes", "google", "gemini-2.5-pro") == {"status": "open"}

    assert lock_allows(lock, "hermes", "anthropic", "claude-sonnet-4-6") is True
    assert lock_allows(lock, "hermes", "anthropic", "claude-opus-4-0") is False
    assert lock_allows(lock, "hermes", "anthropic", "claude-new") is False
    assert lock_allows(lock, "hermes", "google", "gemini-2.5-pro") is True
    assert empty_locked_pairs(lock, "hermes") == ["xai"]


def test_build_lock_regressions_and_cli(tmp_path):
    secret = "sk-ant-api03-secretvalue1234567890"
    initial_results = [
        {
            "engine": "hermes",
            "provider": "anthropic",
            "model": "claude-sonnet-4-6",
            "status": "pass",
            "clients": {"anthropic": "0.50.0"},
        },
        {
            "engine": "hermes",
            "provider": "openai",
            "model": "gpt-4o",
            "status": "fail",
            "detail": f"auth failure with {secret}",
        },
    ]

    built = build_lock_from_results(initial_results, checked_at="2026-12-01")
    assert built["engines"]["hermes"]["providers"]["anthropic"]["verified"] == ["claude-sonnet-4-6"]
    refused_openai = built["engines"]["hermes"]["providers"]["openai"]["refused"]["gpt-4o"]
    assert secret not in refused_openai

    regressions_ok = check_lock_regressions(
        built,
        [
            {"engine": "hermes", "provider": "anthropic", "model": "claude-sonnet-4-6", "status": "pass"},
            {"engine": "hermes", "provider": "openai", "model": "gpt-4o", "status": "fail", "detail": "still refused"},
        ],
    )
    assert regressions_ok == []

    regressions_fail = check_lock_regressions(
        built,
        [
            {
                "engine": "hermes",
                "provider": "anthropic",
                "model": "claude-sonnet-4-6",
                "status": "fail",
                "code": "reasoning_leak",
                "detail": f"leaked {secret}",
            }
        ],
    )
    assert len(regressions_fail) == 1
    assert regressions_fail[0]["model"] == "claude-sonnet-4-6"
    assert secret not in regressions_fail[0]["detail"]

    results_path = tmp_path / "results.json"
    lock_path = tmp_path / "model-lock.json"
    bad_results_path = tmp_path / "bad_results.json"

    results_path.write_text(json.dumps(initial_results), encoding="utf-8")
    assert main(["lock", "--results", str(results_path), "--out", str(lock_path), "--date", "2026-12-01"]) == 0
    assert main(["guard", "--lock", str(lock_path), "--results", str(results_path)]) == 0

    bad_results_path.write_text(
        json.dumps([
            {
                "engine": "hermes",
                "provider": "anthropic",
                "model": "claude-sonnet-4-6",
                "status": "fail",
                "detail": "400 unsupported client",
            }
        ]),
        encoding="utf-8",
    )
    assert main(["guard", "--lock", str(lock_path), "--results", str(bad_results_path), "--json"]) == 1
