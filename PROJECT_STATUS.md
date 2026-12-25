# CodeGraph Agent 项目状态

更新时间：2026-12-23

## 当前功能

- 使用 Python AST 为固定仓库建立符号索引，不导入或执行被索引源码。
- LangGraph 工具循环加入确定性上下文压缩。保留系统规则、当前工具交互和最近消息，把较早重复结果替换为事实摘要，并记录 `context_compactions`。
- 解析部分导入、别名、简单调用和继承关系。动态关系保留为未解析项。
- 提供词项、BM25 和一跳图扩展检索，结果包含源码位置和排序依据。
- 使用 LangGraph `StateGraph` 编排真实模型调用、受限工具执行、循环和结束条件。
- CLI 与服务默认先运行 Planning 节点，接着进入工具调用/观察循环。Planning 与执行共用同一模型，当前不是独立规划 Agent 或多 Agent 系统。
- 支持 OpenAI 兼容 Chat Completions 接口、模型/工具调用上限、上下文大小上限、响应校验和 token usage 采集。HTTP 服务默认模型调用上限为 12，CLI 可调整到最多 30。
- 默认 `MemorySaver`。SQLite checkpoint 支持稳定 thread id 续跑，并校验任务、模型、索引、测试后端、工具权限和预算配置。Checkpoint 会包含完整模型消息和源码片段，需作为敏感代码数据保护。
- 本地 CLI 可选择模型检索与修复工具。写入工具支持精确替换、整文件重写和新文件创建。整文件重写需 SHA-256 校验，新文件拒绝覆盖已有路径，所有写操作需要主机确认。测试需显式开启并限定测试目录。
- 测试可用固定 Docker 镜像在断网、只读挂载和资源限制的容器中运行。宿主机测试模式仍保留。
- `sandbox_runtime.py` 统一构造 Docker 沙盒参数，包含非特权用户、全 capability 丢弃、只读根文件系统、断网、tmpfs、CPU/内存/PID 限制和超时强制清理。
- CLI 可用 `--isolated-worktree` 为一次任务创建独立 Git worktree，避免 Agent 直接修改主工作树。
- FastAPI 服务固定绑定配置好的仓库和索引，默认只读，使用独立 Bearer Key，并限制同时运行数。网页写入须管理员开启总开关，再用独立审批 key 对每个 diff 逐次审批，等待 300 秒后自动拒绝；服务写入模式仍不开放测试工具。
- 网页文件修改由管理员配置门控，默认关闭。启用后每个 diff 使用独立审批 key 逐次审批，300 秒未决定即拒绝。网页不能运行测试。
- 提供本地交互前端，包含可点选的静态代码图、只读 Agent 问答和 SQLite 长期记忆管理。前端使用原生 JavaScript，没有 React。
- SQLite 长期记忆保存用户确认的偏好、约束和代码发现，带来源、原因、过期时间、哈希与更正/撤回审计；Agent 只读取匹配记忆，不自动写入。
- 网页多轮会话使用独立 SQLite `conversations.sqlite` 持久化 `conversation_id`、用户/助手消息、关联 `run_id` 和有限摘要；前端在本地保存会话 ID，并提供新建会话按钮。服务端按 `X-User-ID` 或认证主体校验会话归属。
- CodeGraph-Agent 提供只读 MCP Server，暴露 `search_code`、`inspect_symbol`、`trace_symbol` 和 `build_logic_graph`。写文件和测试仍由主机 Harness 控制。
- 网页异步任务提供 SSE `/v1/agent/runs/{run_id}/events`，前端实时显示任务开始、工作区加载、审批等待和任务结束事件。
- 会话后端默认 SQLite，也可用 `CODEGRAPH_CONVERSATION_BACKEND=redis` 与 `CODEGRAPH_REDIS_URL` 切换 Redis。Redis 只承载网页会话，不替代 LangGraph checkpoint、代码长期记忆和审计存储。
- Dockerfile 和 Compose 以非 root 用户运行，默认只读根文件系统、丢弃 Linux capabilities，并把工作区以只读卷挂载。
- 检索题集和原有测试仍可离线运行。

## 配置与运行

```powershell
Copy-Item projects/codegraph-agent/.env.example projects/codegraph-agent/.env
uv sync --project projects/codegraph-agent --extra service --extra dev
python -B projects/codegraph-agent/codegraph_agent.py index projects/deepwiki-open --out projects/codegraph-agent/artifacts/deepwiki-index.json
uv run --project projects/codegraph-agent python -B projects/codegraph-agent/agent_runner.py --workspace projects/deepwiki-open --index projects/codegraph-agent/artifacts/deepwiki-index.json --task "说明某个函数的调用链" --env-file projects/codegraph-agent/.env --orchestration langgraph
```

真实模型调用会产生服务费用，并将任务和检索到的源码片段发给配置的模型地址。远程地址需要显式传入 `--allow-remote-code-upload`。

服务运行命令和容器配置见 [README](README.md)。HTTP 服务自身不开放写入或执行测试能力。

## 已验证内容

从 `F:\project\Agent` 执行：

```powershell
uv run --project projects/codegraph-agent --extra service --extra dev python -B -m unittest discover -s projects/codegraph-agent/tests -v
```

验证了 AST、检索、旧运行器、LangGraph 工具循环、fake-model 文件创建/修复、SQLite checkpoint、工作区权限、HTTP 服务鉴权。测试使用确定性 fake model 和本机 HTTP server，未连接真实模型服务。

当前测试数量为 **58**。

原有固定题集仍为单仓库开发集。另有 12 道三仓库开发题，其中 9 道可回答、3 道无答案。Hybrid 和 graph 在可回答题上的 Hit@5 为 9/9。所有题目都非盲测，不能据此声称泛化准确率。真实模型工具选择质量、修复成功率和成本仍需用有授权的真实 API 与独立固定任务集评测。

新增 12 题、3 个本地仓库的检索开发集，其中 9 题可回答，3 题为无答案问题。当前 hybrid 和 graph 在可回答任务上都是 Hit@5 9/9。原始分数 40 的阈值在当前 3 个无答案样本上都 abstain，但阈值没有用独立集校准。这不是盲测，也不评估模型修复成功率。

## 重要边界

- 真实模型 adapter 已接入；没有用户 API 配置时无法验证模型供应商兼容性、实际费用和生成质量。
- Docker 测试后端由 fake subprocess 测试检查启动参数和超时清理，当前 Docker Engine 未运行，无法真实启动容器。
- 生产部署还需在目标组织环境完成 TLS 代理、外部 rate limit、密钥轮换、日志留存策略、告警、依赖漏洞扫描、真实 Docker/Podman 运行验证和隔离仓库验证。
- AST 调用图是保守近似，不代表运行时完整行为。
- 文件补丁采用 Human-in-the-loop 审批。CLI 可选独立 Git worktree，Docker 测试使用只读工作区沙盒。网页服务可在双重配置授权下写入，但没有多文件事务或 Git 自动回滚。HTTP 服务不开放测试工具。
- 凭据脱敏基于常见模式，不能替代 secret scanning 或授权审查。

## 简历准确表述

**CodeGraph Agent｜基于 LangGraph 的代码仓库 Agent（Python）**

- 使用 Python AST 构建仓库符号索引，结合分字段 BM25 与保守静态调用图检索源码证据。
- 使用 LangGraph `StateGraph` 实现模型调用、工具执行和条件结束节点，支持 OpenAI 兼容模型、调用预算、上下文上限及可选 SQLite 状态 checkpoint。
- 为固定工作区提供限量读取、SHA-256 条件补丁预览/应用和白名单测试工具，CLI 写入默认关闭且需主机确认；提供默认只读、可由独立审批 key 开启网页逐次补丁审批的 API 服务。
- 用确定性 fake model 覆盖工具请求到结果回填、SQLite checkpoint 与权限检查。真实模型效果尚未基准验证。
