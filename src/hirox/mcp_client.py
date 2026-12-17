"""Minimal Model Context Protocol (MCP) stdio client for exposing external tools to Hirox."""

from __future__ import annotations

import atexit
import json
import os
import re
import subprocess
import threading
from typing import Any

from hirox import __version__
from hirox.security import log_security_event

PROTOCOL_VERSION = "2025-06-18"
_NAME_RE = re.compile(r"[^a-zA-Z0-9_-]")


def mcp_tool_name(server: str, tool: str) -> str:
    """Return the namespaced function name `mcp__<server>__<tool>` (max 64 chars)."""
    return f"mcp__{_NAME_RE.sub('_', server)}__{_NAME_RE.sub('_', tool)}"[:64]


class MCPError(RuntimeError):
    pass


class MCPStdioClient:
    """JSON-RPC 2.0 over newline-delimited stdio to a single MCP server process."""

    def __init__(
        self,
        name: str,
        command: list[str],
        env: dict[str, str] | None = None,
        cwd: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        if not command:
            raise MCPError(f"MCP server '{name}' has no command")
        self.name = name
        self.command = command
        self.env = env or {}
        self.cwd = cwd
        self.timeout = timeout
        self._proc: subprocess.Popen[bytes] | None = None
        self._next_id = 0
        self._pending: dict[int, dict[str, Any]] = {}
        self._cond = threading.Condition()
        self._write_lock = threading.Lock()
        self.server_info: dict[str, Any] = {}

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self) -> None:
        if self.alive:
            return
        env = dict(os.environ)
        env.update({str(k): str(v) for k, v in self.env.items()})
        self._proc = subprocess.Popen(
            self.command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            cwd=self.cwd,
        )
        threading.Thread(target=self._reader, daemon=True, name=f"mcp-{self.name}").start()
        result = self.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "hirox", "version": __version__},
            },
        )
        self.server_info = result.get("serverInfo") or {}
        self.notify("notifications/initialized")

    def _reader(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        for raw in proc.stdout:
            try:
                msg = json.loads(raw.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict) or "id" not in msg or "method" in msg:
                continue  # notifications / server->client requests are ignored
            with self._cond:
                self._pending[int(msg["id"])] = msg
                self._cond.notify_all()
        with self._cond:
            self._cond.notify_all()

    def _send(self, obj: dict[str, Any]) -> None:
        if not self.alive or self._proc is None or self._proc.stdin is None:
            raise MCPError(f"MCP server '{self.name}' is not running")
        data = (json.dumps(obj) + "\n").encode("utf-8")
        with self._write_lock:
            self._proc.stdin.write(data)
            self._proc.stdin.flush()

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)

    def request(self, method: str, params: dict[str, Any] | None = None, timeout: float | None = None) -> dict[str, Any]:
        with self._cond:
            self._next_id += 1
            rid = self._next_id
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)
        limit = timeout or self.timeout
        with self._cond:
            ok = self._cond.wait_for(lambda: rid in self._pending or not self.alive, timeout=limit)
            resp = self._pending.pop(rid, None)
        if resp is None:
            raise MCPError(f"MCP '{self.name}' {method}: " + ("timed out" if ok is False else "server exited"))
        if "error" in resp:
            err = resp["error"] or {}
            raise MCPError(f"MCP '{self.name}' {method} error {err.get('code')}: {err.get('message')}")
        return resp.get("result") or {}

    def list_tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(20):
            res = self.request("tools/list", {"cursor": cursor} if cursor else {})
            tools.extend(t for t in res.get("tools") or [] if isinstance(t, dict))
            cursor = res.get("nextCursor")
            if not cursor:
                break
        return tools

    def call_tool(self, tool: str, arguments: dict[str, Any]) -> str:
        res = self.request("tools/call", {"name": tool, "arguments": arguments}, timeout=max(self.timeout, 120))
        parts: list[str] = []
        for item in res.get("content") or []:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "text":
                parts.append(str(item.get("text", "")))
            elif item.get("type") == "resource":
                rsc = item.get("resource") or {}
                parts.append(str(rsc.get("text") or f"[resource {rsc.get('uri', '')}]"))
            else:
                parts.append(f"[{item.get('type', 'content')} omitted]")
        if res.get("structuredContent") is not None and not parts:
            parts.append(json.dumps(res["structuredContent"], ensure_ascii=False))
        text = "\n".join(parts).strip() or "(no content)"
        if len(text) > 12000:
            text = text[:12000] + "\n...(truncated)"
        return ("Error: " + text) if res.get("isError") else text

    def close(self) -> None:
        proc = self._proc
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        self._proc = None


class MCPManager:
    """Starts configured MCP servers lazily and maps namespaced tool names to servers."""

    def __init__(self) -> None:
        self._clients: dict[str, MCPStdioClient] = {}
        self._tools: dict[str, tuple[str, str, dict[str, Any]]] = {}
        self._server_cfg: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._errors: dict[str, str] = {}

    def _ensure(self, config: dict[str, Any]) -> None:
        servers = config.get("mcp_servers") or {}
        if not isinstance(servers, dict):
            return
        for name, cfg in servers.items():
            if not isinstance(cfg, dict) or not cfg.get("enabled", True):
                continue
            client = self._clients.get(name)
            if client is not None and client.alive:
                continue
            cmd = cfg.get("command")
            command = [str(cmd)] if isinstance(cmd, str) else [str(c) for c in (cmd or [])]
            command += [str(a) for a in cfg.get("args") or []]
            try:
                client = MCPStdioClient(
                    name,
                    command,
                    env=cfg.get("env") or {},
                    cwd=cfg.get("cwd"),
                    timeout=float(cfg.get("timeout", 30)),
                )
                client.start()
                tools = client.list_tools()
            except Exception as exc:  # noqa: BLE001
                self._errors[name] = str(exc)[:200]
                log_security_event("mcp_start_failed", f"{name}: {exc}", severity="warn")
                continue
            self._errors.pop(name, None)
            self._clients[name] = client
            self._server_cfg[name] = cfg
            allow = cfg.get("allowed_tools")
            for t in tools:
                tname = str(t.get("name", ""))
                if not tname or (isinstance(allow, list) and tname not in allow):
                    continue
                self._tools[mcp_tool_name(name, tname)] = (name, tname, t)

    def tool_schemas(self, config: dict[str, Any]) -> list[dict[str, Any]]:
        with self._lock:
            self._ensure(config)
            schemas = []
            for full, (server, tname, t) in self._tools.items():
                params = t.get("inputSchema") if isinstance(t.get("inputSchema"), dict) else {"type": "object"}
                schemas.append(
                    {
                        "type": "function",
                        "function": {
                            "name": full,
                            "description": f"[MCP:{server}] {str(t.get('description') or tname)[:900]}",
                            "parameters": params,
                        },
                    }
                )
            return schemas

    def server_config_for(self, full_name: str) -> dict[str, Any]:
        entry = self._tools.get(full_name)
        return self._server_cfg.get(entry[0], {}) if entry else {}

    def call(self, config: dict[str, Any], full_name: str, arguments: dict[str, Any]) -> str:
        with self._lock:
            if full_name not in self._tools:
                self._ensure(config)
            entry = self._tools.get(full_name)
            client = self._clients.get(entry[0]) if entry else None
        if entry is None or client is None:
            return f"Error: unknown MCP tool '{full_name}'."
        return client.call_tool(entry[1], arguments)

    def status(self, config: dict[str, Any]) -> list[dict[str, Any]]:
        with self._lock:
            self._ensure(config)
            out = []
            for name in (config.get("mcp_servers") or {}):
                c = self._clients.get(name)
                out.append(
                    {
                        "name": name,
                        "running": bool(c and c.alive),
                        "tools": sorted(t for t, (s, _n, _d) in self._tools.items() if s == name),
                        "error": self._errors.get(name, ""),
                    }
                )
            return out

    def close_all(self) -> None:
        with self._lock:
            for c in self._clients.values():
                c.close()
            self._clients.clear()
            self._tools.clear()


_MANAGER: MCPManager | None = None


def get_manager() -> MCPManager:
    global _MANAGER
    if _MANAGER is None:
        _MANAGER = MCPManager()
        atexit.register(_MANAGER.close_all)
    return _MANAGER
