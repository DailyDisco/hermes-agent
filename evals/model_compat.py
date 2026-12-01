"""Model compatibility reply checks and ``model-lock.json`` regression guard.

Ported from OpenBot's ``scripts/model-compat.ts`` and ``shared/model-lock.ts``
checks: catches leaked reasoning tags in user-visible replies (for example
``<thought>...</thought>OK``), evaluates 4-state lock verdicts
(``verified``, ``refused``, ``unchecked``, ``open``), rebuilds scrubbed lock
manifests, and fails CI when a previously verified model regresses.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Optional

REASONING_IN_REPLY_RE = re.compile(
    r"</?(?:thought|think|thinking|reasoning)>|<\|thought\|>",
    re.IGNORECASE,
)
_OK_RE = re.compile(r"\bok(?:ay)?\b", re.IGNORECASE)
_FALLBACK_SECRET_RE = re.compile(
    r"(?:sk-ant-[A-Za-z0-9_-]{8,}|sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{10,})"
)


def _one_line(text: str, limit: int = 160) -> str:
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: max(0, limit - 3)] + "..."


def _scrub(text: str) -> str:
    value = str(text or "")
    if not value:
        return ""
    try:
        from agent.redact import redact_sensitive_text

        return redact_sensitive_text(value)
    except Exception:
        return _FALLBACK_SECRET_RE.sub("[REDACTED]", value)


def has_reasoning_leak(text: str) -> bool:
    """Return True if user-visible reply text contains raw reasoning tags."""
    return bool(REASONING_IN_REPLY_RE.search(str(text or "")))


def judge_compat_reply(text: str, *, silence_reason: str = "empty reply") -> dict[str, str]:
    """Evaluate a model compatibility probe reply for reasoning leakage and ``OK``."""
    raw = str(text or "")
    if has_reasoning_leak(raw):
        return {
            "status": "fail",
            "code": "reasoning_leak",
            "detail": f"answered with its reasoning in the reply text: {_one_line(_scrub(raw), 160)}",
        }
    if _OK_RE.search(raw):
        return {
            "status": "pass",
            "code": "ok",
            "detail": _one_line(_scrub(raw), 80),
        }
    if raw.strip():
        return {
            "status": "fail",
            "code": "missing_ok",
            "detail": f"answered without OK: {_one_line(_scrub(raw), 160)}",
        }
    return {
        "status": "fail",
        "code": "empty",
        "detail": _one_line(_scrub(silence_reason), 160),
    }


def lock_verdict(
    lock: dict[str, Any],
    engine: Optional[str],
    provider: Optional[str],
    model: str,
) -> dict[str, Any]:
    """Return the 4-state model lock verdict for *(engine, provider, model)*."""
    if not engine or not provider or not isinstance(lock, dict):
        return {"status": "open"}
    engines = lock.get("engines")
    if not isinstance(engines, dict):
        return {"status": "open"}
    eng = engines.get(engine)
    if not isinstance(eng, dict):
        return {"status": "open"}
    providers = eng.get("providers")
    if not isinstance(providers, dict):
        return {"status": "open"}
    pair = providers.get(provider)
    if not isinstance(pair, dict):
        return {"status": "open"}

    verified = pair.get("verified") or []
    if model in verified:
        return {"status": "verified"}
    refused = pair.get("refused") or {}
    if isinstance(refused, dict) and model in refused:
        return {"status": "refused", "said": str(refused[model])}
    return {"status": "unchecked"}


def lock_allows(
    lock: dict[str, Any],
    engine: Optional[str],
    provider: Optional[str],
    model: str,
) -> bool:
    """Return True if the model is verified or its (engine, provider) pair is open."""
    status = lock_verdict(lock, engine, provider, model)["status"]
    return status in ("verified", "open")


def empty_locked_pairs(lock: dict[str, Any], engine: str) -> list[str]:
    """Return sorted locked provider names for *engine* that verify zero models."""
    engines = lock.get("engines") if isinstance(lock, dict) else None
    eng = engines.get(engine) if isinstance(engines, dict) else None
    providers = eng.get("providers") if isinstance(eng, dict) else None
    if not isinstance(providers, dict):
        return []
    return sorted(
        provider
        for provider, pair in providers.items()
        if isinstance(pair, dict) and len(pair.get("verified") or []) == 0
    )


def build_lock_from_results(
    results: list[dict[str, Any]],
    *,
    checked_at: str,
    existing_lock: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Build a canonical sorted ``model-lock.json`` structure from probe results."""
    engines: dict[str, dict[str, Any]] = {}
    if isinstance(existing_lock, dict) and isinstance(existing_lock.get("engines"), dict):
        for eng_name, eng_data in existing_lock["engines"].items():
            if not isinstance(eng_data, dict):
                continue
            clients = dict(eng_data.get("clients") or {})
            providers_copy: dict[str, dict[str, Any]] = {}
            for prov_name, pair in (eng_data.get("providers") or {}).items():
                if isinstance(pair, dict):
                    providers_copy[prov_name] = {
                        "verified": list(pair.get("verified") or []),
                        "refused": dict(pair.get("refused") or {}),
                    }
            engines[eng_name] = {"clients": clients, "providers": providers_copy}

    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for row in results:
        engine = str(row.get("engine") or "").strip()
        provider = str(row.get("provider") or "").strip()
        model = str(row.get("model") or "").strip()
        status = str(row.get("status") or "").strip().lower()
        if not engine or not provider or not model:
            continue

        eng_entry = engines.setdefault(engine, {"clients": {}, "providers": {}})
        clients = row.get("clients")
        if isinstance(clients, dict):
            for k, v in clients.items():
                eng_entry["clients"][str(k)] = str(v)

        bucket = grouped.setdefault((engine, provider), {"verified": set(), "refused": {}})
        if status == "pass":
            bucket["verified"].add(model)
            bucket["refused"].pop(model, None)
        elif status == "fail":
            bucket["verified"].discard(model)
            bucket["refused"][model] = _one_line(_scrub(str(row.get("detail") or "failed")), 200)

    for (engine, provider), bucket in grouped.items():
        engines[engine]["providers"][provider] = {
            "verified": sorted(bucket["verified"]),
            "refused": {k: bucket["refused"][k] for k in sorted(bucket["refused"])},
        }

    ordered_engines = {}
    for eng_name in sorted(engines):
        eng_entry = engines[eng_name]
        ordered_engines[eng_name] = {
            "clients": {k: eng_entry["clients"][k] for k in sorted(eng_entry["clients"])},
            "providers": {
                p: eng_entry["providers"][p] for p in sorted(eng_entry["providers"])
            },
        }

    return {"checkedAt": checked_at, "engines": ordered_engines}


def check_lock_regressions(
    lock: dict[str, Any],
    results: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return regression entries for verified lock models that failed in *results*."""
    regressions: list[dict[str, Any]] = []
    for row in results:
        engine = str(row.get("engine") or "").strip()
        provider = str(row.get("provider") or "").strip()
        model = str(row.get("model") or "").strip()
        status = str(row.get("status") or "").strip().lower()
        if not engine or not provider or not model or status == "pass":
            continue
        verdict = lock_verdict(lock, engine, provider, model)
        if verdict["status"] == "verified":
            regressions.append(
                {
                    "engine": engine,
                    "provider": provider,
                    "model": model,
                    "code": str(row.get("code") or status or "fail"),
                    "detail": _one_line(_scrub(str(row.get("detail") or "failed")), 200),
                }
            )
    return regressions


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Model compatibility and model-lock CLI guard")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    guard_p = sub.add_parser("guard", help="Fail if any previously verified model regressed")
    guard_p.add_argument("--lock", required=True, help="Path to existing model-lock.json")
    guard_p.add_argument("--results", required=True, help="Path to probe results JSON array")
    guard_p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")

    lock_p = sub.add_parser("lock", help="Write sorted model-lock.json from probe results")
    lock_p.add_argument("--results", required=True, help="Path to probe results JSON array")
    lock_p.add_argument("--out", required=True, help="Output path for model-lock.json")
    lock_p.add_argument("--date", required=True, help="Check date YYYY-MM-DD")
    lock_p.add_argument("--existing", default=None, help="Optional existing model-lock.json")

    args = parser.parse_args(argv)
    if args.subcommand == "guard":
        lock_data = _load_json(Path(args.lock))
        results_data = _load_json(Path(args.results))
        if not isinstance(results_data, list):
            raise ValueError("results JSON must be a list")
        regressions = check_lock_regressions(lock_data, results_data)
        if args.as_json:
            print(json.dumps({"regressions": regressions}, indent=2))
        else:
            if not regressions:
                print("OK: zero model-lock regressions")
            else:
                for reg in regressions:
                    print(
                        f"REGRESSION {reg['engine']} {reg['provider']}/{reg['model']}: "
                        f"[{reg['code']}] {reg['detail']}"
                    )
        return 1 if regressions else 0

    results_data = _load_json(Path(args.results))
    if not isinstance(results_data, list):
        raise ValueError("results JSON must be a list")
    existing = _load_json(Path(args.existing)) if args.existing else None
    lock_payload = build_lock_from_results(results_data, checked_at=args.date, existing_lock=existing)
    Path(args.out).write_text(json.dumps(lock_payload, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
