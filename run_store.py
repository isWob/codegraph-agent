"""Redis-backed Agent run state and durable progress events.

This backend stores run metadata and SSE events in Redis. The current FastAPI
worker still executes accepted jobs through its local executor. A distributed
worker queue is a separate deployment step, so this module does not claim that
jobs are automatically rescheduled after a process crash.
"""
from __future__ import annotations

import json
from typing import Any


class RedisRunStore:
    def __init__(self, url: str, *, prefix: str = "codegraph:run"):
        try:
            import redis
        except ImportError as exc:
            raise RuntimeError("Redis run storage requires the redis optional dependency") from exc
        self.client = redis.Redis.from_url(url, decode_responses=True)
        self.prefix = prefix
        self.queue = f"{prefix}:queue"
        self.group = "codegraph-workers"

    def ensure_queue(self) -> None:
        try:
            self.client.xgroup_create(self.queue, self.group, id="0-0", mkstream=True)
        except Exception as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    def enqueue(self, run_id: str) -> str:
        return self.client.xadd(self.queue, {"run_id": run_id})

    def dequeue(self, consumer: str, *, block_ms: int = 1000) -> tuple[str, str] | None:
        rows = self.client.xreadgroup(self.group, consumer, {self.queue: ">"},
                                      count=1, block=block_ms)
        if not rows:
            return None
        _, messages = rows[0]
        stream_id, fields = messages[0]
        return stream_id, fields["run_id"]

    def reclaim_stale(self, consumer: str, *, min_idle_ms: int = 300_000) -> list[tuple[str, str]]:
        result = self.client.xautoclaim(self.queue, self.group, consumer,
                                        min_idle_time=min_idle_ms, start_id="0-0", count=100)
        messages = result[1] if len(result) > 1 else []
        return [(stream_id, fields["run_id"]) for stream_id, fields in messages]

    def acknowledge(self, stream_id: str) -> None:
        self.client.xack(self.queue, self.group, stream_id)

    def renew(self, consumer: str, stream_id: str) -> None:
        self.client.xclaim(self.queue, self.group, consumer, min_idle_time=0,
                           message_ids=[stream_id])

    def _key(self, run_id: str) -> str:
        return f"{self.prefix}:{run_id}"

    def save(self, run: dict[str, Any]) -> None:
        data = {key: json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list))
                else str(value) for key, value in run.items()}
        key = self._key(str(run["run_id"]))
        self.client.hset(key, mapping=data)
        self.client.expire(key, 7 * 24 * 60 * 60)

    def get(self, run_id: str) -> dict[str, Any] | None:
        data = self.client.hgetall(self._key(run_id))
        if not data:
            return None
        for key in ("plan", "plan_review", "error", "usage", "pending_approvals",
                    "workspace_info", "pull_request"):
            if data.get(key) in (None, "", "None"):
                data[key] = None if key != "usage" else []
                continue
            try:
                data[key] = json.loads(data[key])
            except (TypeError, json.JSONDecodeError):
                pass
        for key in ("allow_writes", "model_calls", "tool_calls"):
            if key in data:
                data[key] = (data[key].lower() == "true" if key == "allow_writes"
                             else int(data[key]))
        return data

    def append_event(self, run_id: str, event: dict[str, Any]) -> str:
        stream = f"{self._key(run_id)}:events"
        event_id = self.client.xadd(stream, {"payload": json.dumps(event, ensure_ascii=False)},
                                    maxlen=1000, approximate=True)
        self.client.expire(stream, 7 * 24 * 60 * 60)
        return event_id

    def events_after(self, run_id: str, last_id: str, *, block_ms: int = 1000,
                     count: int = 100) -> list[tuple[str, dict[str, Any]]]:
        stream = f"{self._key(run_id)}:events"
        rows = self.client.xread({stream: last_id}, count=count, block=block_ms)
        output = []
        for _, entries in rows:
            for event_id, fields in entries:
                try:
                    output.append((event_id, json.loads(fields["payload"])))
                except (KeyError, json.JSONDecodeError):
                    continue
        return output
