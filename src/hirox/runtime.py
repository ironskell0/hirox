"""Core runtime lifecycle for Hirox."""

from __future__ import annotations

import hashlib
import signal
import threading
import time
from typing import Any

from hirox import termux
from hirox.agent_loop import run_agent_loop
from hirox.attachments import build_user_content
from hirox.compaction import compact
from hirox.config import load_config
from hirox.gateway import GatewayRegistry, GatewayStatus, WebhookGateway, build_registry_from_config
from hirox.memory import build_system_prompt
from hirox.providers import chat_completion_with_tools
from hirox.scheduler import Scheduler
from hirox.security import log_security_event, wrap_untrusted_content
from hirox.sessions import create_session, load_session, save_session
from hirox.tools import OUTBOUND_TOOLS, PERMISSION_MODES, get_tool_schemas, send_via_gateway

MAX_GATEWAY_TOOL_ITERATIONS = 12
MAX_GATEWAY_TURN_SECONDS = 180.0
MAX_CONCURRENT_GATEWAY_REQUESTS = 4
DEFAULT_GATEWAY_HISTORY_MESSAGES = 20


def gateway_session_id(gateway_name: str, sender: str) -> str:
    """Stable per-(gateway, sender) session id; the sender id itself is hashed, not stored in the name."""
    digest = hashlib.sha256(f"{gateway_name}:{sender}".encode("utf-8")).hexdigest()[:12]
    return f"gw-{gateway_name}-{digest}"


class HiroxRuntime:
    """Coordinates Hirox agent startup, gateways, and shutdown."""

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = config if config is not None else load_config()
        self._started_at = time.monotonic()
        self._clients: dict[str, dict[str, Any]] = {}
        self.registry: GatewayRegistry = build_registry_from_config(
            self.config,
            message_handler=self.handle_gateway_message,
        )
        wh = self.registry.gateways.get("webhook")
        if isinstance(wh, WebhookGateway):
            wh.health_provider = self.get_health_snapshot
            wh.client_tracker = self._clients
        self._running = False
        self._wake_locked = False
        self._concurrency_sem = threading.Semaphore(MAX_CONCURRENT_GATEWAY_REQUESTS)
        self._history_locks: dict[str, threading.Lock] = {}
        self._history_locks_guard = threading.Lock()
        self.scheduler = Scheduler(runner=self.run_scheduled_task)

    def get_health_snapshot(self) -> dict[str, Any]:
        """Return live health, gateway statuses, and connected chat clients."""
        now = time.time()
        stale = [cid for cid, info in self._clients.items() if now - float(info.get("last_seen", 0)) > 20.0]
        for cid in stale:
            self._clients.pop(cid, None)
        ag = self.config.get("agent", {})
        wh = self.registry.gateways.get("webhook")
        reqs = wh.requests_handled if isinstance(wh, WebhookGateway) else 0
        return {
            "status": "ok" if self._running else "stopped",
            "uptime_seconds": round(time.monotonic() - self._started_at, 1),
            "provider": str(ag.get("provider", "openai")),
            "model": str(ag.get("model", "gpt-4o-mini")),
            "active_clients": len(self._clients),
            "clients": list(self._clients.values()),
            "requests_handled": reqs,
            "gateways": [
                {
                    "name": st.name,
                    "type": st.gateway_type,
                    "enabled": st.enabled,
                    "running": st.running,
                    "detail": st.detail,
                }
                for st in self.registry.statuses()
            ],
        }

    def resolve_sender_permission(self, gateway_name: str, sender: str) -> str:
        """Per-sender role (gateways.<name>.sender_roles) overrides the gateway default permission_mode.

        Gateway-wide full_access is always clamped to read_only for non-CLI gateways; full_access is only
        possible for a sender explicitly listed in sender_roles (e.g. the owner).
        """
        gw_cfg = self.config.get("gateways", {}).get(gateway_name, {}) or {}
        roles = gw_cfg.get("sender_roles") or {}
        role = roles.get(str(sender)) if isinstance(roles, dict) else None
        if role is not None:
            role = str(role)
            if role in PERMISSION_MODES:
                if role == "full_access" and gateway_name != "cli":
                    log_security_event(
                        "sender_full_access",
                        f"Sender granted full_access via sender_roles on '{gateway_name}'",
                        gateway=gateway_name,
                        severity="warn",
                    )
                return role
            log_security_event(
                "invalid_sender_role",
                f"Invalid role '{role}' for sender on '{gateway_name}', using read_only",
                gateway=gateway_name,
                severity="warn",
            )
            return "read_only"
        gw_perm = str(gw_cfg.get("permission_mode", "read_only"))
        if gw_perm not in PERMISSION_MODES or (gateway_name != "cli" and gw_perm == "full_access"):
            log_security_event(
                "gateway_permission_clamped",
                f"Clamped gateway '{gateway_name}' permission_mode '{gw_perm}' to 'read_only'",
                gateway=gateway_name,
                severity="warn",
            )
            gw_perm = "read_only"
        return gw_perm

    def _history_lock(self, sid: str) -> threading.Lock:
        with self._history_locks_guard:
            return self._history_locks.setdefault(sid, threading.Lock())

    def _load_history(self, sid: str, gateway_name: str, provider_id: str, model: str) -> dict[str, Any]:
        try:
            return load_session(sid)
        except (OSError, ValueError):
            sess = create_session(gateway=gateway_name, provider=provider_id, model=model)
            sess["id"] = sid
            sess["title"] = f"{gateway_name} conversation"
            return sess

    def handle_gateway_message(
        self,
        gateway_name: str,
        sender: str,
        text: str,
        attachments: list[dict[str, Any]] | None = None,
    ) -> str:
        """Route an incoming gateway message through the Hirox AI agent with resource & permission guards."""
        if not self._concurrency_sem.acquire(timeout=5.0):
            log_security_event(
                "concurrency_limit_reached",
                f"Rejected message from {sender}: too many concurrent requests",
                gateway=gateway_name,
                severity="warn",
            )
            return "Error: server busy, please retry shortly."
        try:
            ag = self.config.get("agent", {})
            provider_id = str(ag.get("provider", "openai"))
            model = str(ag.get("model", "gpt-4o-mini"))
            language = str(ag.get("language", "en"))
            provider_cfg = self.config.get("providers", {}).get(provider_id)
            if not provider_cfg:
                return f"Error: unknown provider '{provider_id}'."

            gw_perm = self.resolve_sender_permission(gateway_name, sender)
            rt_cfg = self.config.get("runtime", {}) or {}
            keep_history = bool(rt_cfg.get("gateway_history", True))
            max_hist = max(0, int(rt_cfg.get("gateway_history_messages", DEFAULT_GATEWAY_HISTORY_MESSAGES)))
            sid = gateway_session_id(gateway_name, sender)

            sys_prompt = build_system_prompt(
                base_prompt=str(ag.get("system_prompt", "")),
                gateway=gateway_name,
                provider_id=provider_id,
                model=model,
                permission_mode=gw_perm,
                language=language,
            )
            safe_user_msg = wrap_untrusted_content(f"gateway:{gateway_name}:{sender}", text)
            user_content = build_user_content(safe_user_msg, attachments, config=self.config, provider_cfg=provider_cfg)

            with self._history_lock(sid):
                session = self._load_history(sid, gateway_name, provider_id, model) if keep_history else None
                history = [
                    m
                    for m in ((session or {}).get("messages") or [])
                    if isinstance(m, dict) and m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str)
                ]
                if not max_hist:
                    history = []
                elif session is not None and bool(ag.get("summarize_history", True)):
                    turns = sum(m["role"] == "user" for m in history)
                    pending = turns - int(session.get("summarized_turns") or 0)
                    history = compact(
                        history,
                        session,
                        needed=pending * 2 > max_hist,
                        keep_turns=max_hist // 4,
                        config=self.config,
                        provider_id=provider_id,
                        provider_cfg=provider_cfg,
                        model=model,
                    )
                    if not session.get("summary"):
                        history = history[-max_hist:]
                else:
                    history = history[-max_hist:]
                messages: list[dict[str, Any]] = [{"role": "system", "content": sys_prompt}]
                messages.extend(
                    {
                        "role": m["role"],
                        "content": wrap_untrusted_content(f"gateway:{gateway_name}:{sender}", m["content"])
                        if m["role"] == "user"
                        else m["content"],
                    }
                    for m in history
                )
                messages.append({"role": "user", "content": user_content})

                reply = run_agent_loop(
                    llm_fn=lambda **kw: chat_completion_with_tools(**kw),
                    provider_cfg=provider_cfg,
                    provider_id=provider_id,
                    model=model,
                    messages=messages,
                    permission_mode=gw_perm,
                    tools=get_tool_schemas(self.config),
                    config=self.config,
                    confirm_fn=None,
                    tool_context={"gateway": gateway_name, "sender": sender, "session_id": sid},
                    max_iterations=MAX_GATEWAY_TOOL_ITERATIONS,
                    max_seconds=MAX_GATEWAY_TURN_SECONDS,
                    gateway=gateway_name,
                )

                if session is not None and not reply.startswith("Error:"):
                    note = f" [+{len(attachments)} attachment(s)]" if attachments else ""
                    full = [m for m in session.get("messages") or [] if isinstance(m, dict)] + [
                        {"role": "user", "content": text + note},
                        {"role": "assistant", "content": reply},
                    ]
                    cut = max(0, len(full) - max(max_hist, 2) * 3)
                    if session.get("summarized_turns"):
                        dropped = sum(m.get("role") == "user" for m in full[:cut])
                        session["summarized_turns"] = max(0, int(session["summarized_turns"]) - dropped)
                    session["messages"] = full[cut:]
                    try:
                        save_session(session)
                    except OSError:
                        pass
                return reply
        finally:
            self._concurrency_sem.release()

    def run_scheduled_task(self, task: dict[str, Any]) -> str:
        """Run a scheduled prompt unattended (read_only tools) and deliver the result to its gateway."""
        ag = self.config.get("agent", {})
        provider_id = str(ag.get("provider", "openai"))
        model = str(ag.get("model", "gpt-4o-mini"))
        provider_cfg = self.config.get("providers", {}).get(provider_id)
        if not provider_cfg:
            raise RuntimeError(f"unknown provider '{provider_id}'")
        gateway_name = str(task.get("gateway") or "")
        sys_prompt = build_system_prompt(
            base_prompt=str(ag.get("system_prompt", "")),
            gateway=f"scheduler->{gateway_name or 'log'}",
            provider_id=provider_id,
            model=model,
            permission_mode="read_only",
            language=str(ag.get("language", "en")),
        )
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": sys_prompt},
            {
                "role": "user",
                "content": (
                    f"Scheduled task '{task.get('name', '')}' fired at {time.strftime('%Y-%m-%d %H:%M')}. "
                    f"Do the following and reply with the message to deliver to the user:\n{task.get('prompt', '')}"
                ),
            },
        ]
        tools = [
            s
            for s in get_tool_schemas(self.config)
            if (s.get("function") or {}).get("name") not in OUTBOUND_TOOLS + ("spawn_subagent",)
        ]
        reply = run_agent_loop(
            llm_fn=lambda **kw: chat_completion_with_tools(**kw),
            provider_cfg=provider_cfg,
            provider_id=provider_id,
            model=model,
            messages=messages,
            permission_mode="read_only",
            tools=tools,
            config=self.config,
            tool_context={"gateway": "scheduler"},
            max_iterations=MAX_GATEWAY_TOOL_ITERATIONS,
            max_seconds=MAX_GATEWAY_TURN_SECONDS,
            gateway="scheduler",
        )
        if gateway_name and reply.strip():
            sent = send_via_gateway(gateway_name, str(task.get("target", "")), reply, config=self.config)
            if sent.startswith("Error"):
                raise RuntimeError(sent)
        return reply

    def start(self, gateways: list[str] | None = None) -> list[GatewayStatus]:
        """Start enabled (or explicitly requested) gateways."""
        self._running = True
        self._started_at = time.monotonic()
        if bool((self.config.get("runtime", {}) or {}).get("termux_wake_lock", True)):
            self._wake_locked = termux.wake_lock()
        if gateways is None:
            wh = self.registry.gateways.get("webhook")
            if wh is not None and not wh.enabled:
                wh.enabled = True
        if bool((self.config.get("runtime", {}) or {}).get("scheduler_enabled", True)):
            self.scheduler.start()
        return self.registry.start_all(only=gateways)

    def stop(self) -> None:
        """Stop all running gateways and the scheduler."""
        self.scheduler.stop()
        self.registry.stop_all()
        if self._wake_locked:
            termux.wake_unlock()
            self._wake_locked = False
        self._running = False

    def run_forever(self, gateways: list[str] | None = None, poll_interval: float = 0.5) -> None:
        """Start runtime, continuously report health/connections, and block until interrupted."""
        self.start(gateways=gateways)

        def _handle_signal(_signum: int, _frame: Any) -> None:
            self._running = False

        prev_int = signal.signal(signal.SIGINT, _handle_signal)
        prev_term = signal.signal(signal.SIGTERM, _handle_signal)
        last_report = 0.0
        try:
            while self._running:
                now = time.monotonic()
                if now - last_report >= 2.0:
                    last_report = now
                    snap = self.get_health_snapshot()
                    active_gws = [g["name"] for g in snap["gateways"] if g["running"]]
                    print(
                        f"[health] status={snap['status']} uptime={snap['uptime_seconds']}s "
                        f"gateways={','.join(active_gws) or 'none'} "
                        f"clients={snap['active_clients']} reqs={snap['requests_handled']} "
                        f"model={snap['provider']}/{snap['model']}",
                        flush=True,
                    )
                time.sleep(poll_interval)
        finally:
            self.stop()
            signal.signal(signal.SIGINT, prev_int)
            signal.signal(signal.SIGTERM, prev_term)
