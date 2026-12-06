"""Validate explicitly authorized, credential-free cron fallback routes."""

from typing import Any

from hermes_cli.fallback_config import get_fallback_chain


PROVIDER_UNAVAILABLE_REASONS = frozenset({
    "auth", "auth_permanent", "billing", "rate_limit", "upstream_rate_limit",
    "upstream_blocked", "overloaded", "server_error", "timeout", "model_not_found",
    "model_entitlement", "ssl_cert_verification",
})


def normalize_job_fallback_providers(value: Any) -> list[dict[str, str]] | None:
    """None inherits normal pin policy; [] disables fallback; invalid routes fail closed.

    Jobs reference configured providers. Endpoint and credential overrides stay in provider
    configuration, so adding a fallback cannot redirect a stored key to another origin.
    """
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError("fallback_providers must be a list of provider/model routes or null.")
    for entry in value:
        if not isinstance(entry, dict) or set(entry) != {"provider", "model"}:
            raise ValueError("fallback_providers entries must contain only provider and model.")
        if any(not isinstance(entry[key], str) or not entry[key].strip()
               for key in ("provider", "model")):
            raise ValueError("fallback_providers provider and model must be nonempty strings.")
    return get_fallback_chain({"fallback_providers": value})
