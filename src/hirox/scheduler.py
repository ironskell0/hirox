"""Cron-style scheduled agent tasks for Hirox (proactive messages)."""

from __future__ import annotations

import json
import os
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from hirox.config import get_home_dir
from hirox.security import log_security_event

_ALIASES = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
}
_LOCK = threading.Lock()


def _parse_field(expr: str, lo: int, hi: int) -> set[int]:
    out: set[int] = set()
    for part in expr.split(","):
        part = part.strip()
        if not part:
            raise ValueError("empty cron field")
        step = 1
        if "/" in part:
            part, step_s = part.split("/", 1)
            step = int(step_s)
            if step < 1:
                raise ValueError("cron step must be >= 1")
        if part == "*":
            a, b = lo, hi
        elif "-" in part:
            a_s, b_s = part.split("-", 1)
            a, b = int(a_s), int(b_s)
        else:
            a = int(part)
            b = hi if step > 1 else a
        if not (lo <= a <= hi and lo <= b <= hi and a <= b):
            raise ValueError(f"cron value out of range {lo}-{hi}: {expr}")
        out.update(range(a, b + 1, step))
    return out


class CronSpec:
    """A parsed 5-field cron expression: minute hour day-of-month month day-of-week."""

    def __init__(self, expr: str) -> None:
        raw = _ALIASES.get(expr.strip().lower(), expr.strip())
        fields = raw.split()
        if len(fields) != 5:
            raise ValueError("cron expression must have 5 fields (min hour dom month dow)")
        self.expr = raw
        self.minutes = _parse_field(fields[0], 0, 59)
        self.hours = _parse_field(fields[1], 0, 23)
        self.dom = _parse_field(fields[2], 1, 31)
        self.months = _parse_field(fields[3], 1, 12)
        dow = _parse_field(fields[4], 0, 7)
        self.dow = {0 if d == 7 else d for d in dow}
        self._dom_star = fields[2] == "*"
        self._dow_star = fields[4] == "*"

    def matches(self, dt: datetime) -> bool:
        if dt.minute not in self.minutes or dt.hour not in self.hours or dt.month not in self.months:
            return False
        cron_dow = (dt.weekday() + 1) % 7  # Python Mon=0 -> cron Sun=0
        dom_ok = dt.day in self.dom
        dow_ok = cron_dow in self.dow
        if self._dom_star or self._dow_star:
            return dom_ok and dow_ok
        return dom_ok or dow_ok


def get_schedules_path() -> Path:
    return get_home_dir() / "schedules.json"


def load_tasks() -> list[dict[str, Any]]:
    p = get_schedules_path()
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return [t for t in data if isinstance(t, dict)] if isinstance(data, list) else []
    except Exception:
        return []


def save_tasks(tasks: list[dict[str, Any]]) -> None:
    p = get_schedules_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(tasks, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, p)


def add_task(cron: str, prompt: str, gateway: str = "", target: str = "", name: str = "") -> dict[str, Any]:
    CronSpec(cron)  # validate
    if not prompt.strip():
        raise ValueError("prompt is required")
    task = {
        "id": uuid.uuid4().hex[:8],
        "name": name.strip() or prompt.strip()[:40],
        "cron": cron.strip(),
        "prompt": prompt.strip(),
        "gateway": gateway.strip().lower(),
        "target": target.strip(),
        "enabled": True,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "last_run": "",
        "last_status": "",
        "last_output": "",
    }
    with _LOCK:
        tasks = load_tasks()
        tasks.append(task)
        save_tasks(tasks)
    log_security_event("schedule_added", f"Task {task['id']} '{task['cron']}' -> {task['gateway'] or 'log'}")
    return task


def remove_task(task_id: str) -> bool:
    with _LOCK:
        tasks = load_tasks()
        kept = [t for t in tasks if t.get("id") != task_id]
        if len(kept) == len(tasks):
            return False
        save_tasks(kept)
    return True


def set_task_enabled(task_id: str, enabled: bool) -> bool:
    with _LOCK:
        tasks = load_tasks()
        for t in tasks:
            if t.get("id") == task_id:
                t["enabled"] = bool(enabled)
                save_tasks(tasks)
                return True
    return False


def _update_task(task_id: str, **fields: Any) -> None:
    with _LOCK:
        tasks = load_tasks()
        for t in tasks:
            if t.get("id") == task_id:
                t.update(fields)
        save_tasks(tasks)


def run_task(task: dict[str, Any], runner: Callable[[dict[str, Any]], str]) -> str:
    """Execute a task via runner(task) -> reply, record outcome, and return the reply."""
    stamp = datetime.now().isoformat(timespec="seconds")
    try:
        out = runner(task)
        status = "ok"
    except Exception as exc:  # noqa: BLE001
        out = f"Error: {exc}"
        status = "error"
    _update_task(str(task.get("id")), last_run=stamp, last_status=status, last_output=out[:1000])
    _notify_done(task, status, out)
    log_security_event("schedule_fired", f"Task {task.get('id')} status={status}", gateway=str(task.get("gateway", "")))
    return out


def _notify_done(task: dict[str, Any], status: str, out: str) -> None:
    from hirox import termux
    from hirox.config import load_config

    try:
        if (load_config().get("runtime") or {}).get("termux_notifications", True):
            label = "done" if status == "ok" else "failed"
            termux.notify(f"Hirox: {task.get('name') or task.get('id')} {label}", out)
    except Exception:  # noqa: BLE001 - a notification must never break a task
        pass


class Scheduler:
    """Background thread that fires due tasks once per matching minute."""

    def __init__(self, runner: Callable[[dict[str, Any]], str], tick_seconds: float = 15.0) -> None:
        self.runner = runner
        self.tick_seconds = tick_seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._fired: dict[str, str] = {}

    def due_tasks(self, now: datetime) -> list[dict[str, Any]]:
        minute_key = now.strftime("%Y-%m-%dT%H:%M")
        due: list[dict[str, Any]] = []
        for task in load_tasks():
            if not task.get("enabled", True):
                continue
            tid = str(task.get("id"))
            try:
                if not CronSpec(str(task.get("cron", ""))).matches(now):
                    continue
            except ValueError:
                continue
            if self._fired.get(tid) == minute_key:
                continue
            self._fired[tid] = minute_key
            due.append(task)
        return due

    def _loop(self) -> None:
        while not self._stop.is_set():
            for task in self.due_tasks(datetime.now()):
                threading.Thread(target=run_task, args=(task, self.runner), daemon=True).start()
            self._stop.wait(self.tick_seconds)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="hirox-scheduler")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
