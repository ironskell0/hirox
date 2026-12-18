"""Text-to-speech replies via an OpenAI-compatible /audio/speech endpoint."""

from __future__ import annotations

import json
import urllib.request
from typing import Any

from hirox.providers import resolve_api_key
from hirox.security import redact_secrets

MAX_TTS_CHARS = 4000


def wants_voice_reply(config: dict[str, Any], incoming_was_voice: bool) -> bool:
    ag = config.get("agent") or {}
    mode = str(ag.get("tts_mode", "voice"))
    if not ag.get("tts_model") or mode == "off":
        return False
    return mode == "always" or incoming_was_voice


def synthesize(config: dict[str, Any], text: str, timeout: int = 60) -> bytes:
    """Return Opus audio for text, using agent.tts_provider (default: the chat provider)."""
    ag = config.get("agent") or {}
    pid = str(ag.get("tts_provider") or ag.get("provider", "openai"))
    provider_cfg = (config.get("providers") or {}).get(pid) or {}
    base_url = str(provider_cfg.get("base_url", "")).rstrip("/")
    if not base_url:
        raise RuntimeError(f"no base_url for TTS provider '{pid}'")
    headers = {"Content-Type": "application/json"}
    key = resolve_api_key(provider_cfg)
    if key:
        headers["Authorization"] = f"Bearer {key}"
    body = {
        "model": str(ag["tts_model"]),
        "voice": str(ag.get("tts_voice") or "alloy"),
        "input": redact_secrets(text)[:MAX_TTS_CHARS],
        "response_format": "opus",
    }
    req = urllib.request.Request(
        f"{base_url}/audio/speech", data=json.dumps(body).encode("utf-8"), headers=headers, method="POST"
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()
