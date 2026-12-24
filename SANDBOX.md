# CodeGraph-Agent 沙盒执行方案

## 已实现的边界

`sandbox_runtime.py` 提供一次性 Docker 测试沙盒。模型不能传入命令，主机只开放固定的
`python -B -m unittest discover` 测试入口。容器具有以下限制：

- 工作区以只读 bind mount 挂载到 `/workspace`
- 网络为 `none`
- 使用非特权 UID `65534:65534`
- 删除全部 Linux capabilities
- `no-new-privileges`
- 只读根文件系统
- `/tmp` 使用 `noexec,nosuid,nodev` 的有限 tmpfs
- 限制进程数、内存、CPU，并设置 `--init` 回收孤儿进程
- 超时后通过 cidfile 强制删除容器
- 运行轨迹只保存命令元数据和截断后的输出，不保存凭据

## 独立工作树

CLI 增加 `--isolated-worktree`。启用后，Agent 先从当前仓库 HEAD 创建独立 Git worktree，
然后在该 worktree 建索引、读取源码和应用人工批准的修改。主工作树不会直接被修改。任务结束后
保留 worktree，便于审查 diff。审查完成后可执行：

```powershell
git worktree remove --force <worktree-path>
```

## 推荐运行方式

```powershell
uv run --project projects/codegraph-agent python -B projects/codegraph-agent/agent_runner.py `
  --workspace projects/deepwiki-open `
  --index projects/codegraph-agent/artifacts/deepwiki-index.json `
  --task "修复一个明确的单元测试问题" `
  --tests-dir tests `
  --allow-workspace-writes `
  --allow-tests `
  --test-runner docker `
  --test-docker-image python:3.12-slim `
  --isolated-worktree `
  --env-file projects/codegraph-agent/.env
```

镜像建议在生产环境固定到 digest，例如 `python:3.12-slim@sha256:<64 位摘要>`，避免标签漂移。

## 仍需在目标环境验证的部分

这是应用层沙盒，不能替代组织级容器运行时策略。需要在部署环境实际验证 Docker/Podman、
seccomp/AppArmor、镜像漏洞扫描、磁盘配额、外部审计留存和密钥管理。Docker Engine 未运行时，
项目只能验证命令构造和超时清理，不能声称已经完成真实容器隔离测试。
