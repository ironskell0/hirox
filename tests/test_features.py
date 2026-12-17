"""Tests for streaming, scheduler, MCP, recall, sub-agents, attachments, usage budgets and sender roles."""

from __future__ import annotations

import base64
import copy
import json
import sys
from datetime import datetime
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HIROX_HOME", str(tmp_path))
    monkeypatch.setenv("HIROX_CONFIG", str(tmp_path / "config.json"))
    yield tmp_path


def _cfg():
    from hirox.config import DEFAULT_CONFIG

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["providers"]["openai"]["api_key"] = "test-key"
    return cfg


# ---------------------------------------------------------------- streaming


class _LinesResp:
    def __init__(self, lines: list[str]) -> None:
        self._lines = [ln.encode("utf-8") for ln in lines]

    def __iter__(self):
        return iter(self._lines)

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


def test_streaming_text_and_tool_call_deltas(monkeypatch) -> None:
    import hirox.providers as prov

    chunks = [
        {"choices": [{"delta": {"content": "Mer"}}]},
        {"choices": [{"delta": {"content": "haba"}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "list_dir", "arguments": '{"pa'}}]}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": 'th": "."}'}}]}}]},
        {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}},
    ]
    lines = [f"data: {json.dumps(c)}" for c in chunks] + ["", "data: [DONE]"]
    seen_body: dict = {}

    def _fake_urlopen(req, timeout=60):
        seen_body.update(json.loads(req.data.decode()))
        return _LinesResp(lines)

    monkeypatch.setattr(prov.urllib.request, "urlopen", _fake_urlopen)
    deltas: list[str] = []
    msg = prov.chat_completion_with_tools(
        provider_cfg={"base_url": "https://x.test/v1", "requires_key": False},
        model="m",
        messages=[{"role": "user", "content": "hi"}],
        on_delta=deltas.append,
    )
    assert seen_body["stream"] is True
    assert deltas == ["Mer", "haba"]
    assert msg["content"] == "Merhaba"
    assert msg["tool_calls"][0]["function"] == {"name": "list_dir", "arguments": '{"path": "."}'}
    assert msg["_usage"]["total_tokens"] == 10


def test_streaming_falls_back_when_server_returns_plain_json(monkeypatch) -> None:
    import hirox.providers as prov

    body = json.dumps({"choices": [{"message": {"role": "assistant", "content": "plain"}}]})
    monkeypatch.setattr(prov.urllib.request, "urlopen", lambda req, timeout=60: _LinesResp([body]))
    msg = prov.chat_completion_with_tools(
        provider_cfg={"base_url": "https://x.test/v1", "requires_key": False},
        model="m",
        messages=[{"role": "user", "content": "hi"}],
        on_delta=lambda _d: None,
    )
    assert msg["content"] == "plain"


# ---------------------------------------------------------------- scheduler


def test_cron_parsing_and_matching() -> None:
    from hirox.scheduler import CronSpec

    spec = CronSpec("30 9 * * 1-5")
    assert spec.matches(datetime(2026, 12, 14, 9, 30))  # Monday
    assert not spec.matches(datetime(2026, 12, 13, 9, 30))  # Sunday
    assert not spec.matches(datetime(2026, 12, 14, 9, 31))
    assert CronSpec("*/15 * * * *").matches(datetime(2026, 1, 1, 0, 45))
    assert CronSpec("@daily").matches(datetime(2026, 1, 1, 0, 0))
    assert CronSpec("0 0 * * 7").matches(datetime(2026, 12, 13, 0, 0))  # 7 == Sunday
    for bad in ("* * * *", "61 * * * *", "* * * * 9", "*/0 * * * *"):
        with pytest.raises(ValueError):
            CronSpec(bad)


def test_scheduler_fires_once_per_minute_and_delivers(monkeypatch) -> None:
    import hirox.runtime as rt_mod
    from hirox.scheduler import Scheduler, add_task, load_tasks, run_task

    task = add_task("0 9 * * *", "Günün özetini hazırla", gateway="telegram", target="42")
    sched = Scheduler(runner=lambda t: "ok")
    now = datetime(2026, 12, 17, 9, 0, 5)
    assert [t["id"] for t in sched.due_tasks(now)] == [task["id"]]
    assert sched.due_tasks(now.replace(second=40)) == []  # same minute: no double fire
    assert sched.due_tasks(datetime(2026, 12, 17, 9, 1)) == []

    sent: list[tuple] = []
    monkeypatch.setattr(rt_mod, "chat_completion_with_tools", lambda **_kw: {"content": "Özet: her şey yolunda"})
    monkeypatch.setattr(rt_mod, "send_via_gateway", lambda gw, tgt, text, config=None: sent.append((gw, tgt, text)) or "Sent")
    rt = rt_mod.HiroxRuntime(config=_cfg())
    out = run_task(task, rt.run_scheduled_task)
    assert out == "Özet: her şey yolunda"
    assert sent == [("telegram", "42", "Özet: her şey yolunda")]
    assert load_tasks()[0]["last_status"] == "ok"


def test_schedule_task_tool_requires_permission() -> None:
    from hirox.scheduler import load_tasks
    from hirox.tools import execute_tool

    args = {"action": "add", "cron": "0 8 * * *", "prompt": "hava durumu", "gateway": "telegram"}
    assert "Permission denied" in execute_tool("schedule_task", args, "read_only")
    assert "Permission denied by user" in execute_tool("schedule_task", args, "ask", confirm_fn=lambda _d: False)
    out = execute_tool("schedule_task", args, "ask", confirm_fn=lambda _d: True)
    assert "Scheduled task" in out
    assert len(load_tasks()) == 1
    assert "0 8 * * *" in execute_tool("schedule_task", {"action": "list"}, "read_only")


# ---------------------------------------------------------------- usage & budget


def test_usage_recording_and_budget_blocks_agent_loop(monkeypatch) -> None:
    from hirox.agent_loop import run_agent_loop
    from hirox.usage import check_budget, get_daily_totals, record_usage

    cfg = _cfg()
    cfg["agent"]["budget"] = {"daily_token_limit": 100, "warn_ratio": 0.5}
    cfg["pricing"] = {"m": {"input_per_mtok": 1.0, "output_per_mtok": 2.0}}
    record_usage("p", "m", 40, 20, config=cfg)
    totals = get_daily_totals()
    assert totals["total_tokens"] == 60 and totals["requests"] == 1
    assert totals["cost_usd"] == pytest.approx((40 * 1 + 20 * 2) / 1e6)
    assert check_budget(cfg)[0] == "warn"
    record_usage("p", "m", 40, 0, config=cfg)
    state, msg = check_budget(cfg)
    assert state == "block" and "budget" in msg.lower()

    calls = {"n": 0}

    def _llm(**_kw):
        calls["n"] += 1
        return {"content": "should not be called"}

    out = run_agent_loop(
        llm_fn=_llm, provider_cfg={}, provider_id="p", model="m",
        messages=[{"role": "user", "content": "hi"}], permission_mode="read_only", tools=[], config=cfg,
    )
    assert out.startswith("Error: Daily budget exhausted")
    assert calls["n"] == 0


# ---------------------------------------------------------------- recall


def test_recall_index_search_and_scope() -> None:
    from hirox.recall import search
    from hirox.sessions import create_session, save_session

    s1 = create_session("cli", "openai", "m")
    s1["title"] = "Postgres tuning"
    s1["messages"] = [
        {"role": "user", "content": "Postgres shared_buffers ne olmalı? api_key=sk-abcdefghijklmnopqrstuv"},
        {"role": "assistant", "content": "RAM'in yaklaşık %25'i önerilir."},
    ]
    save_session(s1)
    s2 = create_session("telegram", "openai", "m")
    s2["id"] = "gw-telegram-abc"
    s2["messages"] = [{"role": "user", "content": "Kubernetes ingress ayarı"}]
    save_session(s2)

    hits = search("shared_buffers")
    assert hits and hits[0]["session_id"] == s1["id"]
    assert all("sk-abcdefghijklmnop" not in h["snippet"] for h in search("api_key"))
    assert search("Kubernetes", session_id=s1["id"]) == []
    assert search("Kubernetes", session_id="gw-telegram-abc")


def test_memory_search_tool_is_scoped_for_gateway_users() -> None:
    from hirox.sessions import create_session, save_session
    from hirox.tools import execute_tool

    s = create_session("cli", "openai", "m")
    s["messages"] = [{"role": "user", "content": "gizli proje kod adı zeplin"}]
    save_session(s)
    assert "zeplin" in execute_tool("memory_search", {"query": "zeplin"}, "read_only")
    scoped = execute_tool(
        "memory_search", {"query": "zeplin"}, "read_only",
        tool_context={"gateway": "telegram", "sender": "x", "session_id": "gw-telegram-other"},
    )
    assert "zeplin" not in scoped


# ---------------------------------------------------------------- sub-agents


def test_spawn_subagent_runs_fresh_context(monkeypatch) -> None:
    import hirox.providers as prov
    from hirox.config import save_config
    from hirox.tools import execute_tool

    save_config(_cfg())
    seen: list[list[dict]] = []

    def _llm(**kw):
        seen.append(kw["messages"])
        names = {t["function"]["name"] for t in kw["tools"]}
        assert "spawn_subagent" not in names and "gateway_send" not in names
        if len(seen) == 1:
            return {"content": "", "tool_calls": [{"id": "t1", "function": {"name": "list_dir", "arguments": {"path": "."}}}]}
        return {"content": "3 dosya bulundu."}

    monkeypatch.setattr(prov, "chat_completion_with_tools", _llm)
    out = execute_tool("spawn_subagent", {"task": "Dizini listele", "context": "proje kökü"}, "read_only")
    assert out == "[sub-agent result]\n3 dosya bulundu."
    first = seen[0]
    assert first[0]["role"] == "system" and "sub-agent" in first[0]["content"]
    assert "Dizini listele" in first[1]["content"] and "proje kökü" in first[1]["content"]


def test_subagent_cannot_nest() -> None:
    from hirox import agent_loop

    agent_loop._SUBAGENT_DEPTH.value = 1
    try:
        assert "nested" in agent_loop.run_subagent("x")
    finally:
        agent_loop._SUBAGENT_DEPTH.value = 0


# ---------------------------------------------------------------- MCP


def test_mcp_tools_listed_called_and_permission_gated() -> None:
    from hirox.config import save_config
    from hirox.mcp_client import get_manager
    from hirox.tools import execute_tool, get_tool_schemas

    cfg = _cfg()
    server = str(Path(__file__).with_name("fake_mcp_server.py"))
    cfg["mcp_servers"] = {"fake": {"command": sys.executable, "args": [server]}}
    save_config(cfg)
    try:
        names = {s["function"]["name"] for s in get_tool_schemas(cfg)}
        assert {"mcp__fake__echo", "mcp__fake__add"} <= names
        assert "Permission denied" in execute_tool("mcp__fake__echo", {"text": "hi"}, "read_only")
        out = execute_tool("mcp__fake__add", {"a": 2, "b": 3}, "full_access")
        assert "<untrusted_content" in out and "5" in out
        assert "echo: merhaba" in execute_tool("mcp__fake__echo", {"text": "merhaba"}, "ask", confirm_fn=lambda _d: True)
    finally:
        get_manager().close_all()


def test_mcp_read_only_safe_server_allowed_in_read_only() -> None:
    from hirox.config import save_config
    from hirox.mcp_client import get_manager
    from hirox.tools import execute_tool, get_tool_schemas

    cfg = _cfg()
    server = str(Path(__file__).with_name("fake_mcp_server.py"))
    cfg["mcp_servers"] = {"docs": {"command": [sys.executable, server], "read_only_safe": True, "allowed_tools": ["echo"]}}
    save_config(cfg)
    try:
        names = {s["function"]["name"] for s in get_tool_schemas(cfg)}
        assert "mcp__docs__echo" in names and "mcp__docs__add" not in names
        assert "echo: ok" in execute_tool("mcp__docs__echo", {"text": "ok"}, "read_only")
    finally:
        get_manager().close_all()


# ---------------------------------------------------------------- attachments


def test_build_user_content_image_text_and_voice() -> None:
    from hirox.attachments import build_user_content, make_attachment

    png = b"\x89PNG\r\n\x1a\nfake"
    content = build_user_content(
        "Bu ne?",
        [make_attachment("a.png", png), make_attachment("notes.txt", b"satir 1"), make_attachment("v.ogg", b"OggS", "audio/ogg")],
    )
    assert isinstance(content, list)
    assert "Bu ne?" in content[0]["text"]
    assert '<untrusted_content source="file:notes.txt">' in content[0]["text"]
    assert "transcription_model" in content[0]["text"]
    assert content[1]["image_url"]["url"] == "data:image/png;base64," + base64.b64encode(png).decode()
    assert build_user_content("sadece metin", None) == "sadece metin"
    with pytest.raises(ValueError):
        make_attachment("big.bin", b"0" * (10 * 1024 * 1024 + 1))


def test_runtime_passes_attachments_to_llm(monkeypatch) -> None:
    import hirox.runtime as rt_mod

    captured: dict = {}

    def _llm(**kw):
        captured["user"] = kw["messages"][-1]["content"]
        return {"content": "Bir kedi görüyorum."}

    monkeypatch.setattr(rt_mod, "chat_completion_with_tools", _llm)
    rt = rt_mod.HiroxRuntime(config=_cfg())
    atts = [{"name": "cat.jpg", "mime": "image/jpeg", "data": b"jpgdata"}]
    out = rt.handle_gateway_message("webhook", "u1", "Fotoğrafta ne var?", attachments=atts)
    assert out == "Bir kedi görüyorum."
    assert isinstance(captured["user"], list) and captured["user"][1]["type"] == "image_url"


def test_webhook_attachment_decoding() -> None:
    from hirox.attachments import decode_webhook_attachments

    atts = decode_webhook_attachments([{"name": "x.txt", "data_base64": base64.b64encode(b"hello").decode()}])
    assert atts[0]["data"] == b"hello" and atts[0]["mime"] == "text/plain"
    with pytest.raises(ValueError):
        decode_webhook_attachments([{"name": "x", "data_base64": "!!!notbase64"}])


# ---------------------------------------------------------------- roles & per-sender sessions


def test_sender_roles_resolution() -> None:
    from hirox.runtime import HiroxRuntime

    cfg = _cfg()
    tg = cfg["gateways"]["telegram"]
    tg["permission_mode"] = "full_access"  # gateway-wide full_access is clamped
    tg["sender_roles"] = {"owner": "full_access", "friend": "ask", "weird": "root"}
    rt = HiroxRuntime(config=cfg)
    assert rt.resolve_sender_permission("telegram", "stranger") == "read_only"
    assert rt.resolve_sender_permission("telegram", "owner") == "full_access"
    assert rt.resolve_sender_permission("telegram", "friend") == "ask"
    assert rt.resolve_sender_permission("telegram", "weird") == "read_only"


def test_per_sender_history_is_isolated_and_persisted(monkeypatch) -> None:
    import hirox.runtime as rt_mod

    seen: list[list[dict]] = []

    def _llm(**kw):
        seen.append(list(kw["messages"]))
        return {"content": f"cevap {len(seen)}"}

    monkeypatch.setattr(rt_mod, "chat_completion_with_tools", _llm)
    rt = rt_mod.HiroxRuntime(config=_cfg())
    rt.handle_gateway_message("webhook", "alice", "Benim adım Alice")
    rt.handle_gateway_message("webhook", "bob", "Ben Bob")
    rt2 = rt_mod.HiroxRuntime(config=_cfg())  # new process: history reloaded from disk
    rt2.handle_gateway_message("webhook", "alice", "Adım neydi?")

    alice_second = seen[2]
    joined = json.dumps(alice_second, ensure_ascii=False)
    assert "Benim adım Alice" in joined and "cevap 1" in joined
    assert "Ben Bob" not in joined
    assert len(seen[1]) == 2  # bob: system + user only


def test_roles_cli(tmp_path: Path) -> None:
    from click.testing import CliRunner

    from hirox.cli import main
    from hirox.config import load_config

    runner = CliRunner()
    res = runner.invoke(main, ["roles", "set", "telegram", "123", "ask"])
    assert res.exit_code == 0, res.output
    assert load_config()["gateways"]["telegram"]["sender_roles"] == {"123": "ask"}
    assert "123: ask" in runner.invoke(main, ["roles", "list"]).output
    assert runner.invoke(main, ["roles", "remove", "telegram", "123"]).exit_code == 0
    assert runner.invoke(main, ["roles", "set", "nope", "1", "ask"]).exit_code != 0


# ---------------------------------------------------------------- skills


def test_skill_install_list_load_and_prompt(tmp_path: Path) -> None:
    from hirox.memory import build_system_prompt
    from hirox.skills import install_skill, list_skills, remove_skill
    from hirox.tools import execute_tool

    src = tmp_path / "src-skill"
    src.mkdir()
    (src / "SKILL.md").write_text(
        "---\nname: pdf-report\ndescription: Build PDF reports\n---\nAlways add a cover page.\n", encoding="utf-8"
    )
    (src / "template.txt").write_text("tpl", encoding="utf-8")
    info = install_skill(str(src))
    assert info["name"] == "pdf-report"
    assert [s["name"] for s in list_skills()] == ["pdf-report"]
    with pytest.raises(ValueError):
        install_skill(str(src))
    assert "pdf-report: Build PDF reports" in build_system_prompt(None, "cli", "openai", "m")
    out = execute_tool("load_skill", {"name": "pdf-report"}, "read_only")
    assert "Always add a cover page." in out and "template.txt" in out
    assert "Error" in execute_tool("load_skill", {"name": "../etc"}, "read_only")
    assert remove_skill("pdf-report") and list_skills() == []

    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "SKILL.md").write_text("no frontmatter", encoding="utf-8")
    with pytest.raises(ValueError):
        install_skill(str(bad))


def test_custom_system_prompt_keeps_security_rules() -> None:
    from hirox.memory import build_system_prompt

    sp = build_system_prompt("Sen korsan gibi konuşan bir asistansın.", "telegram", "openai", "m", permission_mode="read_only")
    assert "korsan" in sp and "Operator Instructions" in sp
    assert "Untrusted Content" in sp and "No exfiltration" in sp
    assert sp.index("Security, Prompt Injection") < sp.index("korsan")
