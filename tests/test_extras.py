"""Provider fallback, history summaries, voice replies and Termux helpers."""

from __future__ import annotations

import copy

import pytest


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HIROX_HOME", str(tmp_path / "h"))
    monkeypatch.setenv("HIROX_CONFIG", str(tmp_path / "config.json"))


def _cfg(**agent):
    from hirox.config import DEFAULT_CONFIG

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["providers"]["openai"]["api_key"] = "test-key"
    cfg["agent"].update(agent)
    return cfg


def _fake_llm(monkeypatch, fail_models=()):
    import hirox.providers as prov
    import hirox.runtime as rt

    seen = []

    def fake(provider_cfg, model, messages, tools=None, **_kw):
        seen.append((model, copy.deepcopy(messages)))
        if model in fail_models:
            raise RuntimeError("HTTP 429 quota")
        is_summary = messages[0]["content"].startswith("You compress")
        return {"content": "SUMMARY" if is_summary else f"ok from {model}"}

    monkeypatch.setattr(prov, "chat_completion_with_tools", fake)
    monkeypatch.setattr(rt, "chat_completion_with_tools", fake)
    return seen


def test_gateway_falls_back_when_provider_fails(monkeypatch):
    from hirox.runtime import HiroxRuntime
    from hirox.usage import usage_report

    _fake_llm(monkeypatch, fail_models=("gpt-4o-mini",))
    rt = HiroxRuntime(config=_cfg(fallback_providers="nope:x, groq:llama3:8b"))
    assert rt.handle_gateway_message("cli", "u", "hi") == "ok from llama3:8b"
    assert [r["model"] for r in usage_report()] == ["groq/llama3:8b"]


def test_all_providers_failing_reports_each(monkeypatch):
    from hirox.fallback import call_with_fallback

    def boom(_cfg_, model):
        raise RuntimeError(f"down {model}")

    cfg = _cfg(fallback_providers=["groq:b"])
    with pytest.raises(RuntimeError, match="down a.*down b"):
        call_with_fallback(boom, cfg, "openai", {}, "a")


def test_old_gateway_history_is_summarized(monkeypatch):
    from hirox.runtime import HiroxRuntime, gateway_session_id
    from hirox.sessions import load_session

    seen = _fake_llm(monkeypatch)
    cfg = _cfg()
    cfg["runtime"]["gateway_history_messages"] = 8
    rt = HiroxRuntime(config=cfg)
    for i in range(30):
        rt.handle_gateway_message("cli", "u", f"msg-{i}")
        sent = seen[-1][1]
        assert len(sent) <= 1 + 1 + 8 + 1  # system, summary, window, new message
    text = str(sent)
    assert "SUMMARY" in text and "msg-28" in text and "msg-1<" not in text
    session = load_session(gateway_session_id("cli", "u"))
    assert session["summary"] == "SUMMARY"
    users = sum(m["role"] == "user" for m in session["messages"])
    assert 0 < session["summarized_turns"] < users
    summary_requests = [m for _, m in seen if m[0]["content"].startswith("You compress")]
    assert "msg-0" in summary_requests[0][1]["content"]
    # every old turn is summarized exactly once
    joined = "".join(m[1]["content"] + "\n" for m in summary_requests)
    assert all(joined.count(f"msg-{i}\n") == 1 for i in range(20))


def test_compaction_keeps_tool_pairs_and_survives_summary_failure(monkeypatch):
    from hirox.compaction import compact

    msgs = [
        {"role": "user", "content": "one"},
        {"role": "assistant", "content": "a"},
        {"role": "user", "content": "two"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]},
        {"role": "tool", "tool_call_id": "1", "content": "r"},
    ]
    cfg = _cfg()
    kw = dict(needed=True, keep_turns=1, config=cfg, provider_id="openai",
              provider_cfg=cfg["providers"]["openai"], model="gpt-4o-mini")
    _fake_llm(monkeypatch, fail_models=("gpt-4o-mini",))
    state: dict = {}
    assert compact(msgs, state, **kw) == msgs and not state
    _fake_llm(monkeypatch)
    view = compact(msgs, state, **kw)
    assert view[1:] == msgs[2:] and "SUMMARY" in view[0]["content"]


def test_voice_reply_only_when_configured(monkeypatch):
    import hirox.voice as voice
    from hirox.gateway import TelegramGateway

    assert not voice.wants_voice_reply(_cfg(), True)
    assert voice.wants_voice_reply(_cfg(tts_model="tts-1"), True)
    assert not voice.wants_voice_reply(_cfg(tts_model="tts-1"), False)
    assert voice.wants_voice_reply(_cfg(tts_model="tts-1", tts_mode="always"), False)

    sent = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self):
            return b"OggS"

    def fake_urlopen(req, timeout=0):
        sent.append((req.full_url, req.data))
        return _Resp()

    monkeypatch.setattr(voice.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr("hirox.config.load_config", lambda *a: _cfg(tts_model="tts-1"))
    TelegramGateway("telegram")._maybe_send_voice("T", 42, "hello", True)
    assert sent[0][0].endswith("/audio/speech") and sent[1][0].endswith("/botT/sendVoice")
    assert b"OggS" in sent[1][1] and b"42" in sent[1][1]


def test_termux_boot_script_and_task_notification(monkeypatch, tmp_path):
    from hirox import termux
    from hirox.scheduler import run_task

    calls = []
    monkeypatch.setattr(termux, "_run", lambda *a: calls.append(a) or True)
    run_task({"id": "1", "name": "brief"}, lambda _t: "result")
    assert calls[0][0] == "termux-notification" and "brief done" in calls[0][2]

    path = termux.install_boot_script()
    body = path.read_text()
    assert "termux-wake-lock" in body and "-m hirox start" in body
    assert path.stat().st_mode & 0o777 == 0o700


def _ogg(seconds: float) -> bytes:
    granule = int(seconds * 48000).to_bytes(8, "little")
    return b"OggS\x00\x00" + bytes(8) + b"pad" * 10 + b"OggS\x00\x04" + granule + b"tail"


class _FakeResp:
    def __init__(self, body: bytes = b"{}"):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False

    def read(self, *_a):
        return self.body

    def close(self):
        pass


def _tts_on(monkeypatch, audio: bytes = b"OggS-audio"):
    monkeypatch.setattr("hirox.config.load_config", lambda *a: _cfg(tts_model="tts-1"))
    monkeypatch.setattr("hirox.voice.synthesize", lambda cfg, text: audio)


def test_ogg_duration_and_waveform():
    from hirox.voice import ogg_duration_seconds, waveform_b64
    import base64

    assert ogg_duration_seconds(_ogg(2.5)) == 2.5
    assert ogg_duration_seconds(b"not ogg") == 1.0
    assert len(base64.b64decode(waveform_b64(_ogg(1)))) == 256


def test_voice_reply_audio_skips_errors_and_unconfigured(monkeypatch):
    from hirox.gateway import WebhookGateway

    gw = WebhookGateway("webhook")
    monkeypatch.setattr("hirox.config.load_config", lambda *a: _cfg())
    assert gw.voice_reply_audio("hi", True) is None
    _tts_on(monkeypatch)
    assert gw.voice_reply_audio("Error: boom", True) is None
    assert gw.voice_reply_audio("hi", False) is None
    assert gw.voice_reply_audio("hi", True) == b"OggS-audio"


def test_discord_sends_native_voice_message(monkeypatch):
    import json as _json

    import hirox.gateway as g

    sent = []
    monkeypatch.setattr(g.urllib.request, "urlopen", lambda req, timeout=0: sent.append(req) or _FakeResp(b'{"id":"1"}'))
    gw = g.DiscordGateway("discord", {"token": "T"})
    gw.send_voice_message("55", _ogg(3))
    req = sent[0]
    assert req.full_url.endswith("/channels/55/messages")
    body = req.data
    start = body.index(b'{"flags"')
    payload = _json.loads(body[start : body.index(b"\r\n", start)])
    assert payload["flags"] == g.DISCORD_VOICE_MESSAGE_FLAG
    assert payload["attachments"][0]["duration_secs"] == 3.0
    assert b'name="files[0]"; filename="voice-message.ogg"' in body


def test_discord_attachments_reject_untrusted_hosts(monkeypatch):
    import hirox.gateway as g

    fetched = []
    monkeypatch.setattr(g.urllib.request, "urlopen", lambda req, timeout=0: fetched.append(req) or _FakeResp(b"OggS"))
    gw = g.DiscordGateway("discord", {"token": "T"})
    atts, notes = gw._collect_attachments(
        {
            "attachments": [
                {"filename": "v.ogg", "url": "https://cdn.discordapp.com/a/v.ogg", "content_type": "audio/ogg", "size": 4},
                {"filename": "x.ogg", "url": "http://169.254.169.254/x", "content_type": "audio/ogg"},
            ]
        }
    )
    assert [a["name"] for a in atts] == ["v.ogg"] and atts[0]["mime"] == "audio/ogg"
    assert len(fetched) == 1 and "untrusted" in notes[0]


def test_matrix_voice_in_voice_out_and_ignores_self(monkeypatch):
    import json as _json

    import hirox.gateway as g

    _tts_on(monkeypatch, _ogg(2))
    calls = []

    def fake_urlopen(req, timeout=0):
        calls.append(req)
        if "/media/v3/upload" in req.full_url:
            return _FakeResp(b'{"content_uri":"mxc://hs/reply"}')
        if "/media/download/" in req.full_url:
            return _FakeResp(b"OggS-in")
        return _FakeResp(b"{}")

    monkeypatch.setattr(g.urllib.request, "urlopen", fake_urlopen)
    seen = []
    gw = g.MatrixGateway(
        "matrix",
        {"require_pairing": False},
        message_handler=lambda gwn, s, t, attachments=None: seen.append((t, attachments)) or "hello",
    )
    gw._user_id = "@bot:hs"
    voice_ev = {"sender": "@u:hs", "content": {"msgtype": "m.audio", "body": "v.ogg", "url": "mxc://hs/abc", "info": {"mimetype": "audio/ogg"}}}
    gw._handle_event("https://hs", "T", "!r:hs", {"sender": "@bot:hs", "content": {"msgtype": "m.text", "body": "x"}})
    assert not calls
    gw._handle_event("https://hs", "T", "!r:hs", voice_ev)
    assert seen[0][1][0]["data"] == b"OggS-in"
    urls = [c.full_url for c in calls]
    assert "/media/download/hs/abc" in urls[0] and "/media/v3/upload" in urls[2]
    voice_msg = _json.loads(calls[3].data)
    assert voice_msg["msgtype"] == "m.audio" and voice_msg["url"] == "mxc://hs/reply"
    assert voice_msg["info"]["duration"] == 2000 and "org.matrix.msc3245.voice" in voice_msg


def test_matrix_rejects_bad_mxc():
    from hirox.gateway import MatrixGateway

    with pytest.raises(ValueError):
        MatrixGateway("matrix")._download_media("https://hs", "T", "mxc://hs/../x/y", 10)


def test_signal_voice_note_roundtrip(monkeypatch, tmp_path):
    import hirox.gateways_extra as ge

    _tts_on(monkeypatch)
    att_dir = tmp_path / "att"
    att_dir.mkdir()
    (att_dir / "a1").write_bytes(b"OggS-in")
    runs = []

    class _Res:
        returncode = 0
        stderr = ""

    def fake_run(cmd, **_kw):
        if "-a" in cmd:
            runs.append(("voice", open(cmd[cmd.index("-a") + 1], "rb").read()))
        else:
            runs.append(("text", cmd[-2]))
        return _Res()

    monkeypatch.setattr(ge.subprocess, "run", fake_run)
    seen = []
    gw = ge.SignalGateway(
        "signal",
        {"require_pairing": False, "attachments_dir": str(att_dir)},
        message_handler=lambda gwn, s, t, attachments=None: seen.append(attachments) or "hi back",
    )
    gw._handle_envelope(
        {"source": "+1", "dataMessage": {"attachments": [{"id": "a1", "contentType": "audio/aac", "voiceNote": True}, {"id": "../etc"}]}}
    )
    assert seen[0][0]["data"] == b"OggS-in" and len(seen[0]) == 1
    assert runs == [("text", "hi back"), ("voice", b"OggS-audio")]


def test_webhook_returns_voice_reply_for_audio(monkeypatch):
    import base64
    import json as _json
    import urllib.request

    from hirox.gateway import WebhookGateway

    _tts_on(monkeypatch)
    gw = WebhookGateway("webhook", {"enabled": True, "port": 0, "host": "127.0.0.1"}, message_handler=lambda *a, **k: "ok")
    gw.start()
    try:
        def post(payload):
            req = urllib.request.Request(
                f"http://127.0.0.1:{gw.port}/chat",
                data=_json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                return _json.loads(resp.read())

        voice = {"name": "v.ogg", "mime": "audio/ogg", "data_base64": base64.b64encode(b"OggS").decode()}
        out = post({"message": "", "attachments": [voice]})
        assert base64.b64decode(out["voice_reply"]["data_base64"]) == b"OggS-audio"
        assert "voice_reply" not in post({"message": "hi"})
    finally:
        gw.stop()
