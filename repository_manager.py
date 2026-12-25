"""Per-run Git workspace and optional GitHub pull request publishing."""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


class RepositoryManager:
    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def validate_url(url: str) -> tuple[str, str]:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "https" or parsed.hostname not in {"github.com", "www.github.com"}:
            raise ValueError("only HTTPS GitHub repository URLs are supported")
        parts = [part for part in parsed.path.strip("/").split("/") if part]
        if len(parts) != 2:
            raise ValueError("repository URL must be https://github.com/<owner>/<repo>")
        return parts[0], parts[1].removesuffix(".git")

    def _git_env(self) -> tuple[dict[str, str], Path | None]:
        token = os.getenv("CODEGRAPH_GITHUB_TOKEN", "").strip()
        if not token:
            return {"GIT_TERMINAL_PROMPT": "0"}, None
        helper_dir = Path(tempfile.mkdtemp(prefix="codegraph-askpass-"))
        helper = helper_dir / "askpass.cmd"
        helper.write_text(
            "@echo off\n"
            "set prompt=%1\n"
            "echo %prompt% | findstr /i password >nul\n"
            "if %errorlevel%==0 (echo %CODEGRAPH_GITHUB_TOKEN%) else (echo x-access-token)\n",
            encoding="ascii")
        env = {"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": str(helper),
               "CODEGRAPH_GITHUB_TOKEN": token}
        return env, helper_dir

    def clone_worktree(self, run_id: str, repository_url: str, commit: str | None = None,
                       branch: str | None = None) -> dict[str, str]:
        owner, repo = self.validate_url(repository_url)
        if commit and not re.fullmatch(r"[A-Za-z0-9._/-]{1,100}", commit):
            raise ValueError("invalid repository commit or ref")
        work_root = self.root / run_id
        bare = work_root / "repo.git"
        worktree = work_root / "worktree"
        work_root.mkdir(parents=True, exist_ok=True)
        env, helper_dir = self._git_env()
        try:
            subprocess.run(["git", "clone", "--bare", repository_url, str(bare)],
                           check=True, shell=False, capture_output=True, text=True,
                           timeout=180, env={**os.environ, **env})
            ref = commit or "HEAD"
            branch_name = branch or f"agent/{run_id}"
            if not re.fullmatch(r"agent/[A-Za-z0-9._/-]{1,80}", branch_name):
                raise ValueError("invalid agent branch")
            subprocess.run(["git", "--git-dir", str(bare), "worktree", "add",
                            "-b", branch_name, str(worktree), ref],
                           check=True, shell=False, capture_output=True, text=True,
                           timeout=60, env={**os.environ, **env})
            return {"owner": owner, "repo": repo, "bare": str(bare),
                    "worktree": str(worktree), "branch": branch_name,
                    "commit": commit or "HEAD", "repository_url": repository_url}
        except subprocess.CalledProcessError as exc:
            raise RuntimeError("repository_clone_or_worktree_failed") from exc
        finally:
            if helper_dir:
                for child in helper_dir.glob("*"):
                    child.unlink(missing_ok=True)
                helper_dir.rmdir()

    def publish_pull_request(self, workspace: dict[str, str], base: str = "main") -> dict[str, Any]:
        token = os.getenv("CODEGRAPH_GITHUB_TOKEN", "").strip()
        if not token:
            raise RuntimeError("CODEGRAPH_GITHUB_TOKEN is required to publish a pull request")
        env, helper_dir = self._git_env()
        try:
            subprocess.run(["git", "-C", workspace["worktree"], "add", "-A"],
                           check=True, shell=False, capture_output=True, text=True,
                           timeout=30, env={**os.environ, **env})
            diff = subprocess.run(["git", "-C", workspace["worktree"], "diff", "--cached", "--quiet"],
                                  shell=False, capture_output=True, text=True, timeout=30,
                                  env={**os.environ, **env})
            if diff.returncode == 0:
                return {"changed": False, "message": "no_changes"}
            subprocess.run(["git", "-C", workspace["worktree"], "-c", "user.name=CodeGraph Agent",
                            "-c", "user.email=codegraph-agent@users.noreply.github.com",
                            "commit", "-m", "Agent changes"], check=True, shell=False,
                           capture_output=True, text=True, timeout=60, env={**os.environ, **env})
            subprocess.run(["git", "-C", workspace["worktree"], "push", "origin",
                            workspace["branch"]], check=True, shell=False, capture_output=True,
                           text=True, timeout=120, env={**os.environ, **env})
        except subprocess.CalledProcessError as exc:
            raise RuntimeError("branch_push_failed") from exc
        finally:
            if helper_dir:
                for child in helper_dir.glob("*"):
                    child.unlink(missing_ok=True)
                helper_dir.rmdir()
        api = f"https://api.github.com/repos/{workspace['owner']}/{workspace['repo']}/pulls"
        payload = json.dumps({"title": "CodeGraph Agent changes",
                              "head": workspace["branch"], "base": base,
                              "body": "Created by CodeGraph-Agent. Review the diff and test results before merging."}).encode()
        request = urllib.request.Request(api, data=payload, method="POST", headers={
            "Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                data = json.loads(response.read().decode("utf-8"))
        except Exception as exc:
            raise RuntimeError("pull_request_creation_failed") from exc
        return {"changed": True, "branch": workspace["branch"],
                "pull_request_url": data.get("html_url"), "number": data.get("number")}
