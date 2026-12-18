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
