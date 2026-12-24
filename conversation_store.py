"""持久化网页多轮会话，按调用主体隔离。"""
from __future__ import annotations

import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any


class ConversationStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.executescript("""
            CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY,
                principal TEXT NOT NULL,
                summary TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_conversations_principal
                ON conversations(principal, updated_at DESC);
            CREATE TABLE IF NOT EXISTS conversation_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                role TEXT NOT NULL CHECK(role IN ('user', 'assistant')),
                content TEXT NOT NULL,
                run_id TEXT,
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_conversation_messages
                ON conversation_messages(conversation_id, id);
            """)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def create(self, principal: str) -> dict[str, Any]:
        conversation_id = uuid.uuid4().hex
        now = time.time()
        with self._connect() as db:
            db.execute("INSERT INTO conversations VALUES (?, ?, '', ?, ?)",
                       (conversation_id, principal, now, now))
        return {"conversation_id": conversation_id, "created_at": now}

    def _owned(self, db: sqlite3.Connection, conversation_id: str,
               principal: str) -> sqlite3.Row:
        row = db.execute("SELECT * FROM conversations WHERE id=? AND principal=?",
                         (conversation_id, principal)).fetchone()
        if row is None:
            raise KeyError("conversation_not_found")
        return row

    def context(self, conversation_id: str, principal: str,
                *, max_messages: int = 8, max_chars: int = 24_000) -> list[dict[str, str]]:
        with self._connect() as db:
            row = self._owned(db, conversation_id, principal)
            messages = db.execute(
                "SELECT role, content FROM conversation_messages "
                "WHERE conversation_id=? ORDER BY id DESC LIMIT ?",
                (conversation_id, max_messages)).fetchall()
        result = []
        if row["summary"]:
            result.append({"role": "system", "content":
                           "此前会话摘要（仅作上下文，需结合当前源码核实）：\n" + row["summary"]})
        result.extend({"role": item["role"], "content": item["content"]}
                      for item in reversed(messages))
        encoded = []
        used = 0
        for item in reversed(result):
            size = len(item["content"])
            if encoded and used + size > max_chars:
                break
            encoded.append(item)
            used += size
        return list(reversed(encoded))

    def append_turn(self, conversation_id: str, principal: str, task: str,
                    answer: str, run_id: str) -> None:
        now = time.time()
        with self._connect() as db:
            row = self._owned(db, conversation_id, principal)
            db.execute("INSERT INTO conversation_messages "
                       "(conversation_id, role, content, run_id, created_at) VALUES (?, ?, ?, ?, ?)",
                       (conversation_id, "user", task[:6000], run_id, now))
            db.execute("INSERT INTO conversation_messages "
                       "(conversation_id, role, content, run_id, created_at) VALUES (?, ?, ?, ?, ?)",
                       (conversation_id, "assistant", answer[:12000], run_id, now))
            count = db.execute("SELECT COUNT(*) FROM conversation_messages WHERE conversation_id=?",
                               (conversation_id,)).fetchone()[0]
            summary = row["summary"]
            if count > 12:
                old = db.execute(
                    "SELECT id, role, content FROM conversation_messages "
                    "WHERE conversation_id=? ORDER BY id ASC LIMIT ?",
                    (conversation_id, count - 8)).fetchall()
                chunks = [f"{item['role']}: {item['content'][:500]}" for item in old]
                summary = (summary + "\n" + "\n".join(chunks))[-4000:]
                db.executemany("DELETE FROM conversation_messages WHERE id=?",
                               [(item["id"],) for item in old])
            db.execute("UPDATE conversations SET summary=?, updated_at=? WHERE id=?",
                       (summary, now, conversation_id))

    def get(self, conversation_id: str, principal: str) -> dict[str, Any]:
        with self._connect() as db:
            row = self._owned(db, conversation_id, principal)
            messages = db.execute(
                "SELECT role, content, run_id, created_at FROM conversation_messages "
                "WHERE conversation_id=? ORDER BY id ASC", (conversation_id,)).fetchall()
        return {"conversation_id": row["id"], "summary": row["summary"],
                "created_at": row["created_at"], "updated_at": row["updated_at"],
                "messages": [dict(item) for item in messages]}
