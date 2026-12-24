"""CodeGraph Agent 的受限 Docker 执行后端。

该模块只负责运行主机预先批准的固定测试命令。它不接受模型提供的 Shell
命令，也不把 Docker socket、宿主机环境变量或可写工作区暴露给容器。
"""
from __future__ import annotations

import re
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any


_IMAGE_RE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,240}"
)
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


@dataclass(frozen=True)
class SandboxPolicy:
    """一次测试任务使用的固定隔离策略。"""

    image: str
    memory: str = "1g"
    cpus: str = "1.0"
    pids_limit: int = 128
    tmpfs_size: str = "128m"
    network: str = "none"
    user: str = "65534:65534"

    def __post_init__(self) -> None:
        if not _IMAGE_RE.fullmatch(self.image) or " " in self.image or "," in self.image:
            raise ValueError("docker image must be a fixed image reference")
        if "@" in self.image:
            digest = self.image.rsplit("@", 1)[1]
            if not _DIGEST_RE.fullmatch(digest):
                raise ValueError("docker image digest must use sha256 when a digest is supplied")
        if type(self.pids_limit) is not int or not 1 <= self.pids_limit <= 4096:
            raise ValueError("pids_limit must be 1..4096")


class DockerSandbox:
    """构造并执行无网络、只读工作区的固定测试容器。"""

    def __init__(self, policy: SandboxPolicy, *, timeout_seconds: int,
                 output_limit: int = 20_000, runner=None):
        if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 120:
            raise ValueError("timeout_seconds must be 1..120")
        self.policy = policy
        self.timeout_seconds = timeout_seconds
        self.output_limit = output_limit
        self._runner = runner or subprocess.run

    def command(self, root: Path, test_dir: str, cidfile: Path) -> list[str]:
        """返回固定命令，test_dir 只作为 unittest discover 的目录参数。"""
        mount = f"type=bind,source={root.as_posix()},target=/workspace,readonly"
        return [
            "docker", "run", "--rm", "--network=none", "--read-only",
            "--cidfile", str(cidfile), f"--user={self.policy.user}",
            "--cap-drop=ALL", "--security-opt=no-new-privileges:true",
            f"--pids-limit={self.policy.pids_limit}",
            f"--memory={self.policy.memory}", f"--cpus={self.policy.cpus}",
            "--ipc=none", "--init", "--tmpfs",
            f"/tmp:rw,noexec,nosuid,nodev,size={self.policy.tmpfs_size}",
            "--mount", mount, "--workdir=/workspace", self.policy.image,
            "python", "-B", "-m", "unittest", "discover", "-s", test_dir, "-v",
        ]

    def run(self, root: Path, test_dir: str, cidfile: Path) -> dict[str, Any]:
        argv = self.command(root, test_dir, cidfile)
        try:
            proc = self._runner(argv, cwd=None, shell=False, capture_output=True,
                                text=True, timeout=self.timeout_seconds, check=False)
        except FileNotFoundError:
            return {"ok": False, "error": "docker_not_available", "runner": "docker"}
        except subprocess.TimeoutExpired as exc:
            cleanup = self._cleanup(cidfile)
            return {"ok": False, "error": "test_timeout",
                    "timeout_seconds": self.timeout_seconds,
                    "stdout": str(exc.stdout or "")[-self.output_limit:],
                    "stderr": str(exc.stderr or "")[-self.output_limit:],
                    "container_cleanup": cleanup, "runner": "docker"}
        finally:
            cidfile.unlink(missing_ok=True)
        return {"ok": proc.returncode == 0, "exit_code": proc.returncode,
                "stdout": proc.stdout[-self.output_limit:],
                "stderr": proc.stderr[-self.output_limit:], "argv": argv,
                "runner": "docker", "sandbox": self.policy_summary(),
                "sandbox_note": "container has no network and read-only workspace mount"}

    def _cleanup(self, cidfile: Path) -> str:
        try:
            container_id = cidfile.read_text(encoding="ascii").strip()
        except (OSError, UnicodeError):
            return "container_id_unavailable"
        if not re.fullmatch(r"[a-fA-F0-9]{12,64}", container_id):
            return "container_id_invalid"
        try:
            result = self._runner(["docker", "rm", "--force", container_id],
                                  shell=False, capture_output=True, text=True,
                                  timeout=10, check=False)
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return "failed"
        return "removed" if result.returncode == 0 else "failed"

    def policy_summary(self) -> dict[str, Any]:
        return {"network": self.policy.network, "workspace": "read-only",
                "user": self.policy.user, "capabilities": "all-dropped",
                "no_new_privileges": True, "pids_limit": self.policy.pids_limit,
                "memory": self.policy.memory, "cpus": self.policy.cpus,
                "tmpfs": f"noexec,nosuid,nodev,{self.policy.tmpfs_size}"}


class GitWorktreeSandbox:
    """为一次编码任务创建独立 Git worktree，避免直接修改主工作树。"""

    def __init__(self, source: Path, parent: Path):
        self.source = source.resolve(strict=True)
        self.parent = parent.resolve()
        self.path = self.parent / f"task-{uuid.uuid4().hex[:12]}"
        self.created = False

    def create(self) -> Path:
        if not (self.source / ".git").exists() and not (self.source / ".." / ".git").exists():
            raise ValueError("isolated_worktree_requires_git_repository")
        self.parent.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(
            ["git", "-C", str(self.source), "worktree", "add", "--detach",
             str(self.path), "HEAD"], shell=False, capture_output=True,
            text=True, timeout=30, check=False)
        if result.returncode != 0:
            raise RuntimeError("git_worktree_create_failed")
        self.created = True
        return self.path

    def remove(self) -> None:
        if not self.created:
            return
        subprocess.run(["git", "-C", str(self.source), "worktree", "remove",
                        "--force", str(self.path)], shell=False,
                       capture_output=True, text=True, timeout=30, check=False)
        self.created = False
