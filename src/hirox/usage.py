"""Persistent token usage, cost estimation, and daily budget enforcement for Hirox."""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from hirox.config import get_home_dir

_LOCK = threading.Lock()
_RETENTION_DAYS = 90


def get_usage_path() -> Path:
    return get_home_dir() / "usage.json"


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _load() -> dict[str, Any]:
    p = get_usage_path()
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save(data: dict[str, Any]) -> None:
    p = get_usage_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    cutoff = (datetime.now() - timedelta(days=_RETENTION_DAYS)).strftime("%Y-%m-%d")
    data = {day: v for day, v in data.items() if day >= cutoff}
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, p)


def estimate_cost(config: dict[str, Any] | None, model: str, prompt_tokens: int, completion_tokens: int) -> float | None:
    """Return USD cost from user-configured `pricing[model]` (per million tokens), or None if unknown."""
    pricing = ((config or {}).get("pricing") or {}).get(model)
    if not isinstance(pricing, dict):
        return None
    try:
        inp = float(pricing.get("input_per_mtok", 0) or 0)
        out = float(pricing.get("output_per_mtok", 0) or 0)
    except (TypeError, ValueError):
        return None
    return (prompt_tokens * inp + completion_tokens * out) / 1_000_000.0


def record_usage(
    provider: str,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    config: dict[str, Any] | None = None,
) -> None:
    """Add token usage to today's per provider/model bucket."""
    key = f"{provider}/{model}"
    cost = estimate_cost(config, model, prompt_tokens, completion_tokens)
    with _LOCK:
        data = _load()
        day = data.setdefault(_today(), {})
        slot = day.setdefault(key, {"prompt_tokens": 0, "completion_tokens": 0, "requests": 0, "cost_usd": 0.0})
        slot["prompt_tokens"] += max(0, int(prompt_tokens))
        slot["completion_tokens"] += max(0, int(completion_tokens))
        slot["requests"] += 1
        if cost is not None:
            slot["cost_usd"] = round(float(slot.get("cost_usd", 0.0)) + cost, 6)
        _save(data)


def get_daily_totals(day: str | None = None) -> dict[str, Any]:
    """Return aggregated totals for a day (default today)."""
    data = _load().get(day or _today(), {})
    totals = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "requests": 0, "cost_usd": 0.0}
    for slot in data.values():
        totals["prompt_tokens"] += int(slot.get("prompt_tokens", 0))
        totals["completion_tokens"] += int(slot.get("completion_tokens", 0))
        totals["requests"] += int(slot.get("requests", 0))
        totals["cost_usd"] += float(slot.get("cost_usd", 0.0))
    totals["total_tokens"] = totals["prompt_tokens"] + totals["completion_tokens"]
    totals["cost_usd"] = round(totals["cost_usd"], 6)
    return totals


def usage_report(days: int = 7) -> list[dict[str, Any]]:
    """Return rows of (day, provider/model, tokens, requests, cost) for the last N days."""
    data = _load()
    cutoff = (datetime.now() - timedelta(days=max(1, days) - 1)).strftime("%Y-%m-%d")
    rows: list[dict[str, Any]] = []
    for day in sorted(data):
        if day < cutoff:
            continue
        for key, slot in sorted(data[day].items()):
            rows.append(
                {
                    "day": day,
                    "model": key,
                    "prompt_tokens": int(slot.get("prompt_tokens", 0)),
                    "completion_tokens": int(slot.get("completion_tokens", 0)),
                    "requests": int(slot.get("requests", 0)),
                    "cost_usd": float(slot.get("cost_usd", 0.0)),
                }
            )
    return rows


def check_budget(config: dict[str, Any] | None) -> tuple[str, str]:
    """Return ('ok'|'warn'|'block', message) according to agent.budget limits (0 = unlimited)."""
    budget = ((config or {}).get("agent") or {}).get("budget") or {}
    try:
        tok_limit = int(budget.get("daily_token_limit", 0) or 0)
        cost_limit = float(budget.get("daily_cost_limit_usd", 0) or 0)
        warn_ratio = float(budget.get("warn_ratio", 0.8) or 0.8)
    except (TypeError, ValueError):
        return "ok", ""
    if tok_limit <= 0 and cost_limit <= 0:
        return "ok", ""
    totals = get_daily_totals()
    ratios: list[tuple[float, str]] = []
    if tok_limit > 0:
        ratios.append((totals["total_tokens"] / tok_limit, f"{totals['total_tokens']:,}/{tok_limit:,} tokens"))
    if cost_limit > 0:
        ratios.append((totals["cost_usd"] / cost_limit, f"${totals['cost_usd']:.4f}/${cost_limit:.2f}"))
    worst, label = max(ratios, key=lambda r: r[0])
    if worst >= 1.0:
        return "block", f"Daily budget exhausted ({label}). Raise agent.budget or wait until tomorrow."
    if worst >= warn_ratio:
        return "warn", f"Daily budget at {worst * 100:.0f}% ({label})."
    return "ok", ""
