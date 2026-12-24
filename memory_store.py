"""显式、可审计的 CodeGraph 长期记忆存储。

只保存用户或主机明确批准的事实，不从模型推理中自动写入记忆。
内容为文本资料，读取后必须作为不可信上下文处理。
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import threading
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
MAX_MEMORY_CHARS = 6000
MAX_QUERY_CHARS = 300
MAX_RESULTS = 20
ALLOWED_KINDS = {"preference", "constraint", "project_note", "code_finding"}


class MemoryStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 10000")
        connection.execute("PRAGMA journal_mode = WAL")
        return connection

    @contextmanager
    def _session(self):
        connection = self._connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._lock, self._session() as connection:
            existing_version = connection.execute("PRAGMA user_version").fetchone()[0]
            if existing_version > SCHEMA_VERSION:
                raise RuntimeError("memory database schema is newer than this application")
            connection.execute("PRAGMA synchronous = FULL")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY,
                    scope TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    content TEXT NOT NULL,
                    source TEXT NOT NULL,
                    content_sha256 TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    expires_at TEXT,
                    supersedes_id TEXT REFERENCES memories(id),
                    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1))
                )
            """)
            connection.execute("""
                CREATE INDEX IF NOT EXISTS idx_memories_scope_active
                ON memories(scope, active, updated_at DESC)
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS memory_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    memory_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    snapshot_json TEXT NOT NULL
                )
            """)
            connection.execute("PRAGMA user_version = 1")

    @staticmethod
    def _timestamp() -> str:
        return datetime.now(UTC).isoformat()

    @staticmethod
    def _hash(content: str) -> str:
        import hashlib
        return hashlib.sha256(content.encode("utf-8")).hexdigest()

    @staticmethod
    def _normalize_scope(scope: str) -> str:
        if not isinstance(scope, str) or not scope.strip() or len(scope) > 300:
            raise ValueError("memory scope must contain 1..300 characters")
        if "\x00" in scope:
            raise ValueError("invalid memory scope")
        return scope.strip()

    def _event(self, connection: sqlite3.Connection, memory_id: str, action: str,
               reason: str, actor: str, snapshot: dict[str, Any]) -> None:
        connection.execute(
            "INSERT INTO memory_events(memory_id, action, reason, actor, created_at, snapshot_json) "
            "VALUES(?,?,?,?,?,?)",
            (memory_id, action, reason, actor, self._timestamp(),
             json.dumps(snapshot, ensure_ascii=False, sort_keys=True)),
        )

    @staticmethod
    def _public(row: sqlite3.Row) -> dict[str, Any]:
        return {key: row[key] for key in (
            "id", "scope", "kind", "subject", "content", "source", "content_sha256",
            "created_at", "updated_at", "expires_at", "supersedes_id", "active")}

    def add(self, *, scope: str, kind: str, subject: str, content: str,
            source: str, reason: str, actor: str = "user",
            ttl_days: int | None = None, supersedes_id: str | None = None,
            confirm: bool = False) -> dict[str, Any]:
        if not confirm:
            raise PermissionError("memory_write_requires_explicit_confirmation")
        scope = self._normalize_scope(scope)
        if kind not in ALLOWED_KINDS:
            raise ValueError("invalid_memory_kind")
        if not isinstance(subject, str) or not 1 <= len(subject.strip()) <= 300:
            raise ValueError("memory_subject_must_contain_1_to_300_characters")
        if not isinstance(content, str) or not 1 <= len(content.strip()) <= MAX_MEMORY_CHARS:
            raise ValueError("memory_content_must_contain_1_to_6000_characters")
        if not isinstance(source, str) or not 1 <= len(source.strip()) <= 1000:
            raise ValueError("memory_source_must_contain_1_to_1000_characters")
        if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 1000:
            raise ValueError("memory_reason_must_contain_1_to_1000_characters")
        if ttl_days is not None and (type(ttl_days) is not int or not 1 <= ttl_days <= 3650):
            raise ValueError("ttl_days_must_be_between_1_and_3650")
        now = datetime.now(UTC)
        expires = None if ttl_days is None else datetime.fromtimestamp(
            now.timestamp() + ttl_days * 86400, UTC).isoformat()
        memory_id = str(uuid.uuid4())
        row_data = {
            "id": memory_id, "scope": scope, "kind": kind,
            "subject": subject.strip(), "content": content.strip(),
            "source": source.strip(), "content_sha256": self._hash(content.strip()),
            "created_at": now.isoformat(), "updated_at": now.isoformat(),
            "expires_at": expires, "supersedes_id": supersedes_id, "active": 1,
        }
        with self._lock, self._session() as connection:
            if supersedes_id:
                previous = connection.execute(
                    "SELECT * FROM memories WHERE id=? AND scope=? AND active=1",
                    (supersedes_id, scope)).fetchone()
                if previous is None:
                    raise ValueError("superseded_memory_not_active_in_same_scope")
                connection.execute("UPDATE memories SET active=0, updated_at=? WHERE id=?",
                                   (now.isoformat(), supersedes_id))
                self._event(connection, supersedes_id, "superseded", reason.strip(), actor,
                            {**self._public(previous), "active": 0})
            connection.execute("""
                INSERT INTO memories(id, scope, kind, subject, content, source,
                    content_sha256, created_at, updated_at, expires_at, supersedes_id, active)
                VALUES(:id,:scope,:kind,:subject,:content,:source,:content_sha256,
                    :created_at,:updated_at,:expires_at,:supersedes_id,:active)
            """, row_data)
            self._event(connection, memory_id, "created", reason.strip(), actor, row_data)
        return row_data

    def list(self, *, scope: str, include_inactive: bool = False,
             limit: int = 50) -> list[dict[str, Any]]:
        scope = self._normalize_scope(scope)
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError("limit_must_be_between_1_and_200")
        active_filter = "" if include_inactive else "AND active=1"
        now = self._timestamp()
        with self._lock, self._session() as connection:
            rows = connection.execute(
                f"SELECT * FROM memories WHERE scope=? {active_filter} "
                "AND (expires_at IS NULL OR expires_at>?) ORDER BY updated_at DESC LIMIT ?",
                (scope, now, limit)).fetchall()
        return [self._public(row) for row in rows]

    def recall(self, *, scope: str, query: str, limit: int = 5) -> list[dict[str, Any]]:
        scope = self._normalize_scope(scope)
        if not isinstance(query, str) or not 1 <= len(query.strip()) <= MAX_QUERY_CHARS:
            raise ValueError("query_must_contain_1_to_300_characters")
        if type(limit) is not int or not 1 <= limit <= MAX_RESULTS:
            raise ValueError("limit_must_be_between_1_and_20")
        terms = []
        for term in re.findall(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]+", query):
            if re.fullmatch(r"[\u4e00-\u9fff]+", term):
                terms.extend(term[index:index + 2] for index in range(len(term) - 1))
            elif len(term) > 1:
                terms.append(term.casefold())
        terms = list(dict.fromkeys(terms))
        rows = self.list(scope=scope, limit=200)
        scored = []
        for item in rows:
            searchable = " ".join([item["kind"], item["subject"], item["content"], item["source"]]).casefold()
            matched = [term for term in terms if term in searchable]
            if matched:
                scored.append((len(matched), item["updated_at"], item, matched))
        scored.sort(key=lambda value: value[1], reverse=True)
        scored.sort(key=lambda value: value[0], reverse=True)
        return [{**item, "matched_terms": matched, "memory_trust": "user_approved"}
                for _, _, item, matched in scored[:limit]]

    def get(self, memory_id: str) -> dict[str, Any] | None:
        with self._lock, self._session() as connection:
            row = connection.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
        return self._public(row) if row else None

    def withdraw(self, memory_id: str, *, reason: str,
                 actor: str = "user", confirm: bool = False) -> dict[str, Any]:
        if not confirm:
            raise PermissionError("memory_withdrawal_requires_explicit_confirmation")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("withdrawal_reason_required")
        with self._lock, self._session() as connection:
            row = connection.execute("SELECT * FROM memories WHERE id=? AND active=1",
                                     (memory_id,)).fetchone()
            if row is None:
                raise ValueError("active_memory_not_found")
            updated = {**self._public(row), "active": 0, "updated_at": self._timestamp()}
            connection.execute("UPDATE memories SET active=0, updated_at=? WHERE id=?",
                               (updated["updated_at"], memory_id))
            self._event(connection, memory_id, "withdrawn", reason.strip(), actor, updated)
        return updated

    def events(self, memory_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("limit_must_be_between_1_and_500")
        with self._lock, self._session() as connection:
            rows = connection.execute(
                "SELECT * FROM memory_events WHERE memory_id=? ORDER BY event_id DESC LIMIT ?",
                (memory_id, limit)).fetchall()
        return [{"event_id": row["event_id"], "memory_id": row["memory_id"],
                 "action": row["action"], "reason": row["reason"], "actor": row["actor"],
                 "created_at": row["created_at"],
                 "snapshot": json.loads(row["snapshot_json"])} for row in rows]


def atomic_export(store: MemoryStore, scope: str, path: str | Path) -> Path:
    """导出一个 scope 下当前有效的用户记忆，使用原子文件替换。"""
    target = Path(path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schema_version": SCHEMA_VERSION, "scope": scope,
               "memories": store.list(scope=scope, include_inactive=True, limit=200)}
    fd, temporary = tempfile.mkstemp(prefix="memory-", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return target


def scope_for_workspace(root: str | Path, namespace: str = "local") -> str:
    """按仓库路径和逻辑租户稳定分 scope，不在记忆表中暴露完整路径。"""
    import hashlib
    if not isinstance(namespace, str) or not namespace.strip() or len(namespace) > 300:
        raise ValueError("memory namespace must contain 1..300 characters")
    canonical = namespace.strip() + "\0" + str(Path(root).resolve()).casefold()
    return "repo:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
