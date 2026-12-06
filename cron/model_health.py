"""Pre-flight model health check for cron jobs.

Before a cron job fires, probe the resolved route with one minimal completion. If the probe
fails, walk the job's fallback chain (the same chain the resolution-time walker uses) and switch
to the first healthy entry. The switch is logged and surfaced via the job's fallback notice so it
lands in the delivered report. Cheap and bounded: one request, short timeout, tiny token cap.

Opt-out: ``cron.model_health_check: false`` in config.yaml.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Optional

logger = logging.getLogger(__name__)

_PROBE_TIMEOUT_S = 15.0
_PROBE_MAX_TOKENS = 8
_PROBE_PROMPT = [{"role": "user", "content": "Reply with exactly: OK"}]


def _probe_entry(entry: dict[str, Any], provider: str, model: str,
                 timeout: float = _PROBE_TIMEOUT_S) -> tuple[bool, str]:
    """One minimal completion against the route the swap would build. Returns (ok, reason)."""
    from agent.auxiliary_client import (
        _build_call_kwargs, _create_with_progress_once, _elapsed_ms,
        _provider_requires_stream, extract_content_or_reasoning,
    )
    from agent.route_binding import resolve_route_entry_client
    from hermes_cli.fallback_check import _without_sdk_retries

    try:
        route = resolve_route_entry_client(entry, provider, model, raw_codex=False)
        client, model = route.client, route.model
        if client is None:
            return False, "no usable client"
        client = _without_sdk_retries(client)
        base_url = str(getattr(client, "base_url", "") or "")
        kwargs = _build_call_kwargs(provider, model, list(_PROBE_PROMPT),
                                    max_tokens=_PROBE_MAX_TOKENS, timeout=timeout, base_url=base_url)
        started = time.monotonic()
        raw = _create_with_progress_once(
            client, kwargs, None, provider=provider,
            force_stream=_provider_requires_stream(provider, base_url))
        if not extract_content_or_reasoning(raw):
            return False, "empty completion"
        return True, f"ok ({_elapsed_ms(started)} ms)"
    except Exception as exc:  # health: the probe reports every failure as its verdict
        return False, f"{type(exc).__name__}: {exc}"[:300]


def _chain_for_job(job: dict, cfg: dict) -> list[dict[str, Any]]:
    """The same chain the resolution-time walker uses (pinned jobs get their own only)."""
    from cron.job_fallback import normalize_job_fallback_providers
    from hermes_cli.fallback_config import get_fallback_chain, scoped_fallback_chain

    def _pinned(j: dict) -> bool:
        return any(isinstance(j.get(k), str) and j[k].strip() for k in ("provider", "model", "base_url"))

    try:
        return scoped_fallback_chain(
            get_fallback_chain(cfg), normalize_job_fallback_providers(job.get("fallback_providers")),
            pinned=_pinned(job), owner="cron job") or []
    except Exception:
        logger.debug("model health: chain resolution failed", exc_info=True)
        return []


def preflight_model_health(job: dict, job_id: str, job_name: str, jc: Any, setup: Any) -> Any:
    """Probe the resolved route; on failure, switch to the first healthy fallback entry.

    Mutates and returns ``setup`` (runtime/model/fallback_notice). Never raises.
    """
    try:
        cfg = jc.cfg if isinstance(jc.cfg, dict) else {}
        cron_cfg = cfg.get("cron") if isinstance(cfg.get("cron"), dict) else {}
        cron_cfg = cron_cfg or {}
        if cron_cfg.get("model_health_check") is False:
            return setup

        runtime = setup.runtime or {}
        provider = str(runtime.get("provider") or "").strip()
        model = str(setup.model or "").strip()
        base_url = str(runtime.get("base_url") or "").strip()
        if not provider or not model:
            return setup

        entry = {"provider": provider, "model": model}
        if base_url:
            entry["base_url"] = base_url
        ok, reason = _probe_entry(entry, provider, model)
        if ok:
            logger.debug("Job '%s': pre-flight probe ok (%s)", job_id, reason)
            return setup

        logger.warning(
            "Job '%s': primary model %s/%s failed pre-flight probe (%s)",
            job_id, provider, model, reason)

        chain = _chain_for_job(job, cfg)
        for fb in chain:
            if not isinstance(fb, dict):
                continue
            fb_provider = str(fb.get("provider") or "").strip()
            fb_model = str(fb.get("model") or "").strip()
            if not fb_provider or not fb_model:
                continue
            if fb_provider == provider and fb_model == model:
                continue  # same route as the primary; probing it again proves nothing
            fb_ok, fb_reason = _probe_entry(fb, fb_provider, fb_model)
            if not fb_ok:
                logger.debug("Job '%s': fallback %s/%s probe failed (%s)", job_id, fb_provider, fb_model, fb_reason)
                continue
            try:
                from hermes_cli.fallback_config import (
                    effective_runtime_provider, fallback_entry_runtime_kwargs,
                    pre_agent_fallback_notice,
                )
                from hermes_cli.runtime_provider import resolve_runtime_provider

                new_runtime = resolve_runtime_provider(**fallback_entry_runtime_kwargs(fb))
                new_runtime["provider"] = effective_runtime_provider(fb, new_runtime)
                notice = pre_agent_fallback_notice(provider, model, new_runtime.get("provider"), fb_model)
                old_notice = setup.fallback_notice
                setup.fallback_notice = (f"{old_notice}\n{notice}" if old_notice else notice)
                setup.runtime = new_runtime
                setup.model = fb_model
                logger.info(
                    "Job '%s': pre-flight health check switched %s/%s -> %s/%s (%s)",
                    job_id, provider, model, new_runtime.get("provider"), fb_model, fb_reason)
                return setup
            except Exception as exc:
                logger.debug("Job '%s': fallback %s/%s resolved but failed to swap: %s",
                             job_id, fb_provider, fb_model, exc)
                continue

        logger.warning(
            "Job '%s': no healthy fallback for %s/%s (probe failed: %s); proceeding with primary",
            job_id, provider, model, reason)
        return setup
    except Exception as exc:  # health: the check must never take down a runnable job
        logger.debug("Job '%s': pre-flight model health check errored (%s); proceeding", job_id, exc, exc_info=True)
        return setup
