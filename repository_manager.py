"""Per-run Git workspace and optional GitHub pull request publishing."""
from __future__ import annotations

import json
import base64
import os
import re
import subprocess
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

    @staticmethod
    def validate_server_token_scope(url: str) -> None:
        """Require an explicit repository allowlist whenever a global token is configured."""
        token = os.getenv("CODEGRAPH_GITHUB_TOKEN", "").strip()
        if not token:
            return
        owner, repo = RepositoryManager.validate_url(url)
        allowed = {item.strip().lower() for item in
                   os.getenv("CODEGRAPH_GITHUB_ALLOWED_REPOSITORIES", "").split(",")
                   if item.strip()}
        if not allowed or f"{owner}/{repo}".lower() not in allowed:
            raise PermissionError("repository is not in CODEGRAPH_GITHUB_ALLOWED_REPOSITORIES")

    def _git_env(self) -> dict[str, str]:
        token = os.getenv("CODEGRAPH_GITHUB_TOKEN", "").strip()
        if not token:
            return {"GIT_TERMINAL_PROMPT": "0"}
        credential = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
        return {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
            "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {credential}",
        }

    def clone_worktree(self, run_id: str, repository_url: str, commit: str | None = None,
                       branch: str | None = None) -> dict[str, str]:
        owner, repo = self.validate_url(repository_url)
        if commit and not re.fullmatch(r"[A-Za-z0-9._/-]{1,100}", commit):
            raise ValueError("invalid repository commit or ref")
        work_root = self.root / run_id
        bare = work_root / "repo.git"
        worktree = work_root / "worktree"
        work_root.mkdir(parents=True, exist_ok=True)
        env = self._git_env()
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

    def publish_pull_request(self, workspace: dict[str, str], base: str = "main") -> dict[str, Any]:
        token = os.getenv("CODEGRAPH_GITHUB_TOKEN", "").strip()
        if not token:
            raise RuntimeError("CODEGRAPH_GITHUB_TOKEN is required to publish a pull request")
        env = self._git_env()
        try:
            subprocess.run(["git", "-C", workspace["worktree"], "add", "-A"],
                           check=True, shell=False, capture_output=True, text=True,
                           timeout=30, env={**os.environ, **env})
            diff = subprocess.run(["git", "-C", workspace["worktree"], "diff", "--cached", "--quiet"],
                                  shell=False, capture_output=True, text=True, timeout=30,
                                  env={**os.environ, **env})
            if diff.returncode == 0:
                return {"changed": False, "message": "no_changes"}
            if diff.returncode != 1:
                raise RuntimeError("staged_diff_check_failed")
            subprocess.run(["git", "-C", workspace["worktree"], "-c", "user.name=CodeGraph Agent",
                            "-c", "user.email=codegraph-agent@users.noreply.github.com",
                            "commit", "-m", "Agent changes"], check=True, shell=False,
                           capture_output=True, text=True, timeout=60, env={**os.environ, **env})
            subprocess.run(["git", "-C", workspace["worktree"], "push", "origin",
                            workspace["branch"]], check=True, shell=False, capture_output=True,
                           text=True, timeout=120, env={**os.environ, **env})
        except subprocess.CalledProcessError as exc:
            raise RuntimeError("branch_push_failed") from exc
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
