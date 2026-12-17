"""Attachment handling (images, documents, voice) for multimodal agent turns."""

from __future__ import annotations

import base64
import json
import mimetypes
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from hirox.security import wrap_untrusted_content

MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
MAX_TOTAL_ATTACHMENT_BYTES = 20 * 1024 * 1024
MAX_DOC_CHARS = 20000
_TEXT_MIMES = (
    "application/json",
    "application/xml",
    "application/x-yaml",
    "application/yaml",
    "application/csv",
    "application/javascript",
)


def make_attachment(name: str, data: bytes, mime: str = "") -> dict[str, Any]:
    if len(data) > MAX_ATTACHMENT_BYTES:
        raise ValueError(f"attachment '{name}' exceeds {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB limit")
    guessed = mime or mimetypes.guess_type(name)[0] or "application/octet-stream"
    return {"name": name, "mime": guessed.lower(), "data": data}


def load_attachment_file(path: str) -> dict[str, Any]:
    p = Path(path).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"not a file: {p}")
    if p.stat().st_size > MAX_ATTACHMENT_BYTES:
        raise ValueError(f"file too large: {p}")
    return make_attachment(p.name, p.read_bytes())


def transcribe_audio(provider_cfg: dict[str, Any], data: bytes, filename: str, model: str, timeout: int = 120) -> str:
    """Transcribe audio via an OpenAI-compatible /audio/transcriptions endpoint."""
    from hirox.providers import resolve_api_key

    base_url = str(provider_cfg.get("base_url", "")).rstrip("/")
    if not base_url:
        raise RuntimeError("provider base_url is empty")
    boundary = uuid.uuid4().hex
    safe_name = "".join(c for c in filename if c.isalnum() or c in "._-") or "audio.ogg"
    body = b"".join(
        [
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\n{model}\r\n".encode(),
            (
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{safe_name}\"\r\n"
                "Content-Type: application/octet-stream\r\n\r\n"
            ).encode(),
            data,
            f"\r\n--{boundary}--\r\n".encode(),
        ]
    )
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    key = resolve_api_key(provider_cfg)
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(f"{base_url}/audio/transcriptions", data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            out = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"transcription HTTP {exc.code}") from exc
    return str(out.get("text", "")).strip()


def _extract_pdf_text(data: bytes) -> str | None:
    exe = shutil.which("pdftotext")
    if not exe:
        return None
    with tempfile.NamedTemporaryFile(suffix=".pdf") as tmp:
        tmp.write(data)
        tmp.flush()
        try:
            res = subprocess.run([exe, "-layout", tmp.name, "-"], capture_output=True, timeout=30, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return None
    return res.stdout.decode("utf-8", errors="replace") if res.returncode == 0 else None


def build_user_content(
    text: str,
    attachments: list[dict[str, Any]] | None,
    config: dict[str, Any] | None = None,
    provider_cfg: dict[str, Any] | None = None,
) -> str | list[dict[str, Any]]:
    """Return OpenAI-style message content: plain string, or a parts list when images are present."""
    if not attachments:
        return text
    cfg_agent = (config or {}).get("agent") or {}
    text_parts: list[str] = [text] if text else []
    image_parts: list[dict[str, Any]] = []
    total = 0
    for att in attachments:
        data: bytes = att.get("data") or b""
        name = str(att.get("name", "attachment"))
        mime = str(att.get("mime", "application/octet-stream"))
        total += len(data)
        if total > MAX_TOTAL_ATTACHMENT_BYTES:
            text_parts.append(f"[attachment '{name}' skipped: total size limit reached]")
            continue
        if mime.startswith("image/"):
            b64 = base64.b64encode(data).decode("ascii")
            image_parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
            text_parts.append(f"[image attached: {name}]")
        elif mime.startswith("audio/") or mime in ("application/ogg", "video/ogg"):
            model = str(cfg_agent.get("transcription_model", "") or "")
            if provider_cfg and model:
                try:
                    transcript = transcribe_audio(provider_cfg, data, name, model)
                    text_parts.append(wrap_untrusted_content(f"voice:{name}", transcript or "(empty transcript)"))
                except Exception as exc:  # noqa: BLE001
                    text_parts.append(f"[voice message '{name}' could not be transcribed: {exc}]")
            else:
                text_parts.append(
                    f"[voice message '{name}' received; set agent.transcription_model to enable transcription]"
                )
        elif mime.startswith("text/") or mime in _TEXT_MIMES:
            body = data.decode("utf-8", errors="replace")[:MAX_DOC_CHARS]
            text_parts.append(wrap_untrusted_content(f"file:{name}", body))
        elif mime == "application/pdf":
            extracted = _extract_pdf_text(data)
            if extracted:
                text_parts.append(wrap_untrusted_content(f"pdf:{name}", extracted[:MAX_DOC_CHARS]))
            else:
                text_parts.append(f"[PDF '{name}' received ({len(data) // 1024} KB); install pdftotext to read it]")
        else:
            text_parts.append(f"[file '{name}' ({mime}, {len(data) // 1024} KB) received; unsupported type]")
    joined = "\n\n".join(p for p in text_parts if p)
    if not image_parts:
        return joined
    return [{"type": "text", "text": joined}] + image_parts


def decode_webhook_attachments(raw: Any) -> list[dict[str, Any]]:
    """Decode webhook JSON attachments: [{name, mime, data_base64}]."""
    out: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return out
    for item in raw[:8]:
        if not isinstance(item, dict):
            continue
        b64 = str(item.get("data_base64", ""))
        if len(b64) > MAX_ATTACHMENT_BYTES * 4 // 3 + 4:
            raise ValueError("attachment too large")
        try:
            data = base64.b64decode(b64, validate=True)
        except Exception as exc:
            raise ValueError("invalid base64 attachment") from exc
        out.append(make_attachment(str(item.get("name", "attachment"))[:120], data, str(item.get("mime", ""))))
    return out
