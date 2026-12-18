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


OGG_SAMPLE_RATE = 48000
DISCORD_WAVEFORM_POINTS = 256


def ogg_duration_seconds(audio: bytes) -> float:
    """Duration of an Ogg Opus stream from the last page's granule position (48 kHz)."""
    idx = audio.rfind(b"OggS")
    if idx < 0 or len(audio) < idx + 14:
        return 1.0
    granule = int.from_bytes(audio[idx + 6 : idx + 14], "little", signed=True)
    return max(0.1, granule / OGG_SAMPLE_RATE) if granule > 0 else 1.0


def waveform_b64(audio: bytes, points: int = DISCORD_WAVEFORM_POINTS) -> str:
    """Rough 0-255 amplitude preview for voice-message UIs (derived from compressed byte spread)."""
    import base64

    if not audio:
        return base64.b64encode(bytes(points)).decode("ascii")
    size = max(1, len(audio) // points)
    values = []
    for i in range(points):
        chunk = audio[i * size : (i + 1) * size] or b"\x00"
        values.append(min(255, (max(chunk) - min(chunk))))
    return base64.b64encode(bytes(values)).decode("ascii")


def encode_multipart(
    fields: dict[str, str], files: list[tuple[str, str, str, bytes]]
) -> tuple[bytes, str]:
    """Build a multipart/form-data body. files: (field, filename, mime, data). Returns (body, content_type)."""
    import uuid

    boundary = uuid.uuid4().hex
    parts: list[bytes] = []
    for key, value in fields.items():
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{value}\r\n".encode())
    for field_name, filename, mime, data in files:
        parts.append(
            (
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field_name}\"; filename=\"{filename}\"\r\n"
                f"Content-Type: {mime}\r\n\r\n"
            ).encode()
        )
        parts.append(data)
        parts.append(b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def is_audio_attachment(att: dict[str, Any]) -> bool:
    mime = str(att.get("mime", ""))
    return mime.startswith("audio/") or mime in ("application/ogg", "video/ogg")
