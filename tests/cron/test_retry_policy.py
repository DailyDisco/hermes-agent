"""Config-driven retry policy for cron jobs (t_6b64b5ad).

Covers: policy resolution + merge order, the recommendation-matching default ladder,
fail-closed validation, the forced-failure ladder escalation through the real
``try_activate_fallback`` walk, per-class backoff, and per-attempt audit rows.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent.chat_completion_helpers import try_activate_fallback
from agent.error_classifier import FailoverReason
from cron.retry_policy import (
    ModelAttemptAudit,
    normalize_retry_policy,
    reasons_for_classes,
    resolve_policy,
)

# The evaluation recommendation (t_33bc057c option b): gemini first, local-pool retry,
# gemini escalation.
INTROSPECT_JOB = {
    "id": "106b9190f368",
    "name": "alpaca-quant-daily-introspect",
    "provider": "gemini",
    "model": "gemini-4-neon",
    "fallback_providers": [{"provider": "qwenlocal", "model": "local-worker"}],
    "retry_policy": {
        "enabled": True,
        "max_attempts": 3,
        "ladder": [
            {"provider": "gemini", "model": "gemini-4-neon"},
            {"provider": "qwenlocal", "model": "local-worker"},
            {"provider": "gemini", "model": "gemini-4-neon"},
        ],
        "backoff_seconds": {"timeout": 10, "malformed_output": 5},
        "trigger_classes": ["provider_unavailable", "rate_limit", "timeout",
                            "context_overflow", "malformed_output"],
    },
}


# ── policy resolution ──────────────────────────────────────────────────────


def test_default_policy_chain_matches_recommendation():
    policy = resolve_policy(INTROSPECT_JOB, {})
    assert policy is not None and policy["enabled"] is True
    # rung 0 (primary) is documentation; the walked chain is rungs 1..max_attempts-1
    assert policy["chain"] == [
        {"provider": "qwenlocal", "model": "local-worker"},
        {"provider": "gemini", "model": "gemini-4-neon"},
    ]
    assert policy["max_attempts"] == 3
    # failure classes seen in the logs all trigger the ladder
    for reason in ("billing", "rate_limit", "timeout", "context_overflow", "format_error",
                   "incomplete_response", "payload_too_large"):
        assert reason in policy["allowed_reasons"]
    assert policy["backoff_by_reason"]["timeout"] == 10
    assert policy["backoff_by_reason"]["format_error"] == 5  # malformed_output class -> reason values
    assert policy["backoff_by_reason"]["incomplete_response"] == 5
    assert policy["backoff_by_reason"]["billing"] == 0  # rate_limit/billing ride runtime cooldowns


def test_absent_policy_is_legacy_none():
    job = {k: v for k, v in INTROSPECT_JOB.items() if k != "retry_policy"}
    assert resolve_policy(job, {}) is None


def test_job_enabled_false_reverts_to_legacy():
    job = dict(INTROSPECT_JOB, retry_policy=dict(INTROSPECT_JOB["retry_policy"], enabled=False))
    assert resolve_policy(job, {}) is None


def test_global_kill_switch_overrides_job_policy():
    cfg = {"cron": {"model_retry_policy": {"enabled": False}}}
    assert resolve_policy(INTROSPECT_JOB, cfg) is None


def test_global_config_provides_defaults_job_overrides():
    cfg = {"cron": {"model_retry_policy": {"max_attempts": 2,
                                           "backoff_seconds": {"timeout": 7}}}}
    job = dict(INTROSPECT_JOB, retry_policy={
        "ladder": INTROSPECT_JOB["retry_policy"]["ladder"],
        "trigger_classes": INTROSPECT_JOB["retry_policy"]["trigger_classes"],
    })
    policy = resolve_policy(job, cfg)
    # global max_attempts truncates the chain; global backoff applies where the job is silent
    assert len(policy["chain"]) == 1
    assert policy["chain"][0]["model"] == "local-worker"
    assert policy["backoff_by_reason"]["timeout"] == 7
    # a job-level value overrides the global one
    job2 = dict(INTROSPECT_JOB,
                retry_policy=dict(INTROSPECT_JOB["retry_policy"], max_attempts=2))
    assert len(resolve_policy(job2, cfg)["chain"]) == 1


def test_ladder_synthesized_from_pinned_route_plus_fallbacks():
    job = {k: v for k, v in INTROSPECT_JOB.items() if k != "retry_policy"}
    job["retry_policy"] = {"enabled": True}
    policy = resolve_policy(job, {})
    assert policy["ladder"][0] == {"provider": "gemini", "model": "gemini-4-neon"}
    assert policy["chain"] == [{"provider": "qwenlocal", "model": "local-worker"}]


def test_max_attempts_one_disables_walk():
    job = dict(INTROSPECT_JOB, retry_policy=dict(INTROSPECT_JOB["retry_policy"], max_attempts=1))
    policy = resolve_policy(job, {})
    assert policy["chain"] == []


def test_invalid_policy_fails_closed_at_normalize():
    with pytest.raises(ValueError):
        normalize_retry_policy({"ladder": [{"provider": "gemini"}]})  # missing model
    with pytest.raises(ValueError):
        normalize_retry_policy({"backoff_seconds": {"nope": 5}})  # unknown class
    with pytest.raises(ValueError):
        normalize_retry_policy({"trigger_classes": ["bogus"]})
    with pytest.raises(ValueError):
        normalize_retry_policy({"max_attempts": 0})
    # a malformed hand-edited job policy degrades to legacy instead of crashing the fire
    job = dict(INTROSPECT_JOB, retry_policy={"ladder": "not-a-list"})
    assert resolve_policy(job, {}) is None


def test_reasons_for_classes_mapping():
    assert reasons_for_classes(["timeout"]) == frozenset({"timeout"})
    assert "payload_too_large" in reasons_for_classes(["context_overflow"])


# ── forced-failure ladder escalation (real walk) ───────────────────────────


def _fake_agent(policy):
    agent = MagicMock()
    agent.log_prefix, agent.quiet_mode = "", True
    agent.model, agent.provider, agent.base_url = "gemini-4-neon", "gemini", ""
    agent.api_mode = "chat_completions"
    agent._fallback_chain = policy["chain"]
    agent._fallback_index = 0
    agent._fallback_allowed_reasons = policy["allowed_reasons"]
    agent._fallback_activated = False
    agent._credential_pool = None
    agent.session_prompt_tokens = 2690
    agent._retry_backoff_seconds = policy["backoff_by_reason"]
    # _arm_rate_limit_cooldown does arithmetic on this; a MagicMock leak would TypeError.
    agent._rate_limit_backoff_count = 0
    return agent


def _bind_recording(monkeypatch, rows):
    """bind_route_entry stand-in: swaps the agent's route like the real binder, records nothing."""
    import agent.route_binding

    def fake_bind(agent, fb, fb_provider, fb_model):
        old_model, old_provider = agent.model, agent.provider
        agent.model = fb_model
        agent.provider = fb_provider
        rows.append(("bound", fb_model, fb_provider))
        return (old_model, old_provider)

    monkeypatch.setattr(agent.route_binding, "bind_route_entry", fake_bind)


def test_forced_failure_ladder_escalates_and_audits(monkeypatch):
    policy = resolve_policy(INTROSPECT_JOB, {})
    rows: list[dict] = []
    audit = ModelAttemptAudit("106b9190f368", "fire1", writer=rows.append)
    agent = _fake_agent(policy)
    agent._attempt_audit_cb = audit.agent_callback
    _bind_recording(monkeypatch, [])  # bind confirmations go to their own list, not the audit rows
    try:
        monkeypatch.setattr("agent.native_compaction.resolve_native_compaction_capabilities",
                            lambda **kw: {}, raising=False)
    except Exception:
        pass

    # attempt 1: gemini refuses for billing -> ladder escalates to the local-pool rung
    assert try_activate_fallback(agent, reason=FailoverReason.billing) is True
    assert agent.model == "local-worker" and agent.provider == "qwenlocal"

    # attempt 2: local pool times out -> escalation rung puts gemini back
    assert try_activate_fallback(agent, reason=FailoverReason.timeout) is True
    assert agent.model == "gemini-4-neon" and agent.provider == "gemini"

    # attempt 3: escalation rung also fails -> chain exhausted, walk returns False
    assert try_activate_fallback(agent, reason=FailoverReason.server_error) is False

    events = [(r["event"], r["attempt"], r["model"], r["reason"], r["reason_class"],
               r["outcome"]) for r in rows]
    assert events == [
        ("attempt_failed", 1, "gemini-4-neon", "billing", "provider_unavailable", "failed"),
        ("attempt_failed", 2, "local-worker", "timeout", "timeout", "failed"),
        ("chain_exhausted", 3, "gemini-4-neon", "server_error", "provider_unavailable", "failed"),
    ]
    # every attempt row carries model + token count + latency + outcome
    for r in rows:
        assert r["prompt_tokens"] == 2690
        assert isinstance(r["latency_ms"], int) and r["latency_ms"] >= 0
        assert r["job_id"] == "106b9190f368" and r["fire_id"] == "fire1"
        assert r["to_model"] or r["event"] == "chain_exhausted"


def test_audit_finish_success_and_error_attempts(monkeypatch):
    policy = resolve_policy(INTROSPECT_JOB, {})
    rows: list[dict] = []
    audit = ModelAttemptAudit("j", "f", writer=rows.append)
    agent = _fake_agent(policy)
    agent._attempt_audit_cb = audit.agent_callback
    _bind_recording(monkeypatch, rows)

    # success on the retry rung: one failed attempt + terminal success on attempt 2
    assert try_activate_fallback(agent, reason=FailoverReason.billing) is True
    audit.finish({"prompt_tokens": 3000, "completion_tokens": 500, "total_tokens": 3500}, None,
                 model=agent.model, provider=agent.provider)
    assert rows[-1]["event"] == "run_finished"
    assert rows[-1]["attempt"] == 2
    assert rows[-1]["outcome"] == "success"
    assert rows[-1]["model"] == "local-worker"
    assert rows[-1]["prompt_tokens"] == 3000

    # error with no switch at all: terminal row is attempt 1
    rows2: list[dict] = []
    audit2 = ModelAttemptAudit("j", "f2", writer=rows2.append)
    audit2.finish({}, "RuntimeError: boom", model="gemini-4-neon", provider="gemini")
    assert rows2[0]["event"] == "run_finished"
    assert rows2[0]["attempt"] == 1
    assert rows2[0]["outcome"] == "error"
    assert rows2[0]["error"] == "RuntimeError: boom"


def test_audit_rows_land_in_separate_jsonl_file(tmp_path):
    audit = ModelAttemptAudit("j", "f", hermes_home=tmp_path)
    audit.agent_callback({"event": "fallback_switch", "from_model": "m1", "from_provider": "p1",
                          "to_model": "m2", "to_provider": "p2", "reason": "billing",
                          "prompt_tokens": 100})
    audit.finish({"prompt_tokens": 100}, None, model="m2", provider="p2")
    path = tmp_path / "cron" / "model_attempt_audit.jsonl"
    assert path.exists()
    lines = [line for line in path.read_text().splitlines() if line.strip()]
    assert len(lines) == 2
    assert '"attempt_failed"' in lines[0] and '"run_finished"' in lines[1]


def test_backoff_sleeps_only_for_configured_classes(monkeypatch):
    import agent.chat_completion_helpers as cch

    slept: list[float] = []
    monkeypatch.setattr(cch.time, "sleep", lambda s: slept.append(s))
    policy = resolve_policy(INTROSPECT_JOB, {})
    agent = _fake_agent(policy)
    _bind_recording(monkeypatch, [])

    # timeout class carries a 10s flat backoff
    assert try_activate_fallback(agent, reason=FailoverReason.timeout) is True
    assert slept == [10.0]
    # billing class is 0s (runtime cooldown machinery owns it): no additional sleep
    assert try_activate_fallback(agent, reason=FailoverReason.billing) is True
    assert slept == [10.0]


def test_backoff_capped(monkeypatch):
    import agent.chat_completion_helpers as cch

    slept: list[float] = []
    monkeypatch.setattr(cch.time, "sleep", lambda s: slept.append(s))
    agent = _fake_agent(resolve_policy(INTROSPECT_JOB, {}))
    agent._retry_backoff_seconds = {"timeout": 999}
    _bind_recording(monkeypatch, [])
    assert try_activate_fallback(agent, reason=FailoverReason.timeout) is True
    assert slept == [cch._RETRY_BACKOFF_CAP_S]


# ── scheduler wiring ───────────────────────────────────────────────────────


def test_scheduler_chain_and_allowed_reasons_use_policy():
    from cron.scheduler import _job_fallback_chain, _resolve_fallback_allowed_reasons

    chain = _job_fallback_chain(INTROSPECT_JOB, {})
    assert chain == [
        {"provider": "qwenlocal", "model": "local-worker"},
        {"provider": "gemini", "model": "gemini-4-neon"},
    ]
    allowed = _resolve_fallback_allowed_reasons(INTROSPECT_JOB, {})
    assert "billing" in allowed and "timeout" in allowed and "context_overflow" in allowed

    legacy = {k: v for k, v in INTROSPECT_JOB.items() if k != "retry_policy"}
    allowed_legacy = _resolve_fallback_allowed_reasons(legacy, {})
    assert allowed_legacy is not None  # fallback_providers present -> legacy gate
    # no policy, no fallback_providers -> no gate (unpinned global chain)
    bare = {"id": "x", "provider": "gemini", "model": "gemini-4-neon"}
    assert _resolve_fallback_allowed_reasons(bare, {}) is None