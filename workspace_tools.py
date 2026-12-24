"""供主机 Agent 运行支撑层使用的、受工作区约束且可审计的编码工具。

工具不接受 Shell 命令或任意工作区路径。创建 ``WorkspaceTools`` 时由主机固定工作区根目录和测试白名单。
运行仓库测试会执行仓库代码，因此只应在明确批准的工作区使用。
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any

import codegraph_agent as cg
from agent_tools import inspect_symbol, trace_symbol
from sandbox_runtime import DockerSandbox, SandboxPolicy

MAX_READ_BYTES = 256_000
MAX_REPLACE_BYTES = 128_000
MAX_WRITE_BYTES = 256_000
MAX_SEARCH_RESULTS = 50
MAX_OUTPUT_CHARS = 20_000


def sha256(text: bytes) -> str:
    return hashlib.sha256(text).hexdigest()


class WorkspaceTools:
    """根目录固定的工具适配器；模型不能更改根目录或测试命令。"""

    def __init__(self, root: str | Path, index: dict[str, Any], *,
                 allowed_test_dirs: set[str] | None = None,
                 allow_writes: bool = False, allow_test_execution: bool = False,
                 test_runner: str = "host", test_docker_image: str | None = None,
                 approval_callback: Callable[[str, str], bool] | None = None,
                 trace_path: str | Path | None = None,
                 command_timeout: int = 45):
        self.root = Path(root).resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError("workspace root must be a directory")
        if Path(index["root"]).resolve() != self.root:
            raise ValueError("index root must match the fixed workspace root")
        if type(command_timeout) is not int or not 1 <= command_timeout <= 120:
            raise ValueError("command_timeout must be 1..120 seconds")
        if test_runner not in {"host", "docker"}:
            raise ValueError("test_runner must be host or docker")
        if test_runner == "docker":
            if (not isinstance(test_docker_image, str)
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,200}", test_docker_image)):
                raise ValueError("docker test runner requires a fixed image name")
            if "," in str(self.root):
                raise ValueError("docker bind mount path cannot contain a comma")
            self.sandbox_policy = SandboxPolicy(test_docker_image)
        else:
            self.sandbox_policy = None
        self.index = index
        self.allowed_test_dirs: set[str] = set()
        for test_dir in allowed_test_dirs or set():
            resolved = self._path(test_dir, expected_kind="directory")
            self.allowed_test_dirs.add(resolved.relative_to(self.root).as_posix())
        # 这些能力由主机控制，不是模型可以选择的工具参数。
        self.allow_writes = allow_writes
        self.allow_test_execution = allow_test_execution
        self.approval_callback = approval_callback
        self.command_timeout = command_timeout
        self.test_runner = test_runner
        self.test_docker_image = test_docker_image
        self.trace_path = Path(trace_path).resolve() if trace_path else None
        self._lock = threading.RLock()

    def _path(self, relative: str, *, must_exist: bool = True,
              expected_kind: str = "file") -> Path:
        if not isinstance(relative, str) or not relative.strip() or "\x00" in relative:
            raise ValueError("invalid_relative_path")
        candidate_rel = PurePosixPath(relative.replace("\\", "/"))
        win = Path(relative)
        if candidate_rel.is_absolute() or win.is_absolute() or win.drive or ".." in candidate_rel.parts:
            raise ValueError("path_must_stay_inside_workspace")
        if any(part.startswith(".") or part in cg.DEFAULT_IGNORES or
               part.lower().endswith((".pem", ".key", ".p12", ".pfx", ".secret")) or
               part.lower().startswith(".env") for part in candidate_rel.parts):
            raise ValueError("hidden_or_sensitive_paths_are_not_allowed")
        candidate = self.root.joinpath(*candidate_rel.parts)
        # 拒绝路径中的所有符号链接，包括指回工作区内部的链接。
        current = self.root
        for part in candidate_rel.parts:
            current = current / part
            if current.is_symlink():
                raise ValueError("symlink_paths_are_not_allowed")
        resolved = candidate.resolve(strict=must_exist)
        if os.path.commonpath([str(self.root), str(resolved)]) != str(self.root):
            raise ValueError("path_must_stay_inside_workspace")
        if must_exist and expected_kind == "file" and not resolved.is_file():
            raise ValueError("path_must_be_a_file")
        if must_exist and expected_kind == "directory" and not resolved.is_dir():
            raise ValueError("path_must_be_a_directory")
        return resolved

    @staticmethod
    def _read_bytes(path: Path, limit: int = MAX_READ_BYTES) -> bytes:
        if path.stat().st_size > limit:
            raise ValueError("file_exceeds_read_limit")
        return path.read_bytes()

    def refresh_index(self) -> bool:
        """当源码在上次索引后发生变化时，重建内存中的调用图。"""
        if cg.index_is_fresh(self.index):
            return False
        self.index = cg.build_index(self.root)
        return True

    def _trace(self, call_id: str | None, name: str, args: dict[str, Any],
               result: dict[str, Any], elapsed_ms: float, *, phase: str) -> None:
        if not self.trace_path:
            return
        # 不将源码、补丁、密钥或完整工具响应写入轨迹文件。
        safe_args = {k: v for k, v in args.items()
                     if k in {"path", "test_dir", "expected_sha256", "direction", "depth"}}
        if isinstance(args.get("query"), str):
            query = args["query"]
            safe_args["query"] = {"sha256": sha256(query.encode("utf-8")),
                                  "chars": len(query)}
        for key in ("old", "new"):
            if key in args:
                value = args[key]
                safe_args[key] = {"sha256": sha256(value.encode("utf-8")) if isinstance(value, str) else None,
                                  "chars": len(value) if isinstance(value, str) else None}
        if isinstance(args.get("content"), str):
            value = args["content"]
            safe_args["content"] = {"sha256": sha256(value.encode("utf-8")),
                                    "chars": len(value)}
        event = {"phase": phase, "call_id": call_id, "tool": name, "arguments": safe_args,
                 "ok": result.get("ok") is True if phase == "completed" else None,
                 "error": result.get("error") if phase == "completed" else None,
                 "elapsed_ms": round(elapsed_ms, 2)}
        self.trace_path.parent.mkdir(parents=True, exist_ok=True)
        with self.trace_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(event, ensure_ascii=False) + "\n")

    def _read_file(self, path: str) -> dict[str, Any]:
        target = self._path(path)
        raw = self._read_bytes(target)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("gbk", errors="replace")
        text, redacted_count = cg.redact_text(text)
        return {"ok": True, "path": target.relative_to(self.root).as_posix(),
                "sha256": sha256(raw), "text": text,
                "redacted_secret_count": redacted_count}

    def _search_text(self, query: str, limit: int = 10) -> dict[str, Any]:
        if not isinstance(query, str) or not 1 <= len(query.strip()) <= 300:
            raise ValueError("invalid_query")
        if type(limit) is not int or not 1 <= limit <= MAX_SEARCH_RESULTS:
            raise ValueError("invalid_limit")
        terms = list(dict.fromkeys(cg._tokens(query)))
        if not terms:
            raise ValueError("query_has_no_searchable_terms")
        hits = []
        for path in cg._source_paths(self.root, max_file_bytes=MAX_READ_BYTES):
            try:
                raw = self._read_bytes(path)
                try:
                    source = raw.decode("utf-8")
                except UnicodeDecodeError:
                    source = raw.decode("gbk", errors="replace")
                source, redacted_count = cg.redact_text(source)
            except (OSError, UnicodeDecodeError, ValueError):
                continue
            lines = source.splitlines()
            for i, line in enumerate(lines, 1):
                matched = [term for term in terms if term in cg._tokens(line)]
                if matched:
                    hits.append({"path": path.relative_to(self.root).as_posix(), "line": i,
                                 "matched_terms": matched, "text": line[:500],
                                 "redacted_secret_count_in_file": redacted_count})
                    if len(hits) >= MAX_SEARCH_RESULTS:
                        break
            if len(hits) >= MAX_SEARCH_RESULTS:
                break
        return {"ok": True, "query": query, "results": hits[:limit],
                "truncated": len(hits) >= MAX_SEARCH_RESULTS}

    def _preview_replace(self, path: str, old: str, new: str,
                         expected_sha256: str) -> tuple[dict[str, Any], Path | None, bytes | None]:
        target = self._path(path)
        original = self._read_bytes(target, MAX_REPLACE_BYTES)
        current_hash = sha256(original)
        if not isinstance(expected_sha256, str) or current_hash != expected_sha256:
            return {"ok": False, "error": "stale_file_hash", "current_sha256": current_hash}, target, original
        if not isinstance(old, str) or not old or not isinstance(new, str):
            raise ValueError("old_must_be_nonempty_and_old_new_must_be_text")
        if len(old.encode("utf-8")) > MAX_REPLACE_BYTES or len(new.encode("utf-8")) > MAX_REPLACE_BYTES:
            raise ValueError("replacement_exceeds_limit")
        try:
            text = original.decode("utf-8")
            encoding = "utf-8"
        except UnicodeDecodeError:
            text = original.decode("gbk")
            encoding = "gbk"
        occurrences = text.count(old)
        if occurrences != 1:
            return {"ok": False, "error": "old_text_must_match_exactly_once",
                    "occurrences": occurrences, "current_sha256": current_hash}, target, original
        updated = text.replace(old, new, 1)
        updated_bytes = updated.encode(encoding)
        diff = "\n".join(difflib.unified_diff(
            text.splitlines(), updated.splitlines(), fromfile=f"a/{path}",
            tofile=f"b/{path}", lineterm=""))
        if len(diff) > MAX_OUTPUT_CHARS:
            raise ValueError("diff_exceeds_output_limit")
        return {"ok": True, "path": path, "old_sha256": current_hash,
                "new_sha256": sha256(updated_bytes), "diff": diff}, target, original

    def _apply_replace(self, path: str, old: str, new: str,
                       expected_sha256: str) -> dict[str, Any]:
        with self._lock:
            preview, target, original = self._preview_replace(path, old, new, expected_sha256)
            if not preview.get("ok"):
                return preview
            if self.approval_callback is None:
                return {"ok": False, "error": "patch_approval_callback_required"}
            try:
                approved = self.approval_callback(path, preview["diff"])
            except Exception:  # noqa: BLE001 - approval callback errors must fail closed
                approved = False
            if not approved:
                return {"ok": False, "error": "patch_rejected_by_host",
                        "old_sha256": preview["old_sha256"]}
            # 原子替换前再次检查比较并交换的前置条件。
            if target is None or original is None or sha256(target.read_bytes()) != expected_sha256:
                return {"ok": False, "error": "stale_file_hash"}
            try:
                text = original.decode("utf-8")
                encoding = "utf-8"
            except UnicodeDecodeError:
                text = original.decode("gbk")
                encoding = "gbk"
            updated_bytes = text.replace(old, new, 1).encode(encoding)
            temporary = None
            try:
                with tempfile.NamedTemporaryFile("wb", dir=target.parent,
                                                 prefix=target.name + ".", suffix=".tmp",
                                                 delete=False) as stream:
                    temporary = Path(stream.name)
                    stream.write(updated_bytes)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.chmod(temporary, stat.S_IMODE(target.stat().st_mode))
                os.replace(temporary, target)
            finally:
                if temporary and temporary.exists():
                    temporary.unlink()
            return {k: v for k, v in preview.items() if k != "diff"} | {"applied": True}

    @staticmethod
    def _source_encoding(raw: bytes) -> tuple[str, str]:
        try:
            return raw.decode("utf-8"), "utf-8"
        except UnicodeDecodeError:
            return raw.decode("gbk"), "gbk"

    def _atomic_replace_bytes(self, target: Path, original: bytes, updated: bytes) -> None:
        """同目录临时文件加原子替换，保留已有文件的权限位。"""
        temporary = None
        try:
            with tempfile.NamedTemporaryFile("wb", dir=target.parent,
                                             prefix=target.name + ".", suffix=".tmp",
                                             delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(updated)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, stat.S_IMODE(target.stat().st_mode))
            # 再核对 CAS 前置条件，拒绝覆盖审批期间的外部修改。
            if sha256(target.read_bytes()) != sha256(original):
                raise ValueError("stale_file_hash")
            os.replace(temporary, target)
        finally:
            if temporary and temporary.exists():
                temporary.unlink()

    def _write_file(self, path: str, content: str,
                    expected_sha256: str) -> dict[str, Any]:
        """整文件替换，需要调用方提供读取时的 SHA-256 和主机确认。"""
        with self._lock:
            target = self._path(path)
            original = self._read_bytes(target, MAX_WRITE_BYTES)
            current_hash = sha256(original)
            if not isinstance(expected_sha256, str) or current_hash != expected_sha256:
                return {"ok": False, "error": "stale_file_hash",
                        "current_sha256": current_hash}
            if not isinstance(content, str):
                raise TypeError("content_must_be_text")
            if len(content.encode("utf-8")) > MAX_WRITE_BYTES:
                raise ValueError("content_exceeds_write_limit")
            old_text, encoding = self._source_encoding(original)
            updated = content.encode(encoding)
            diff = "\n".join(difflib.unified_diff(
                old_text.splitlines(), content.splitlines(), fromfile=f"a/{path}",
                tofile=f"b/{path}", lineterm=""))
            if len(diff) > MAX_OUTPUT_CHARS:
                raise ValueError("diff_exceeds_output_limit")
            if self.approval_callback is None:
                return {"ok": False, "error": "patch_approval_callback_required"}
            try:
                approved = self.approval_callback(path, diff)
            except Exception:  # noqa: BLE001 - approval callback errors must fail closed
                approved = False
            if not approved:
                return {"ok": False, "error": "patch_rejected_by_host",
                        "old_sha256": current_hash}
            self._atomic_replace_bytes(target, original, updated)
            return {"ok": True, "applied": True, "path": path,
                    "old_sha256": current_hash, "new_sha256": sha256(updated),
                    "bytes_written": len(updated)}

    def _create_file(self, path: str, content: str) -> dict[str, Any]:
        """原子创建一个新文件，不覆盖已存在文件。"""
        if not isinstance(content, str):
            raise TypeError("content_must_be_text")
        encoded = content.encode("utf-8")
        if not encoded or len(encoded) > MAX_WRITE_BYTES:
            raise ValueError("new_file_content_must_be_1_to_256000_bytes")
        with self._lock:
            target = self._path(path, must_exist=False)
            if not target.parent.is_dir():
                raise ValueError("parent_directory_must_exist")
            if target.exists():
                return {"ok": False, "error": "file_already_exists",
                        "current_sha256": sha256(self._read_bytes(target, MAX_WRITE_BYTES))}
            diff = "\n".join(difflib.unified_diff(
                [], content.splitlines(), fromfile="/dev/null", tofile=f"b/{path}",
                lineterm=""))
            if len(diff) > MAX_OUTPUT_CHARS:
                raise ValueError("diff_exceeds_output_limit")
            if self.approval_callback is None:
                return {"ok": False, "error": "patch_approval_callback_required"}
            try:
                approved = self.approval_callback(path, diff)
            except Exception:  # noqa: BLE001 - approval callback errors must fail closed
                approved = False
            if not approved:
                return {"ok": False, "error": "patch_rejected_by_host"}
            temporary = None
            try:
                # 临时文件准备完成后，再用排他 hard-link 发布目标文件。
                # 若审批期间目标路径被创建，hard-link 会失败而不会覆盖它。
                with tempfile.NamedTemporaryFile("wb", dir=target.parent,
                                                 prefix=target.name + ".", suffix=".tmp",
                                                 delete=False) as stream:
                    temporary = Path(stream.name)
                    stream.write(encoded)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.link(temporary, target)
            except FileExistsError:
                return {"ok": False, "error": "file_already_exists"}
            finally:
                if temporary and temporary.exists():
                    temporary.unlink()
            return {"ok": True, "created": True, "path": path,
                    "sha256": sha256(encoded), "bytes_written": len(encoded)}

    def _run_tests(self, test_dir: str) -> dict[str, Any]:
        if not self.allow_test_execution:
            return {"ok": False, "error": "test_execution_not_approved_by_host"}
        if test_dir not in self.allowed_test_dirs:
            return {"ok": False, "error": "test_directory_not_allowlisted"}
        self._path(test_dir, expected_kind="directory")
        docker_cidfile = None
        if self.test_runner == "docker":
            with tempfile.NamedTemporaryFile("w", suffix=".cid", delete=False,
                                             encoding="ascii") as stream:
                docker_cidfile = Path(stream.name)
            docker_cidfile.unlink(missing_ok=True)
            sandbox = DockerSandbox(self.sandbox_policy,
                                    timeout_seconds=self.command_timeout,
                                    output_limit=MAX_OUTPUT_CHARS,
                                    runner=subprocess.run)
            return sandbox.run(self.root, test_dir, docker_cidfile)
        else:
            # Host 模式的命令固定且 shell=False，但测试代码拥有当前用户权限。
            argv = [sys.executable, "-B", "-m", "unittest", "discover", "-s", test_dir, "-v"]
        try:
            proc = subprocess.run(argv, cwd=self.root if self.test_runner == "host" else None,
                                  shell=False, capture_output=True,
                                  text=True, timeout=self.command_timeout, check=False)
        except subprocess.TimeoutExpired as exc:
            cleanup = "not_required"
            if docker_cidfile is not None:
                cleanup = "container_id_unavailable"
                try:
                    container_id = docker_cidfile.read_text(encoding="ascii").strip()
                    if re.fullmatch(r"[a-fA-F0-9]{12,64}", container_id):
                        cleanup_proc = subprocess.run(
                            ["docker", "rm", "--force", container_id], shell=False,
                            capture_output=True, text=True, timeout=10, check=False)
                        cleanup = "removed" if cleanup_proc.returncode == 0 else "failed"
                except (OSError, UnicodeError, subprocess.TimeoutExpired):
                    cleanup = "failed"
            return {"ok": False, "error": "test_timeout", "timeout_seconds": self.command_timeout,
                    "stdout": str(exc.stdout or "")[-MAX_OUTPUT_CHARS:],
                    "stderr": str(exc.stderr or "")[-MAX_OUTPUT_CHARS:],
                    "container_cleanup": cleanup}
        finally:
            if docker_cidfile is not None:
                docker_cidfile.unlink(missing_ok=True)
        return {"ok": proc.returncode == 0, "exit_code": proc.returncode,
                "stdout": proc.stdout[-MAX_OUTPUT_CHARS:],
                "stderr": proc.stderr[-MAX_OUTPUT_CHARS:], "argv": argv,
                "runner": self.test_runner,
                "sandbox_note": ("container has no network and read-only workspace mount"
                                 if self.test_runner == "docker" else
                                 "test process uses host user permissions")}

    def execute(self, name: str, arguments: dict[str, Any], *, call_id: str | None = None) -> dict[str, Any]:
        start = time.perf_counter()
        trace_args = arguments if isinstance(arguments, dict) else {}
        try:
            self._trace(call_id, name, trace_args, {}, 0, phase="started")
        except OSError:
            # 无法开始记录审计轨迹时，拒绝执行任何修改。
            return {"ok": False, "error": "audit_trace_start_failed_not_executed"}
        try:
            if not isinstance(arguments, dict):
                raise TypeError("arguments_must_be_object")
            if name == "search_code":
                query = arguments.get("query")
                if not isinstance(query, str) or not 1 <= len(query.strip()) <= 500:
                    raise ValueError("invalid_query")
                mode = arguments.get("mode", "graph")
                limit = arguments.get("limit", 8)
                if mode not in {"lexical", "hybrid", "graph"} or type(limit) is not int or not 1 <= limit <= 20:
                    raise ValueError("invalid_search_options")
                result = {"ok": True, "results": cg.search(self.index, query, mode=mode, limit=limit)}
            elif name == "inspect_symbol":
                if set(arguments) != {"symbol_id"} or not isinstance(arguments.get("symbol_id"), str):
                    raise ValueError("invalid_symbol_id")
                result = inspect_symbol(self.index, arguments["symbol_id"])
            elif name == "trace_symbol":
                if set(arguments) - {"symbol_id", "direction", "depth"}:
                    raise ValueError("unknown_argument")
                result = trace_symbol(self.index, arguments.get("symbol_id", ""),
                                      direction=arguments.get("direction", "both"),
                                      depth=arguments.get("depth", 2))
            elif name == "read_file":
                if set(arguments) != {"path"}:
                    raise ValueError("unknown_or_missing_argument")
                result = self._read_file(arguments.get("path"))
            elif name == "search_text":
                if set(arguments) - {"query", "limit"} or "query" not in arguments:
                    raise ValueError("unknown_or_missing_argument")
                result = self._search_text(arguments.get("query"), arguments.get("limit", 10))
            elif name == "preview_replace":
                if set(arguments) != {"path", "old", "new", "expected_sha256"}:
                    raise ValueError("unknown_or_missing_argument")
                result, _, _ = self._preview_replace(arguments.get("path"), arguments.get("old"),
                                                       arguments.get("new"), arguments.get("expected_sha256"))
            elif name == "apply_replace":
                if set(arguments) != {"path", "old", "new", "expected_sha256"}:
                    raise ValueError("unknown_or_missing_argument")
                if not self.allow_writes:
                    result = {"ok": False, "error": "workspace_writes_not_approved_by_host"}
                else:
                    result = self._apply_replace(arguments.get("path"), arguments.get("old"),
                                                 arguments.get("new"), arguments.get("expected_sha256"))
            elif name == "write_file":
                if set(arguments) != {"path", "content", "expected_sha256"}:
                    raise ValueError("unknown_or_missing_argument")
                if not self.allow_writes:
                    result = {"ok": False, "error": "workspace_writes_not_approved_by_host"}
                else:
                    result = self._write_file(arguments.get("path"), arguments.get("content"),
                                              arguments.get("expected_sha256"))
            elif name == "create_file":
                if set(arguments) != {"path", "content"}:
                    raise ValueError("unknown_or_missing_argument")
                if not self.allow_writes:
                    result = {"ok": False, "error": "workspace_writes_not_approved_by_host"}
                else:
                    result = self._create_file(arguments.get("path"), arguments.get("content"))
            elif name == "run_tests":
                if set(arguments) != {"test_dir"}:
                    raise ValueError("unknown_or_missing_argument")
                result = self._run_tests(arguments.get("test_dir"))
            else:
                result = {"ok": False, "error": "unknown_tool"}
        except (OSError, UnicodeError, TypeError, ValueError, KeyError) as exc:
            result = {"ok": False, "error": str(exc)}
        finally:
            elapsed = (time.perf_counter() - start) * 1000
        try:
            self._trace(call_id, name, trace_args, result, elapsed, phase="completed")
        except OSError:
            # “started”事件仍然存在。写入操作发生此错误后，调用方必须重新读取文件并
            # 比较哈希，再判断是否可以安全重试。
            return {"ok": False, "error": "audit_trace_completion_failed",
                    "outcome_may_have_changed": name in {"apply_replace", "write_file", "create_file"}}
        return result

    @staticmethod
    def definitions(*, include_writes: bool = False, include_tests: bool = False) -> list[dict[str, Any]]:
        rows = []
        for name, description, schema in WORKSPACE_TOOL_SCHEMAS:
            if name in {"apply_replace", "write_file", "create_file"} and not include_writes:
                continue
            if name == "run_tests" and not include_tests:
                continue
            rows.append({"type": "function", "function": {"name": name,
                         "description": description, "parameters": schema}})
        return rows


def _obj(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required,
            "additionalProperties": False}


WORKSPACE_TOOL_SCHEMAS = [
    ("read_file", "在固定工作区内读取大小受限的 UTF-8 或 GBK 文本文件。",
     _obj({"path": {"type": "string", "minLength": 1}}, ["path"])),
    ("search_text", "在固定工作区的 Python 源码行中搜索规范化后的字面词项。",
     _obj({"query": {"type": "string", "minLength": 1, "maxLength": 300},
           "limit": {"type": "integer", "minimum": 1, "maximum": MAX_SEARCH_RESULTS}}, ["query"])),
    ("preview_replace", "预览一次精确且唯一的文本替换，并检查当前文件的 SHA-256。",
     _obj({"path": {"type": "string"}, "old": {"type": "string", "minLength": 1},
           "new": {"type": "string"}, "expected_sha256": {"type": "string", "minLength": 64}},
          ["path", "old", "new", "expected_sha256"])),
    ("apply_replace", "预览通过后应用一次精确且唯一的文本替换。仅主机启用工作区写入能力时可用。",
     _obj({"path": {"type": "string"}, "old": {"type": "string", "minLength": 1},
           "new": {"type": "string"}, "expected_sha256": {"type": "string", "minLength": 64}},
          ["path", "old", "new", "expected_sha256"])),
    ("write_file", "用新内容整体替换一个已存在文件。必须先 read_file 取得当前 SHA-256；主机将审阅 diff 并确认。",
     _obj({"path": {"type": "string", "minLength": 1},
           "content": {"type": "string", "maxLength": MAX_WRITE_BYTES},
           "expected_sha256": {"type": "string", "minLength": 64, "maxLength": 64}},
          ["path", "content", "expected_sha256"])),
    ("create_file", "在固定工作区的已有目录内创建一个新文件。若文件已存在则拒绝覆盖，主机将审阅 diff 并确认。",
     _obj({"path": {"type": "string", "minLength": 1},
           "content": {"type": "string", "minLength": 1, "maxLength": MAX_WRITE_BYTES}},
          ["path", "content"])),
    ("run_tests", "只用固定 Python 命令运行主机白名单中的单元测试目录，并设置超时。由于测试会执行代码，必须经主机批准。",
     _obj({"test_dir": {"type": "string", "minLength": 1}}, ["test_dir"])),
]
