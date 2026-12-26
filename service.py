from __future__ import annotations

import hmac
import hashlib
import asyncio
import json
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import agent_tools
import codegraph_agent as cg
from agent_runner import ChatCompletions
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from langgraph_runner import run_agent_langgraph
from memory_store import MemoryStore, scope_for_workspace
from pydantic import BaseModel, Field
from workspace_tools import WorkspaceTools
from conversation_store import ConversationStore, RedisConversationStore
from run_store import RedisRunStore
from repository_manager import RepositoryManager

app = FastAPI(title="CodeGraph Agent Service", version="1.0.0")
MAX_CONCURRENT = max(1, min(int(os.getenv("CODEGRAPH_MAX_CONCURRENT_RUNS", "2")), 16))
_slots = threading.BoundedSemaphore(MAX_CONCURRENT)
RUNS_DIR = Path(os.getenv("CODEGRAPH_RUNS_DIR", "projects/codegraph-agent/artifacts/service-runs"))


def _memory_store() -> MemoryStore:
    path = Path(os.getenv("CODEGRAPH_MEMORY_DB", str(RUNS_DIR / "memory.sqlite")))
    return MemoryStore(path)


def _conversation_store() -> ConversationStore:
    backend = os.getenv("CODEGRAPH_CONVERSATION_BACKEND", "sqlite").lower()
    if backend == "redis":
        return RedisConversationStore(os.getenv("CODEGRAPH_REDIS_URL", "redis://127.0.0.1:6379/0"))
    path = Path(os.getenv("CODEGRAPH_CONVERSATION_DB", str(RUNS_DIR / "conversations.sqlite")))
    return ConversationStore(path)


def _request_memory_scope(workspace_root: Path) -> str:
    # 以认证 Key 的指纹区分调用方，不保存或返回原始密钥。
    import hashlib
    configured_namespace = os.getenv("CODEGRAPH_MEMORY_NAMESPACE", "").strip()
    if configured_namespace:
        return scope_for_workspace(workspace_root, configured_namespace)
    token_hash = hashlib.sha256(os.getenv("CODEGRAPH_SERVICE_API_KEY", "").encode("utf-8")).hexdigest()
    return scope_for_workspace(workspace_root, token_hash)


class AgentRequest(BaseModel):
    task: str = Field(min_length=1, max_length=6000)
    conversation_id: str | None = Field(default=None, max_length=32)


class LogicGraphRequest(BaseModel):
    symbol_id: str = Field(min_length=1, max_length=500)
    direction: str = Field(default="both", pattern="^(calls|called_by|both)$")
    depth: int = Field(default=2, ge=1, le=4)
    node_limit: int = Field(default=60, ge=1, le=200)


class MemoryCreateRequest(BaseModel):
    kind: str = Field(pattern="^(preference|constraint|project_note|code_finding)$")
    subject: str = Field(min_length=1, max_length=300)
    content: str = Field(min_length=1, max_length=6000)
    source: str = Field(min_length=1, max_length=1000)
    reason: str = Field(min_length=1, max_length=1000)
    ttl_days: int | None = Field(default=None, ge=1, le=3650)
    supersedes_id: str | None = Field(default=None, max_length=100)


class AgentRunRequest(BaseModel):
    task: str = Field(min_length=1, max_length=6000)
    allow_writes: bool = False
    conversation_id: str | None = Field(default=None, max_length=32)
    repository_url: str | None = Field(default=None, max_length=300)
    commit: str | None = Field(default=None, max_length=100)
    publish_pull_request: bool = False
    base_branch: str = Field(default="main", pattern=r"^[A-Za-z0-9._/-]{1,80}$")
    allow_tests: bool = False
    test_dir: str | None = Field(default=None, max_length=200)
    test_docker_image: str | None = Field(default=None, max_length=300)


class ApprovalDecision(BaseModel):
    decision: str = Field(pattern="^(approve|reject)$")


@dataclass
class PendingApproval:
    approval_id: str
    path: str
    diff: str
    event: threading.Event = field(default_factory=threading.Event)
    decision: bool | None = None
    created_at: float = field(default_factory=time.time)


@dataclass
class AgentRun:
    run_id: str
    task: str
    allow_writes: bool
    conversation_id: str | None = None
    principal: str = ""
    repository_url: str | None = None
    commit: str | None = None
    publish_pull_request: bool = False
    base_branch: str = "main"
    allow_tests: bool = False
    test_dir: str | None = None
    test_docker_image: str | None = None
    workspace_info: dict[str, str] | None = None
    pull_request: dict[str, Any] | None = None
    delivery_error: str | None = None
    progress: list[dict[str, object]] = field(default_factory=list)
    progress_seq: int = 0
    status: str = "queued"
    answer: str = ""
    plan: dict[str, Any] | None = None
    plan_review: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    model_calls: int = 0
    tool_calls: int = 0
    usage: list[dict[str, Any]] = field(default_factory=list)
    pending: dict[str, PendingApproval] = field(default_factory=dict)
    lock: threading.RLock = field(default_factory=threading.RLock)


_runs: dict[str, AgentRun] = {}
_runs_lock = threading.RLock()
_run_pool = ThreadPoolExecutor(max_workers=MAX_CONCURRENT, thread_name_prefix="codegraph-agent")
_redis_run_store: RedisRunStore | None = None
_redis_run_store_lock = threading.Lock()
_redis_worker_threads: list[threading.Thread] = []


def _run_store() -> RedisRunStore | None:
    global _redis_run_store
    if os.getenv("CODEGRAPH_RUN_BACKEND", "memory").lower() != "redis":
        return None
    with _redis_run_store_lock:
        if _redis_run_store is None:
            _redis_run_store = RedisRunStore(
                os.getenv("CODEGRAPH_REDIS_URL", "redis://127.0.0.1:6379/0"))
        return _redis_run_store


def _persist_run(run: AgentRun) -> None:
    store = _run_store()
    if store is not None:
        row = _run_public(run)
        row["principal"] = run.principal
        store.save(row)


def _find_run(run_id: str) -> AgentRun | dict[str, Any] | None:
    with _runs_lock:
        run = _runs.get(run_id)
    store = _run_store()
    if store is not None:
        data = store.get(run_id)
        if data is not None:
            if run is not None and run.allow_writes:
                return run
            return data
    return run


def _agent_run_from_redis(data: dict[str, Any]) -> AgentRun:
    conversation_id = data.get("conversation_id")
    return AgentRun(
        str(data["run_id"]), str(data.get("task", "")),
        data.get("allow_writes", False) in {True, "True", "true"},
        None if conversation_id in {None, "None", ""} else str(conversation_id),
        str(data.get("principal", "")), status=str(data.get("status", "queued")),
        repository_url=data.get("repository_url"), commit=data.get("commit"),
        publish_pull_request=data.get("publish_pull_request", False) in {True, "True", "true"},
        base_branch=str(data.get("base_branch", "main")),
        allow_tests=data.get("allow_tests", False) in {True, "True", "true"},
        test_dir=data.get("test_dir"), test_docker_image=data.get("test_docker_image"),
        workspace_info=data.get("workspace_info"), pull_request=data.get("pull_request"),
        delivery_error=data.get("delivery_error"),
        answer=str(data.get("answer", "")), plan=data.get("plan"),
        plan_review=data.get("plan_review"), error=data.get("error"),
        model_calls=int(data.get("model_calls", 0)),
        tool_calls=int(data.get("tool_calls", 0)), usage=data.get("usage") or [])


def _redis_worker(store: RedisRunStore, consumer: str) -> None:
    def execute(stream_id: str, run_id: str) -> None:
        data = store.get(run_id)
        if data is None:
            store.acknowledge(stream_id)
            return
        if data.get("status") in {"completed", "error", "failed", "model_call_limit",
                                   "context_budget_exhausted", "stopped_without_answer"}:
            store.acknowledge(stream_id)
            return
        run = _agent_run_from_redis(data)
        with _runs_lock:
            _runs[run_id] = run
        heartbeat_stop = threading.Event()

        def heartbeat() -> None:
            while not heartbeat_stop.wait(30):
                try:
                    store.renew(consumer, stream_id)
                except Exception:
                    # A failed Redis heartbeat must not interrupt an in-flight agent run.
                    pass

        heartbeat_thread = threading.Thread(target=heartbeat, daemon=True,
                                            name=f"codegraph-lease-{run_id}")
        heartbeat_thread.start()
        try:
            _execute_hitl_run(run)
        finally:
            heartbeat_stop.set()
            heartbeat_thread.join(timeout=1)
            _persist_run(run)
            store.acknowledge(stream_id)

    for stream_id, run_id in store.reclaim_stale(consumer):
        execute(stream_id, run_id)
    next_reclaim = time.monotonic() + 30
    while True:
        item = store.dequeue(consumer, block_ms=1000)
        if item:
            execute(*item)
        if time.monotonic() >= next_reclaim:
            for stream_id, run_id in store.reclaim_stale(consumer):
                execute(stream_id, run_id)
            next_reclaim = time.monotonic() + 30


@app.on_event("startup")
def start_redis_workers() -> None:
    store = _run_store()
    if store is None or _redis_worker_threads:
        return
    store.ensure_queue()
    for number in range(MAX_CONCURRENT):
        consumer = f"{os.getpid()}-{number}-{uuid.uuid4().hex[:8]}"
        thread = threading.Thread(target=_redis_worker, args=(store, consumer),
                                  name=f"codegraph-redis-worker-{number}", daemon=True)
        thread.start()
        _redis_worker_threads.append(thread)


def _auth(value: str | None) -> str:
    expected = os.getenv("CODEGRAPH_SERVICE_API_KEY", "")
    if len(expected) < 24:
        raise HTTPException(status_code=503, detail="service authentication is not configured")
    token = value.removeprefix("Bearer ").strip() if value else ""
    if not token or not hmac.compare_digest(token, expected):
        raise HTTPException(status_code=401, detail="unauthorized")
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:32]


def _principal(authorization: str | None, user_id: str | None) -> str:
    token_principal = _auth(authorization)
    if user_id:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:@-]{0,99}", user_id):
            raise HTTPException(status_code=400, detail="invalid X-User-ID")
        return f"user:{user_id}"
    return f"token:{token_principal}"


def _conversation_context(conversation_id: str | None, principal: str) -> list[dict[str, str]]:
    if not conversation_id:
        return []
    if not re.fullmatch(r"[a-f0-9]{32}", conversation_id):
        raise HTTPException(status_code=422, detail="invalid conversation_id")
    try:
        return _conversation_store().context(conversation_id, principal)
    except KeyError:
        raise HTTPException(status_code=404, detail="conversation not found") from None


@app.get("/health")
def health() -> dict[str, object]:
    required = ["CODEGRAPH_WORKSPACE", "CODEGRAPH_INDEX", "CODEGRAPH_BASE_URL",
                "CODEGRAPH_API_KEY", "CODEGRAPH_MODEL"]
    return {"status": "ok", "agent_configured": all(os.getenv(key) for key in required),
            "write_tools_enabled": False,
            "test_tools_enabled": os.getenv("CODEGRAPH_SERVICE_ALLOW_TESTS", "false").lower() == "true",
            "planning_enabled": os.getenv("CODEGRAPH_PLANNING_ENABLED", "true").lower() == "true",
            "graph_ui_enabled": True, "long_term_memory_enabled": True,
            "web_write_enabled": (os.getenv("CODEGRAPH_SERVICE_ALLOW_WRITES", "false").lower() == "true"
                                  and len(os.getenv("CODEGRAPH_SERVICE_APPROVAL_KEY", "")) >= 32),
            "human_approval_configured": bool(os.getenv("CODEGRAPH_SERVICE_APPROVAL_KEY")),
            "max_concurrent_runs": MAX_CONCURRENT}


@app.post("/v1/agent/run")
def run_agent(payload: AgentRequest,
              authorization: str | None = Header(default=None),
              x_user_id: str | None = Header(default=None, alias="X-User-ID")) -> dict[str, object]:
    principal = _principal(authorization, x_user_id)
    conversation_context = _conversation_context(payload.conversation_id, principal)
    workspace_root = Path(os.getenv("CODEGRAPH_WORKSPACE", "")).resolve()
    index_path = Path(os.getenv("CODEGRAPH_INDEX", "")).resolve()
    if not workspace_root.is_dir() or not index_path.is_file():
        raise HTTPException(status_code=503, detail="workspace or index is unavailable")
    base_url = os.getenv("CODEGRAPH_BASE_URL", "")
    if urlparse(base_url).hostname not in {"localhost", "127.0.0.1", "::1"} and \
            os.getenv("CODEGRAPH_ALLOW_REMOTE_CODE_UPLOAD", "false").lower() != "true":
        raise HTTPException(status_code=503, detail="remote code upload is disabled")
    try:
        model_client = ChatCompletions(base_url, os.getenv("CODEGRAPH_API_KEY", ""),
                                       os.getenv("CODEGRAPH_MODEL", ""))
    except ValueError:
        raise HTTPException(status_code=503, detail="model provider configuration is invalid") from None
    if not _slots.acquire(blocking=False):
        raise HTTPException(status_code=429, detail="agent capacity is full")
    try:
        index = cg.load_index(index_path)
        if not cg.index_is_fresh(index):
            index = cg.build_index(workspace_root)
        run_id = uuid.uuid4().hex[:16]
        output = RUNS_DIR / run_id
        output.mkdir(parents=True, exist_ok=True)
        workspace = WorkspaceTools(workspace_root, index, allow_writes=False,
                                   allow_test_execution=False,
                                   trace_path=output / "workspace_trace.jsonl")
        memories = _memory_store()
        result = run_agent_langgraph(model_client, payload.task, index, workspace,
                                     report_dir=output,
                                     max_model_calls=min(int(os.getenv("CODEGRAPH_MAX_MODEL_CALLS", "12")), 30),
                                     max_tool_calls=min(int(os.getenv("CODEGRAPH_MAX_TOOL_CALLS", "24")), 40),
                                     memory_store=memories,
                                     memory_scope=_request_memory_scope(workspace_root),
                                     conversation_context=conversation_context,
                                     planning_enabled=os.getenv(
                                         "CODEGRAPH_PLANNING_ENABLED", "true").lower() == "true")
        if result["status"] != "completed":
            failure = result.get("failure") or {}
            raise HTTPException(status_code=502, detail={
                "message": "Agent run did not complete",
                "status": result.get("status", "unknown"),
                "model_calls": result.get("model_calls", 0),
                "tool_calls": result.get("tool_calls", 0),
                "error_type": failure.get("type"),
                "error": failure.get("message"),
                "hint": ("增加 CODEGRAPH_MAX_MODEL_CALLS（上限 30）或缩小任务范围。"
                         if result.get("status") == "model_call_limit" else None),
                "run_id": run_id,
            })
        if payload.conversation_id:
            _conversation_store().append_turn(payload.conversation_id, principal,
                                              payload.task, result["answer"], run_id)
        return {"run_id": run_id, "answer": result["answer"],
                "plan": result.get("plan", ""),
                "plan_review": result.get("plan_review"),
                "status": result["status"], "model_calls": result["model_calls"],
                "tool_calls": result["tool_calls"], "tool_events": result["tool_events"],
                "usage": result["usage"], "memory_ids": result.get("memory_ids", [])}
    finally:
        _slots.release()


def _run_public(run: AgentRun) -> dict[str, object]:
    with run.lock:
        pending = [{"approval_id": item.approval_id, "path": item.path,
                    "diff": item.diff, "created_at": item.created_at}
                   for item in run.pending.values() if not item.event.is_set()]
        return {"run_id": run.run_id, "status": run.status,
                "task": run.task, "allow_writes": run.allow_writes,
                "conversation_id": run.conversation_id,
                "repository_url": run.repository_url,
                "commit": run.commit,
                "branch": run.workspace_info.get("branch") if run.workspace_info else None,
                "workspace_info": run.workspace_info,
                "pull_request": run.pull_request,
                "delivery_error": run.delivery_error,
                "allow_tests": run.allow_tests,
                "test_dir": run.test_dir,
                "answer": run.answer, "plan": run.plan,
                "plan_review": run.plan_review, "error": run.error,
                "model_calls": run.model_calls, "tool_calls": run.tool_calls,
                "usage": run.usage, "pending_approvals": pending}


def _progress(run: AgentRun, event: str, **payload: object) -> None:
    with run.lock:
        run.progress_seq += 1
        item = {"seq": run.progress_seq, "event": event,
                "timestamp": time.time(), **payload}
        run.progress.append(item)
        if len(run.progress) > 200:
            del run.progress[:-200]
        store = _run_store()
        if store is not None:
            store.append_event(run.run_id, item)
            _persist_run(run)


def _execute_hitl_run(run: AgentRun) -> None:
    with run.lock:
        run.status = "running"
    _progress(run, "run_started", status="running")
    workspace_root = Path(os.getenv("CODEGRAPH_WORKSPACE", "")).resolve()
    index_path = Path(os.getenv("CODEGRAPH_INDEX", "")).resolve()
    repository_manager = RepositoryManager(os.getenv(
        "CODEGRAPH_WORKSPACES_DIR", str(RUNS_DIR / "workspaces")))
    try:
        if run.repository_url:
            _progress(run, "repository_clone_started", repository_url=run.repository_url,
                      commit=run.commit)
            run.workspace_info = repository_manager.clone_worktree(
                run.run_id, run.repository_url, run.commit)
            workspace_root = Path(run.workspace_info["worktree"])
            index = cg.build_index(workspace_root)
            (RUNS_DIR / run.run_id).mkdir(parents=True, exist_ok=True)
            run.workspace_info["index"] = str(RUNS_DIR / run.run_id / "index.json")
            cg.save_index(index, run.workspace_info["index"])
            _progress(run, "repository_worktree_ready",
                      branch=run.workspace_info["branch"], workspace=str(workspace_root))
        else:
            if not workspace_root.is_dir() or not index_path.is_file():
                raise RuntimeError("workspace or index is unavailable")
            index = cg.load_index(index_path)
        _progress(run, "workspace_loaded")
        base_url = os.getenv("CODEGRAPH_BASE_URL", "")
        if urlparse(base_url).hostname not in {"localhost", "127.0.0.1", "::1"} and \
                os.getenv("CODEGRAPH_ALLOW_REMOTE_CODE_UPLOAD", "false").lower() != "true":
            raise RuntimeError("remote code upload is disabled")
        model_client = ChatCompletions(base_url, os.getenv("CODEGRAPH_API_KEY", ""),
                                       os.getenv("CODEGRAPH_MODEL", ""))
        if not run.repository_url and not cg.index_is_fresh(index):
            index = cg.build_index(workspace_root)
        output = RUNS_DIR / run.run_id
        output.mkdir(parents=True, exist_ok=True)

        def request_approval(path: str, diff: str) -> bool:
            approval_id = uuid.uuid4().hex
            item = PendingApproval(approval_id=approval_id, path=path, diff=diff)
            with run.lock:
                run.pending[approval_id] = item
                run.status = "awaiting_approval"
            _progress(run, "approval_required", approval_id=approval_id, path=path)
            accepted = item.event.wait(timeout=300)
            with run.lock:
                run.pending.pop(approval_id, None)
                if run.status == "awaiting_approval":
                    run.status = "running"
            return bool(accepted and item.decision)

        workspace = WorkspaceTools(
            workspace_root, index, allow_writes=run.allow_writes,
            allowed_test_dirs={run.test_dir} if run.test_dir else set(),
            allow_test_execution=run.allow_tests,
            test_runner="docker" if run.allow_tests else "host",
            test_docker_image=run.test_docker_image,
            approval_callback=request_approval if run.allow_writes else None,
            trace_path=output / "workspace_trace.jsonl")
        memory = _memory_store()
        result = run_agent_langgraph(
            model_client, run.task, index, workspace, allow_writes=run.allow_writes,
            allow_tests=run.allow_tests, report_dir=output,
            max_model_calls=min(int(os.getenv("CODEGRAPH_MAX_MODEL_CALLS", "12")), 30),
            max_tool_calls=min(int(os.getenv("CODEGRAPH_MAX_TOOL_CALLS", "24")), 100),
            memory_store=memory, memory_scope=_request_memory_scope(workspace_root),
            conversation_context=(_conversation_store().context(run.conversation_id, run.principal)
                                  if run.conversation_id else []),
            progress_callback=lambda event, **payload: _progress(run, event, **payload),
            planning_enabled=os.getenv("CODEGRAPH_PLANNING_ENABLED", "true").lower() == "true")
        with run.lock:
            run.status = result.get("status", "error")
            run.answer = result.get("answer", "")
            run.plan = result.get("plan")
            run.plan_review = result.get("plan_review")
            run.error = result.get("failure")
            run.model_calls = result.get("model_calls", 0)
            run.tool_calls = result.get("tool_calls", 0)
            run.usage = result.get("usage", [])
            _progress(run, "run_finished", status=run.status,
                      model_calls=run.model_calls, tool_calls=run.tool_calls)
        if result.get("status") == "completed" and run.conversation_id:
            try:
                _conversation_store().append_turn(run.conversation_id, run.principal,
                                                  run.task, result.get("answer", ""), run.run_id)
            except Exception as exc:  # noqa: BLE001 - conversation persistence is post-run delivery
                run.delivery_error = f"conversation_save_failed: {type(exc).__name__}"
                _progress(run, "conversation_save_failed", error=run.delivery_error)
        if result.get("status") == "completed" and run.publish_pull_request:
            try:
                _progress(run, "pull_request_publish_started", branch=run.workspace_info["branch"])
                run.pull_request = repository_manager.publish_pull_request(
                    run.workspace_info, base=run.base_branch)
                _progress(run, "pull_request_published", **run.pull_request)
            except Exception as exc:  # noqa: BLE001 - PR delivery is separate from agent execution
                run.delivery_error = f"pull_request_publish_failed: {type(exc).__name__}"
                _progress(run, "pull_request_publish_failed", error=run.delivery_error)
            _persist_run(run)
    except Exception as exc:  # noqa: BLE001 - retain a bounded run-level error
        with run.lock:
            run.status = "error"
            run.error = {"type": type(exc).__name__, "message": str(exc)[:500]}
        _progress(run, "run_finished", status="error", error=str(exc)[:300])


@app.post("/v1/agent/conversations")
def create_conversation(authorization: str | None = Header(default=None),
                        x_user_id: str | None = Header(default=None,
                                                       alias="X-User-ID")) -> dict[str, object]:
    principal = _principal(authorization, x_user_id)
    return _conversation_store().create(principal)


@app.get("/v1/agent/conversations/{conversation_id}")
def get_conversation(conversation_id: str,
                     authorization: str | None = Header(default=None),
                     x_user_id: str | None = Header(default=None,
                                                    alias="X-User-ID")) -> dict[str, object]:
    principal = _principal(authorization, x_user_id)
    try:
        return _conversation_store().get(conversation_id, principal)
    except KeyError:
        raise HTTPException(status_code=404, detail="conversation not found") from None


@app.post("/v1/agent/runs", status_code=202)
def start_agent_run(payload: AgentRunRequest,
                    authorization: str | None = Header(default=None),
                    x_user_id: str | None = Header(default=None,
                                                   alias="X-User-ID")) -> dict[str, object]:
    principal = _principal(authorization, x_user_id)
    if payload.publish_pull_request and not payload.repository_url:
        raise HTTPException(status_code=422, detail="publish_pull_request requires repository_url")
    if payload.publish_pull_request and not payload.allow_writes:
        raise HTTPException(status_code=422, detail="publish_pull_request requires allow_writes=true")
    if payload.allow_tests:
        if os.getenv("CODEGRAPH_SERVICE_ALLOW_TESTS", "false").lower() != "true":
            raise HTTPException(status_code=403, detail="web test execution is disabled by the service administrator")
        if not payload.test_dir or not payload.test_docker_image:
            raise HTTPException(status_code=422, detail="allow_tests requires test_dir and test_docker_image")
        if not payload.repository_url:
            raise HTTPException(status_code=422, detail="web tests require a per-run repository workspace")
    if payload.repository_url:
        try:
            RepositoryManager.validate_url(payload.repository_url)
            RepositoryManager.validate_server_token_scope(payload.repository_url)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from None
    if payload.conversation_id:
        _conversation_context(payload.conversation_id, principal)
    server_write_enabled = os.getenv("CODEGRAPH_SERVICE_ALLOW_WRITES", "false").lower() == "true"
    if payload.allow_writes and not server_write_enabled:
        raise HTTPException(status_code=403,
                            detail="web write access is disabled by the local service administrator")
    approval_secret = os.getenv("CODEGRAPH_SERVICE_APPROVAL_KEY", "")
    if payload.allow_writes and len(approval_secret) < 32:
        raise HTTPException(status_code=503,
                            detail="a separate human approval key of at least 32 characters is required")
    service_secret = os.getenv("CODEGRAPH_SERVICE_API_KEY", "")
    if payload.allow_writes and hmac.compare_digest(approval_secret, service_secret):
        raise HTTPException(status_code=503,
                            detail="human approval key must differ from the service API key")
    with _runs_lock:
        if len(_runs) >= 500:
            raise HTTPException(status_code=429, detail="too many retained agent runs")
        run = AgentRun(uuid.uuid4().hex[:16], payload.task, payload.allow_writes,
                       payload.conversation_id, principal, payload.repository_url,
                       payload.commit, payload.publish_pull_request, payload.base_branch,
                       payload.allow_tests, payload.test_dir, payload.test_docker_image)
        _runs[run.run_id] = run
    _persist_run(run)
    store = _run_store()
    if store is not None and not run.allow_writes:
        store.enqueue(run.run_id)
        _progress(run, "task_queued", backend="redis_stream")
    else:
        _run_pool.submit(_execute_hitl_run, run)
    return {"run_id": run.run_id, "status": run.status,
            "allow_writes": run.allow_writes}


@app.get("/v1/agent/runs/{run_id}")
def get_agent_run(run_id: str,
                  authorization: str | None = Header(default=None),
                  x_user_id: str | None = Header(default=None,
                                                 alias="X-User-ID")) -> dict[str, object]:
    principal = _principal(authorization, x_user_id)
    run = _find_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="run not found")
    owner = run.get("principal") if isinstance(run, dict) else run.principal
    if owner != principal:
        raise HTTPException(status_code=404, detail="run not found")
    return run if isinstance(run, dict) else _run_public(run)


@app.get("/v1/agent/runs/{run_id}/events")
async def stream_agent_events(run_id: str,
                              authorization: str | None = Header(default=None),
                              x_user_id: str | None = Header(default=None,
                                                             alias="X-User-ID")) -> StreamingResponse:
    principal = _principal(authorization, x_user_id)
    run = _find_run(run_id)
    if run is None or (run.get("principal") != principal if isinstance(run, dict)
                       else run.principal != principal):
        raise HTTPException(status_code=404, detail="run not found")

    async def events():
        store = _run_store()
        if store is not None:
            last_id = "0-0"
            while True:
                rows = await asyncio.to_thread(store.events_after, run_id, last_id, block_ms=1000)
                for event_id, item in rows:
                    last_id = event_id
                    yield f"id: {event_id}\ndata: {json.dumps(item, ensure_ascii=False)}\n\n"
                state = await asyncio.to_thread(store.get, run_id) or {}
                if state.get("status") not in {"queued", "running", "awaiting_approval"}:
                    break
            return
        sent = 0
        while True:
            with run.lock:
                pending = [item for item in run.progress if int(item["seq"]) > sent]
                status = run.status
            for item in pending:
                sent = int(item["seq"])
                yield f"id: {sent}\ndata: {json.dumps(item, ensure_ascii=False)}\n\n"
            if status not in {"queued", "running", "awaiting_approval"}:
                break
            await asyncio.sleep(0.5)

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


@app.post("/v1/agent/runs/{run_id}/approvals/{approval_id}")
def decide_agent_approval(run_id: str, approval_id: str, payload: ApprovalDecision,
                          authorization: str | None = Header(default=None),
                          approval_key: str | None = Header(default=None,
                                                            alias="X-Human-Approval-Key"),
                          x_user_id: str | None = Header(default=None,
                                                         alias="X-User-ID")) -> dict[str, object]:
    principal = _principal(authorization, x_user_id)
    expected = os.getenv("CODEGRAPH_SERVICE_APPROVAL_KEY", "")
    service_secret = os.getenv("CODEGRAPH_SERVICE_API_KEY", "")
    if (len(expected) < 32 or hmac.compare_digest(expected, service_secret)
            or not approval_key
            or not hmac.compare_digest(approval_key, expected)):
        raise HTTPException(status_code=401, detail="human approval authentication failed")
    run = _find_run(run_id)
    if run is None or not isinstance(run, AgentRun) or run.principal != principal:
        raise HTTPException(status_code=404, detail="run not found")
    with run.lock:
        item = run.pending.get(approval_id)
        if item is None or item.event.is_set():
            raise HTTPException(status_code=404, detail="pending approval not found")
        item.decision = payload.decision == "approve"
        item.event.set()
    return {"run_id": run_id, "approval_id": approval_id,
            "decision": payload.decision, "recorded": True}


@app.post("/v1/graph")
def code_logic_graph(payload: LogicGraphRequest,
                     authorization: str | None = Header(default=None)) -> dict[str, object]:
    _auth(authorization)
    workspace_root = Path(os.getenv("CODEGRAPH_WORKSPACE", "")).resolve()
    index_path = Path(os.getenv("CODEGRAPH_INDEX", "")).resolve()
    if not workspace_root.is_dir() or not index_path.is_file():
        raise HTTPException(status_code=503, detail="workspace or index is unavailable")
    index = cg.load_index(index_path)
    if not cg.index_is_fresh(index):
        index = cg.build_index(workspace_root)
    result = agent_tools.build_logic_graph(
        index, payload.symbol_id, direction=payload.direction,
        depth=payload.depth, node_limit=payload.node_limit)
    if not result.get("ok"):
        if result.get("error") == "unknown_symbol":
            raise HTTPException(status_code=404, detail="symbol not found in current index")
        raise HTTPException(status_code=422, detail="logic graph request is invalid")
    return result


@app.get("/v1/memory")
def list_memory(query: str = "", limit: int = 20,
                authorization: str | None = Header(default=None)) -> dict[str, object]:
    _auth(authorization)
    workspace_root = Path(os.getenv("CODEGRAPH_WORKSPACE", "")).resolve()
    if not workspace_root.is_dir():
        raise HTTPException(status_code=503, detail="workspace is unavailable")
    store = _memory_store()
    scope = _request_memory_scope(workspace_root)
    try:
        memories = (store.recall(scope=scope, query=query, limit=min(limit, 20))
                    if query else store.list(scope=scope, limit=min(max(limit, 1), 100)))
    except ValueError:
        raise HTTPException(status_code=422, detail="memory query or limit is invalid") from None
    return {"memories": memories, "scope": scope, "persistent": True}


@app.post("/v1/memory")
def create_memory(payload: MemoryCreateRequest,
                  authorization: str | None = Header(default=None),
                  confirmation: str | None = Header(default=None,
                                                     alias="X-Memory-Confirmation")) -> dict[str, object]:
    _auth(authorization)
    if confirmation != "SAVE":
        raise HTTPException(status_code=403, detail="explicit SAVE confirmation is required")
    workspace_root = Path(os.getenv("CODEGRAPH_WORKSPACE", "")).resolve()
    if not workspace_root.is_dir():
        raise HTTPException(status_code=503, detail="workspace is unavailable")
    try:
        item = _memory_store().add(
            scope=_request_memory_scope(workspace_root), kind=payload.kind,
            subject=payload.subject, content=payload.content, source=payload.source,
            reason=payload.reason, ttl_days=payload.ttl_days,
            supersedes_id=payload.supersedes_id, confirm=True)
    except (ValueError, PermissionError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return {"memory": item, "saved": True}


@app.delete("/v1/memory/{memory_id}")
def withdraw_memory(memory_id: str,
                    authorization: str | None = Header(default=None),
                    confirmation: str | None = Header(default=None,
                                                     alias="X-Memory-Confirmation")) -> dict[str, object]:
    _auth(authorization)
    if confirmation != "REMOVE":
        raise HTTPException(status_code=403, detail="explicit REMOVE confirmation is required")
    try:
        item = _memory_store().withdraw(memory_id, reason="user requested removal", confirm=True)
    except ValueError:
        raise HTTPException(status_code=404, detail="active memory not found") from None
    return {"memory": item, "removed": True}


@app.get("/v1/memory/{memory_id}/events")
def memory_events(memory_id: str, limit: int = 100,
                  authorization: str | None = Header(default=None)) -> dict[str, object]:
    _auth(authorization)
    if not 1 <= limit <= 500:
        raise HTTPException(status_code=422, detail="invalid memory event limit")
    workspace_root = Path(os.getenv("CODEGRAPH_WORKSPACE", "")).resolve()
    if not workspace_root.is_dir():
        raise HTTPException(status_code=503, detail="workspace is unavailable")
    store = _memory_store()
    row = store.get(memory_id)
    if row is None or row["scope"] != _request_memory_scope(workspace_root):
        raise HTTPException(status_code=404, detail="memory not found")
    return {"events": store.events(memory_id, limit=limit)}


FRONTEND_DIR = Path(__file__).resolve().parent / "frontend"
app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")
