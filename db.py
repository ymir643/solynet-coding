import json
import re
import sqlite3
import time
import uuid
from pathlib import Path

DB_PATH = Path.home() / "solynet" / "sessions.db"


class SessionDB:
    def __init__(self, db_path: Path = DB_PATH):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
        self.conn.execute("PRAGMA busy_timeout=5000;")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA foreign_keys=ON;")
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                workspace TEXT NOT NULL,
                head_id TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS messages (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                parent_id TEXT,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at REAL NOT NULL,
                FOREIGN KEY(session_id) REFERENCES sessions(id) ON DELETE CASCADE
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                session_id UNINDEXED,
                content
            );
            CREATE TABLE IF NOT EXISTS memories (
                id TEXT PRIMARY KEY,
                workspace TEXT NOT NULL,
                kind TEXT NOT NULL,
                title TEXT NOT NULL,
                content TEXT NOT NULL,
                confirmation_state TEXT NOT NULL DEFAULT 'candidate',
                evidence_type TEXT NOT NULL DEFAULT 'extracted',
                use_count INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                memory_id UNINDEXED,
                workspace UNINDEXED,
                title,
                content
            );
            """
        )
        self.conn.commit()

    def create_session(self, workspace: str, title: str = "New chat") -> str:
        sid = uuid.uuid4().hex[:12]
        now = time.time()
        self.conn.execute(
            "INSERT INTO sessions(id, title, workspace, head_id, created_at, updated_at) VALUES (?, ?, ?, NULL, ?, ?)",
            (sid, title[:80], workspace, now, now),
        )
        self.conn.commit()
        return sid

    def rename_session(self, session_id: str, title: str) -> None:
        self.conn.execute(
            "UPDATE sessions SET title = ?, updated_at = ? WHERE id = ?",
            (title.strip()[:80] or "Untitled", time.time(), session_id),
        )
        self.conn.commit()

    def add_message(self, session_id: str, role: str, content: str) -> str:
        row = self.conn.execute("SELECT head_id, title FROM sessions WHERE id = ?", (session_id,)).fetchone()
        parent_id = row["head_id"] if row else None
        mid = uuid.uuid4().hex[:12]
        now = time.time()
        self.conn.execute(
            "INSERT INTO messages(id, session_id, parent_id, role, content, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (mid, session_id, parent_id, role, content, now),
        )
        self.conn.execute("INSERT INTO messages_fts(session_id, content) VALUES (?, ?)", (session_id, content))
        new_title = row["title"] if row else "New chat"
        if role == "user" and new_title == "New chat":
            clean = " ".join(content.strip().split())
            new_title = (clean[:56] + "…") if len(clean) > 56 else (clean or "New chat")
        self.conn.execute(
            "UPDATE sessions SET head_id = ?, title = ?, updated_at = ? WHERE id = ?",
            (mid, new_title, now, session_id),
        )
        self.conn.commit()
        return mid

    def get_messages(self, session_id: str, limit: int = 60) -> list[dict]:
        row = self.conn.execute("SELECT head_id FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if not row or not row["head_id"]:
            return []
        rows = self.conn.execute(
            "SELECT id, parent_id, role, content, created_at FROM messages WHERE session_id = ?",
            (session_id,),
        ).fetchall()
        by_id = {r["id"]: dict(r) for r in rows}
        path, seen, cur = [], set(), row["head_id"]
        while cur and cur in by_id and cur not in seen:
            seen.add(cur)
            path.append(by_id[cur])
            cur = by_id[cur]["parent_id"]
        path.reverse()
        return path[-limit:]

    def fork_session(self, session_id: str, workspace: str) -> str:
        row = self.conn.execute("SELECT title FROM sessions WHERE id = ?", (session_id,)).fetchone()
        base = row["title"] if row else "Chat"
        new_sid = self.create_session(workspace, f"{base[:48]} (fork)")
        for m in self.get_messages(session_id, limit=200):
            self.add_message(new_sid, m["role"], m["content"])
        return new_sid

    def list_sessions(self, query: str = "", limit: int = 40) -> list[dict]:
        tokens = re.findall(r"\w+", query.strip())
        if tokens:
            fts_q = " AND ".join(f'"{t}"*' for t in tokens)
            rows = self.conn.execute(
                """
                SELECT s.id, s.title, s.workspace, s.updated_at, COUNT(m.id) AS turns
                FROM sessions s
                LEFT JOIN messages m ON m.session_id = s.id AND m.role = 'user'
                WHERE s.title LIKE ? OR s.id IN (SELECT session_id FROM messages_fts WHERE messages_fts MATCH ?)
                GROUP BY s.id ORDER BY s.updated_at DESC LIMIT ?
                """,
                (f"%{query.strip()}%", fts_q, limit),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """
                SELECT s.id, s.title, s.workspace, s.updated_at, COUNT(m.id) AS turns
                FROM sessions s
                LEFT JOIN messages m ON m.session_id = s.id AND m.role = 'user'
                GROUP BY s.id HAVING turns > 0 ORDER BY s.updated_at DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def import_legacy_json(self, workspace: str, json_path: Path) -> int:
        if not json_path.exists():
            return 0
        count = self.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        if count > 0:
            return 0
        try:
            data = json.loads(json_path.read_text("utf-8"))
        except Exception:
            return 0
        imported = 0
        for tname, turns in (data.get("threads") or {}).items():
            if not turns:
                continue
            sid = self.create_session(workspace, f"Imported · {tname}")
            for t in turns:
                if t.get("user"):
                    self.add_message(sid, "user", str(t["user"]))
                if t.get("result"):
                    self.add_message(sid, "assistant", str(t["result"]))
            imported += 1
        return imported

    @staticmethod
    def _redact_secrets(text: str) -> str:
        text = re.sub(r"(?i)(api[_-]?key|token|secret|password)\s*[:=]\s*['\"]?[A-Za-z0-9_\-\.]{12,}['\"]?", r"\1=[REDACTED]", text)
        text = re.sub(r"\b(?:sk|gsk|nvapi|AIza|ghp|tvly)-[A-Za-z0-9_\-]{12,}\b", "[REDACTED_KEY]", text)
        return text

    def save_memory(self, workspace: str, kind: str, title: str, content: str, state: str = "candidate", evidence: str = "extracted") -> str:
        kind = kind if kind in ("semantic", "episodic", "procedural") else "episodic"
        state = state if state in ("candidate", "confirmed", "deprecated") else "candidate"
        clean_title = self._redact_secrets(title.strip())[:100] or "Untitled memory"
        clean_body = self._redact_secrets(content.strip())[:2000]
        mid = uuid.uuid4().hex[:12]
        now = time.time()
        self.conn.execute(
            "INSERT INTO memories(id, workspace, kind, title, content, confirmation_state, evidence_type, use_count, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
            (mid, workspace, kind, clean_title, clean_body, state, evidence, now, now),
        )
        self.conn.execute(
            "INSERT INTO memories_fts(memory_id, workspace, title, content) VALUES (?, ?, ?, ?)",
            (mid, workspace, clean_title, clean_body),
        )
        self.conn.commit()
        return mid

    def search_memories(self, workspace: str, query: str = "", limit: int = 8) -> list[dict]:
        tokens = re.findall(r"\w+", query.strip())
        if tokens:
            fts_q = " AND ".join(f'"{t}"*' for t in tokens)
            rows = self.conn.execute(
                """
                SELECT m.* FROM memories m
                WHERE m.workspace = ? AND m.confirmation_state != 'deprecated'
                  AND m.id IN (SELECT memory_id FROM memories_fts WHERE memories_fts MATCH ?)
                ORDER BY (m.confirmation_state = 'confirmed') DESC, m.use_count DESC, m.updated_at DESC LIMIT ?
                """,
                (workspace, fts_q, limit),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """
                SELECT * FROM memories
                WHERE workspace = ? AND confirmation_state != 'deprecated'
                ORDER BY (confirmation_state = 'confirmed') DESC, updated_at DESC LIMIT ?
                """,
                (workspace, limit),
            ).fetchall()
        out = [dict(r) for r in rows]
        if out:
            ids = [r["id"] for r in out]
            self.conn.executemany("UPDATE memories SET use_count = use_count + 1 WHERE id = ?", [(i,) for i in ids])
            self.conn.commit()
        return out

    def confirm_memory(self, memory_id: str, state: str = "confirmed") -> bool:
        cur = self.conn.execute("UPDATE memories SET confirmation_state = ?, updated_at = ? WHERE id = ?", (state, time.time(), memory_id))
        self.conn.commit()
        return cur.rowcount > 0
