"""Provider fallback: try `agent.fallback_providers` when the active provider fails."""

from __future__ import annotations

import http.client
from typing import Any, Callable

from hirox.security import log_security_event, redact_secrets

# RuntimeError covers HTTP/connection/missing-key errors from providers; OSError covers read timeouts.
_RETRYABLE = (RuntimeError, ValueError, OSError, http.client.HTTPException)


def fallback_chain(config: dict[str, Any] | None) -> list[tuple[str, dict[str, Any], str]]:
    """Parse `provider:model` entries (list or comma-separated string); unknown providers are skipped."""
    raw = ((config or {}).get("agent") or {}).get("fallback_providers") or []
    if isinstance(raw, str):
        raw = raw.split(",")
    providers = (config or {}).get("providers") or {}
    chain = []
    for entry in raw:
        pid, _, model = str(entry).strip().partition(":")
        cfg = providers.get(pid)
        if not cfg:
            continue
        model = model or next(iter(cfg.get("models") or []), "")
        if model:
            chain.append((pid, cfg, model))
    return chain


def call_with_fallback(
    call: Callable[[dict[str, Any], str], dict[str, Any]],
    config: dict[str, Any] | None,
    provider_id: str,
    provider_cfg: dict[str, Any],
    model: str,
) -> tuple[str, dict[str, Any], str, dict[str, Any]]:
    """Run call(provider_cfg, model). Returns (provider_id, provider_cfg, model, message) that answered."""
    attempts = [(provider_id, provider_cfg, model)]
    attempts += [c for c in fallback_chain(config) if (c[0], c[2]) != (provider_id, model)]
    errors: list[str] = []
    for i, (pid, cfg, mdl) in enumerate(attempts):
        try:
            return pid, cfg, mdl, call(cfg, mdl)
        except _RETRYABLE as exc:
            if len(attempts) == 1:
                raise
            errors.append(f"{pid}/{mdl}: {redact_secrets(str(exc))[:200]}")
            if i + 1 < len(attempts):
                log_security_event("provider_fallback", errors[-1], severity="warn")
    raise RuntimeError("All providers failed. " + " | ".join(errors))
