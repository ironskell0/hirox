"""Long-term conversation recall: SQLite FTS5 search index over saved sessions."""

from __future__ import annotations

import re
import sqlite3
import threading
from pathlib import Path
from typing import Any

from hirox.config import get_home_dir
from hirox.security import redact_secrets

_LOCK = threading.Lock()
_FTS_AVAILABLE: bool | None = None


def get_recall_path() -> Path:
    return get_home_dir() / "recall.db"


def _connect() -> sqlite3.Connection:
    global _FTS_AVAILABLE
    path = get_recall_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    try:
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS recall USING fts5("
            "session_id UNINDEXED, role UNINDEXED, ts UNINDEXED, title UNINDEXED, content, "
            "tokenize='unicode61 remove_diacritics 2')"
        )
        _FTS_AVAILABLE = True
    except sqlite3.OperationalError:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS recall (session_id TEXT, role TEXT, ts TEXT, title TEXT, content TEXT)"
        )
        _FTS_AVAILABLE = False
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return conn


def message_text(content: Any) -> str:
    """Extract plain text from a message content (string or multimodal parts list)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(p.get("text", "")) for p in content if isinstance(p, dict) and p.get("type") == "text"
        )
    return ""


def index_session(session: dict[str, Any]) -> int:
    """(Re)index a session's user/assistant messages, with secrets redacted. Returns rows written."""
    sid = str(session.get("id", ""))
    if not sid:
        return 0
    title = str(session.get("title", ""))
    ts = str(session.get("updated_at", ""))
    rows = []
    for m in session.get("messages") or []:
        if not isinstance(m, dict) or m.get("role") not in ("user", "assistant"):
            continue
        text = message_text(m.get("content")).strip()
        if text:
            rows.append((sid, str(m["role"]), ts, title, redact_secrets(text)[:8000]))
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("DELETE FROM recall WHERE session_id = ?", (sid,))
            conn.executemany(
                "INSERT INTO recall (session_id, role, ts, title, content) VALUES (?, ?, ?, ?, ?)", rows
            )
            conn.commit()
        finally:
            conn.close()
    return len(rows)


def _fts_query(query: str) -> str:
    tokens = re.findall(r"\w+", query, flags=re.UNICODE)
    return " OR ".join(f'"{t}"' for t in tokens[:12])


def search(query: str, limit: int = 5, session_id: str | None = None) -> list[dict[str, Any]]:
    """Search past conversations. If session_id is given, results are restricted to that session."""
    q = query.strip()
    if not q:
        return []
    limit = max(1, min(20, int(limit)))
    with _LOCK:
        conn = _connect()
        try:
            params: list[Any]
            if _FTS_AVAILABLE:
                fq = _fts_query(q)
                if not fq:
                    return []
                sql = (
                    "SELECT session_id, role, ts, title, snippet(recall, 4, '[', ']', '…', 24) "
                    "FROM recall WHERE recall MATCH ?"
                )
                params = [fq]
                if session_id:
                    sql += " AND session_id = ?"
                    params.append(session_id)
                sql += " ORDER BY bm25(recall) LIMIT ?"
            else:
                sql = "SELECT session_id, role, ts, title, substr(content, 1, 200) FROM recall WHERE content LIKE ?"
                params = [f"%{q}%"]
                if session_id:
                    sql += " AND session_id = ?"
                    params.append(session_id)
                sql += " ORDER BY ts DESC LIMIT ?"
            params.append(limit)
            rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()
    return [
        {"session_id": r[0], "role": r[1], "ts": r[2], "title": r[3], "snippet": r[4]} for r in rows
    ]


def reindex_all() -> int:
    """Rebuild the index from every saved session file."""
    from hirox.sessions import list_sessions

    total = 0
    for s in list_sessions():
        total += index_session(s)
    return total


def format_results(results: list[dict[str, Any]]) -> str:
    if not results:
        return "No matching past conversations."
    lines = []
    for i, r in enumerate(results, start=1):
        snippet = " ".join(str(r["snippet"]).split())
        lines.append(f"{i}. [{r['ts']}] {r['title']} ({r['role']}): {snippet}")
    return "\n".join(lines)
