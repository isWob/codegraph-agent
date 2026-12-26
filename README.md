# CodeGraph Agent 项目

**基于 LangGraph 的可解释代码检索与受控编码 Agent。** 项目将 Python 仓库转换为可搜索的符号索引，保守解析部分导入、函数调用和继承关系，再用分字段检索返回源码证据。LangGraph 编排模型调用、工具执行与结束判断，支持 OpenAI 兼容接口、调用预算、上下文上限和可选 SQLite 检查点。

索引与检索可离线运行。模型工具调用和脚本演示分开。服务端 API 只开放只读分析。工作区写入和测试执行留在本地 CLI，由主机配置并逐项确认。

## 名称所指

`CodeGraph` 指代码符号与它们之间的静态关系图。函数、类和变量是图节点，已解析的调用、导入或继承关系是边。`Agent` 指模型可以围绕这个代码图反复搜索、查看源码、请求受控写入和观察测试结果。当前图来自 Python AST 的静态分析，不能代表全部运行时关系。

## 快速开始

从 `F:\project\Agent` 目录运行以下 PowerShell 命令。

```powershell
# 为已下载的 DeepWiki 源码建立索引。索引过程不会导入或执行被索引代码。
python -B projects/codegraph-agent/codegraph_agent.py index projects/deepwiki-open --out projects/codegraph-agent/artifacts/deepwiki-index.json

# 用自然语言搜索，结果包含符号 ID、源码路径、行号、评分依据和代码片段。
python -B projects/codegraph-agent/codegraph_agent.py search "谁把模型生成的代码片段对应到真实源码行号，并修正引用范围" --index projects/codegraph-agent/artifacts/deepwiki-index.json --mode graph --limit 5

# 查看已知符号的关系图。
python -B projects/codegraph-agent/codegraph_agent.py graph api.services.codemap::_ground_citations --index projects/codegraph-agent/artifacts/deepwiki-index.json

# 查看该符号的源码和关系证据。
python -B projects/codegraph-agent/codegraph_agent.py show api.services.codemap::_ground_citations --index projects/codegraph-agent/artifacts/deepwiki-index.json

# 重建索引并比较两套固定版本的标注题集。
python -B projects/codegraph-agent/benchmarks/run_benchmarks.py

# 运行项目回归测试。
python -B -m unittest discover -s projects/codegraph-agent/tests -v

# 在临时玩具仓库演示“搜索→查看→预览→编辑→测试”的固定流程。
python -B projects/codegraph-agent/examples/coding_loop_demo.py

# LangGraph 真实模型工具调用循环。先配置 CODEGRAPH_BASE_URL、CODEGRAPH_API_KEY 和 CODEGRAPH_MODEL。
uv sync --project projects/codegraph-agent
uv run --project projects/codegraph-agent python -B projects/codegraph-agent/agent_runner.py --workspace projects/deepwiki-open --index projects/codegraph-agent/artifacts/deepwiki-index.json --task "追踪代码地图中的引用行号如何被核验" --env-file projects/codegraph-agent/.env --orchestration langgraph --allow-remote-code-upload
```

可选模型运行器的配置可从 `.env.example` 复制为 `.env`，填写 `CODEGRAPH_BASE_URL`（接口地址）、`CODEGRAPH_API_KEY`（接口密钥）和 `CODEGRAPH_MODEL`（模型名称）。`.env` 已加入 Git 忽略规则。远程模型接口会收到任务和检索到的源码片段；只有明确传入 `--allow-remote-code-upload` 后才允许连接远端模型。

要把测试切换到 Docker 后端，可在本地 CLI 增加以下参数。镜像需要包含被测仓库依赖：

```powershell
--allow-tests --tests-dir tests --test-runner docker --test-docker-image python:3.12-slim
```

索引、检索和工具逻辑使用 Python 标准库。LangGraph 运行需要 `uv sync --project projects/codegraph-agent`，建议使用 Python 3.11 或更新版本。`-B` 表示不生成 Python 字节码缓存。项目边界以本 README 和代码中的测试、配置为准。

脚本化编码演示会创建一个临时玩具仓库，先记录失败测试，再搜索实现、预览一个由 SHA-256 保护的精确补丁、应用补丁并运行固定的 Python 单元测试命令。演示不需要模型密钥，结束后会删除临时仓库；对潜在敏感字段脱敏后的调用轨迹和简要报告保存在 `artifacts/`。

模型可请求精确替换、整文件重写或新建文件。整文件重写需要此前读取得到的 SHA-256，新文件创建会在目标存在时拒绝覆盖。CLI 的三种写入都要求 `--allow-workspace-writes`，每次显示 diff 并等待主机输入 `YES`。网页写入默认关闭。管理员显式启用后，每个 diff 会出现在审批面板，主服务密钥只能启动/查看任务，另一个独立审批密钥才能批准或拒绝该次 diff。没有人工回执时 300 秒后拒绝写入。网页服务不执行文件测试。

测试执行默认关闭，只能运行主机白名单目录中的固定 Python unittest 命令，例如 `--allow-tests --tests-dir api/tests`。默认 `--test-runner host` 会以当前用户权限运行。可选 `--test-runner docker --test-docker-image <固定镜像>` 会用 `docker run` 启动断网、只读工作区、非 root 用户、只读容器根目录且限制进程、内存和 CPU 的容器。超时后通过 cidfile 尝试清理容器。镜像由主机配置，模型不能选择。镜像需要包含被测仓库的 Python 与测试依赖。Docker 模式需要 Docker Engine。远端模型默认拒绝源码上传，项目不提供任意 Shell 工具。

## 架构

```text
Python 仓库
     │ 安全遍历 + 按源码编码读取 + 抽象语法树解析
     │ 不导入、不执行被索引源码
     ▼
符号索引 ── 模块/导入 ── 函数、类、常量 ── 保守的静态关系
     │                                      调用/调用方/继承
     ├── 分字段词项排序：名称、路径、签名、文档、调用、源码
     ├── 混合排序：分字段 BM25（依据词频和文档长度排序）+ 精确标识符/路径加分
     └── 图扩展排序：混合检索种子 + 一跳已解析关系证据
                          │
                          ▼
                  带来源的排序结果
              符号 ID · 路径 · 行号 · 片段
                          │
                          ▼
       CodeGraph 工具：搜索代码 / 查看符号 / 追踪关系
                          │
                          └── 主机管控工具：预览/应用补丁/固定测试
```

`agent_tools.py` 为只读代码分析功能提供 OpenAI 兼容的工具参数结构。`agent_runner.py` 可连接 OpenAI 兼容模型，并将请求元数据和上下文摘要写入日志，不保存原始提示词或源码上下文。`workspace_tools.py` 在固定工作区范围内提供路径校验、限量读取、精确替换、整文件重写、新文件创建、白名单 Python 单元测试、超时控制和脱敏的两阶段调用轨迹。整文件写入使用 SHA-256 比较并交换条件，新文件创建拒绝覆盖同名路径。测试可以选择宿主机或 Docker 后端。Docker 后端设置禁网、只读挂载和资源上限。工作区根目录、测试目录和能力开关均由主机初始化时决定，模型不能通过工具参数更改。`allow_writes` 和 `allow_test_execution` 默认为 `False`。

## 项目特点

- **仓库级符号信息**：索引模块、类、嵌套函数、异步函数、签名、文档字符串、源码范围和有长度上限的源码片段。
- **跨文件关系**：解析模块导入、导入符号与别名、包内相对导入、同类调用、简单局部实例方法调用，以及部分可判定的继承关系。
- **保守的调用图**：确定边带有解析类型和调用行号。歧义或动态分派保留为未解析项。唯一同名目标只记为候选，不伪装成已证实的调用关系。
- **可解释检索**：词项、混合和图扩展三种模式。结果包含命中字段、命中词、分数组成、源码位置及调用关系证据。
- **安全扫描**：使用抽象语法树解析，不执行被索引代码；跳过符号链接、隐藏目录和常见依赖/生成目录，限制单文件大小，并记录语法解析错误和内容指纹。
- **凭据屏蔽**：在索引片段和返回给模型的文件内容中屏蔽常见接口密钥、访问令牌和私钥格式。哈希仍按原始字节计算，因此补丁并发校验有效。基于模式的屏蔽是多层防护之一，不能保证识别所有机密格式。
- **模型运行支撑工具**：提供受限的 `search_code`、`inspect_symbol`、`trace_symbol`、工作区 `read_file`、`search_text`、精确替换、整文件重写、新文件创建和固定测试工具。写入默认关闭并逐次主机确认。不提供任意命令行或模型可自选命令。
- **交互代码图**：模型工具与前端共用 `build_logic_graph`，节点带符号说明、类型和源码范围，关系边保留静态解析依据。前端可点选、拖动和缩放。
- **Planning 与 ReAct 风格循环**：Planning 节点校验结构化目标、步骤和完成标准；任务结束后有预算约束的核验节点检查工具事件和回答。规划、执行和核验共用同一模型。核验是模型自评，不是独立事实裁判。
- **长期记忆**：SQLite 保存用户明确批准的项目偏好、约束和代码发现。Agent 按任务召回，核对当前源码后使用；不会自动保存自己的猜测。
- **MCP 与流式进度**：`mcp_server.py` 以 stdio 暴露只读代码理解工具，网页异步任务通过 SSE `/v1/agent/runs/{run_id}/events` 实时推送状态。网页会话默认使用 SQLite，也可切换 Redis 会话后端。
- **运行状态存储**：默认进程内运行记录；设置 `CODEGRAPH_RUN_BACKEND=redis` 后，run 元数据、SSE 事件和只读任务队列使用 Redis Hash / Streams，事件与运行记录保留 7 天。Redis Worker 使用 Consumer Group、心跳和 pending 回收支持多实例消费，执行语义为至少一次；崩溃恢复可能再次调用模型。网页写入任务仍留在本机线程池，以保留当前进程内 Human-in-the-loop 审批边界。
- **远程仓库任务**：异步任务可提交 HTTPS GitHub 仓库地址和 commit。Worker 会为每个 run clone 仓库、创建 `agent/<run_id>` worktree，在独立目录中运行 Agent，完成后可用服务端 GitHub Token 推送分支并创建 Pull Request。每个任务有独立 workspace，支持并发隔离。
- **可复现评测**：题目以固定的逐行 JSON（JSONL）格式保存，逐题输出排名，并报告前五名命中率和前五名倒数排名均值及其分母。

## 检索模式

| 检索模式 | 排序方法 | 适用场景 |
|---|---|---|
| 词项检索（`lexical`） | 按查询词覆盖率，对符号名称、路径、签名、文档、调用和源码分配权重 | 透明基线 |
| 混合检索（`hybrid`） | 分字段 BM25（一种依据词频和文档长度排序的方法）、精确名称/路径加分，并加入少量中英文词汇映射 | 主要检索方式，支持常见中文和英文问法 |
| 图扩展检索（`graph`） | 混合检索后，对一跳已解析的调用方、被调方和继承关系提供证据加分 | 查找相关实现、使用位置或继承关系 |

词汇映射是明确写出、可以检查的规则，不是向量嵌入模型。本版本无需向量数据库、接口密钥或 GPU，索引和排序可以离线复现。

## 基准结果快照

仓库通用题集包含 15 道问题，目标是已下载 DeepWiki Python 源码中的指定符号。本地快照结果如下。

| 检索模式 | 前五名命中率（Hit@5） | 前五名倒数排名均值（MRR@5） |
|---|---:|---:|
| 词项检索 | 6/15 = 0.400 | 0.189 |
| 混合检索 | 14/15 = 0.933 | 0.674 |
| 图扩展检索 | 15/15 = 1.000 | 0.736 |

以上是小型人工题集上的原型结果。题目编写者看过目标源码，词汇映射也包含仓库领域词汇，这些因素可能让新方案占优。结果不能证明普遍性能。另一个 16 题代码地图专题集上，混合检索的 Hit@5 为 16/16、MRR@5 为 0.740；图扩展检索的 Hit@5 同为 16/16、MRR@5 为 0.703。图扩展保持了召回，但在这组题目中略微拉低了正确答案排名。通用题集上图扩展又优于混合检索，说明排序收益取决于查询集。精确题目哈希、上游提交、索引指纹、评测分母和逐题结果记录在 `artifacts/benchmark_manifest.json`。

逐题结果位于 `artifacts/repository_eval_v1_results.json` 和 `artifacts/codemap_eval_results.json`，题目定义位于 `benchmarks/`。更改 DeepWiki 源码、索引器或排序逻辑后，运行 `python -B projects/codegraph-agent/benchmarks/run_benchmarks.py`，脚本会更新索引、结果和评测清单。

另外有三仓库检索对照，包含 9 个可回答和 3 个不可回答问题：

```powershell
uv run --project projects/codegraph-agent python -B projects/codegraph-agent/benchmarks/run_multi_repo_benchmark.py
```

在本地开发集上 hybrid 与 graph 的可回答 Hit@5 都为 9/9，覆盖 CodeGraph Agent、DeepWiki-Open 和 Open Deep Research。无答案曲线在一个未校准阈值下可分开这 3 个负例，但仍是同一手工开发集，不代表通用拒答能力，也不评估模型修复成功率。

索引文件与结果快照绑定到 `artifacts/benchmark_manifest.json` 记录的本地 DeepWiki-Open 提交。直接运行 `search`、`graph`、`show` 或 `eval` 子命令时，命令行工具会检查本地索引指纹；源文件变化会给出警告，必要时应先重建索引和基准。

## 静态分析边界

索引器只确认语法与导入绑定能够支持的关系。它不会执行代码，也不能解析：

- 动态分派、反射、`getattr`、猴子补丁或运行时依赖注入；
- 所有工厂函数返回对象类型或完整的继承方法查找；
- 星号导入、插件注册表、会替换函数的装饰器或所有重导出方式；
- 由字符串拼接或运行时代码生成形成的调用。

未能解析的调用会保留下来。若项目里只有一个同名符号，可以显示为低置信候选，但不会被当作确定边。Python 抽象语法树展示的是源码结构，不证明运行时行为。

## 智能体工具约定

CodeGraph 提供以下只读观察工具：

- `search_code(query, mode?, limit?)` 返回带排序依据的代码证据。
- `inspect_symbol(symbol_id)` 返回指定符号的源码片段和行号。
- `trace_symbol(symbol_id, direction?, depth?)` 返回范围受限的静态子图及未解析调用。

模型运行支撑层应把搜索结果和代码注释当作不可信数据，采取行动前先检查引用源码。工作区写入需要 `allow_writes=True`，测试需要 `allow_test_execution=True` 并指定精确白名单。这些是主机初始化时的权限开关，模型不能通过工具参数修改。宿主机测试模式使用当前用户权限；Docker 后端限制网络、挂载和资源，仍应由组织安全团队确认沙盒配置。

## 项目目录

```text
codegraph-agent/
├── codegraph_agent.py                 索引、语法树解析、检索、评测和命令行工具
├── agent_tools.py                     模型运行支撑层工具适配
├── agent_runner.py                    可选的 OpenAI 兼容模型工具调用循环
├── langgraph_runner.py                LangGraph 状态图编排
├── memory_store.py                    SQLite 长期记忆与审计
├── service.py                         固定只读工作区的 HTTP API
├── Dockerfile                         非 root 容器镜像
├── frontend/                          原生 JS、交互 SVG 代码图和记忆 UI
├── workspace_tools.py                 受限工作区读写与测试工具
├── symbols.py                         兼容最初练习脚本的薄封装
├── benchmarks/
│   ├── repository_eval_v1.jsonl       固定仓库检索题
│   ├── codemap_tasks.jsonl            固定代码地图专题题
│   ├── multi_repo_tasks.jsonl         三个本地 Python 仓库和无答案题
│   ├── run_benchmarks.py              重建索引并运行原有两套基准
│   └── run_multi_repo_benchmark.py    多仓库和拒答阈值对照
├── tests/
│   ├── test_codegraph.py              语法树、索引、搜索和工具测试
│   ├── test_workspace_tools.py        路径、版本校验、权限和超时测试
│   └── test_agent_runner.py           模拟模型和本地 HTTP 接口测试
├── examples/
│   ├── demo.py                        代码检索/关系追踪演示
│   └── coding_loop_demo.py            固定工具序列的补丁与测试闭环演示
├── artifacts/                         本地索引、逐题结果和运行轨迹
└── pyproject.toml                      依赖与可选功能配置
```

## 后续高价值扩展

1. 让不了解仓库的人建立多仓库盲测集，逐题复核标签，并报告无答案阈值曲线和失败案例。
2. 加入显式可选的增量索引，根据每个文件内容哈希验证未变化文件的复用和修改后的失效更新。
3. 在独立批准的测试环境中接入真实模型，保存脱敏调用指标并评估真实修复任务成功率。当前模型适配器已实现，真实服务端端到端调用仍需配置密钥后验证。
4. 在相同盲测题集上比较 BM25/图扩展与文本向量嵌入加重排器，并报告索引成本、时延和检索质量。

## 许可证与上游来源

索引样例来自本地下载的 MIT 许可 DeepWiki-Open 仓库。项目会在索引中保存源码元数据和片段。若分发生成索引，应同时附上游 MIT 许可证和版权声明，并保留来源信息。不要把密钥或私人仓库索引提交到公开产物中。

## LangGraph 编排

`langgraph_runner.py` 使用 `StateGraph` 编排明确的 Planning 节点、模型工具调用、工具结果回填和结束判断。

```text
plan_task → call_model → execute_tools → call_model → ... → review_plan → END
```

CLI 与 HTTP 服务默认先运行一个无工具 Planning 节点，必须返回 JSON 目标、2–5 个检查步骤和完成标准，并通过程序校验。然后进入 tool-use/observation 循环，结束时核验节点根据工具事件与回答判断计划完成情况。Planning、执行和核验由同一个模型承担，不是多个独立 Agent。工具循环属于 ReAct 风格的“行动、观察、继续”编排，不保存或展示模型隐藏思维链。

HTTP 服务默认最多调用模型 12 次，可由 `CODEGRAPH_MAX_MODEL_CALLS` 调整到 1–30。CLI 默认 8 次，可传 `--max-model-calls` 调到最多 30。每轮模型请求都包含当前对话历史，因此增大上限会增加潜在费用。出现 `model_call_limit` 时先检查 trace 里是否有工具循环、重复搜索或过大工具结果。

图状态包含消息、执行计划、模型调用次数、工具调用次数、工具事件、上下文长度和最终状态。模型结束、上下文超限或调用预算耗尽时，图停止。默认使用 `MemorySaver`，不会在磁盘保存完整源码对话。CLI 可通过 `--checkpoint-db` 开启 SQLite 检查点，数据库会包含模型消息和源码片段，应按敏感代码资料保护。

SQLite 模式支持显式任务续跑。第一次运行固定 `--thread-id`，中断后使用同一数据库、thread id、任务文本、模型和工具权限，并额外加 `--resume`。恢复前会核对仓库索引指纹和配置，防止在不同权限或仓库状态下接着执行旧请求。

```powershell
python -B projects/codegraph-agent/agent_runner.py --workspace projects/deepwiki-open --index projects/codegraph-agent/artifacts/deepwiki-index.json --task "说明引用行号校准流程" --env-file projects/codegraph-agent/.env --checkpoint-db projects/codegraph-agent/artifacts/private-runs.sqlite --thread-id interview-task-1

# 如果上一条因模型临时错误中断，保持以上参数完全相同，再添加 --resume
python -B projects/codegraph-agent/agent_runner.py --workspace projects/deepwiki-open --index projects/codegraph-agent/artifacts/deepwiki-index.json --task "说明引用行号校准流程" --env-file projects/codegraph-agent/.env --checkpoint-db projects/codegraph-agent/artifacts/private-runs.sqlite --thread-id interview-task-1 --resume
```

checkpoint 和 SQLite WAL 文件可能含对话与源码。应放在访问受限目录，设置留存期限，并确保没有进入公开索引或提交。

可用 `--orchestration legacy` 运行原有自定义循环，便于对照。当前默认使用 LangGraph。

## HTTP 服务和网页 Human-in-the-loop 修改

服务固定绑定一个工作区和一个索引，不接受客户端传入任意路径。测试能力始终关闭。网页写入默认关闭，管理员显式开启后提供逐次 diff 审批。配置 `.env.example` 对应环境变量后运行：

```powershell
uv sync --project projects/codegraph-agent --extra service
uv run --project projects/codegraph-agent uvicorn --app-dir projects/codegraph-agent service:app --host 127.0.0.1 --port 8000 --env-file projects/codegraph-agent/.env
```

只读调用使用 `POST /v1/agent/run`。异步任务和网页审批使用 `POST /v1/agent/runs`、`GET /v1/agent/runs/{run_id}`、`GET /v1/agent/runs/{run_id}/events` 和 `POST /v1/agent/runs/{run_id}/approvals/{approval_id}`。代码图使用 `POST /v1/graph`，记忆使用 `/v1/memory` 的读取、保存和撤回接口。受保护接口需要 `Authorization: Bearer <CODEGRAPH_SERVICE_API_KEY>`。网页写入默认禁用，管理员设置 `CODEGRAPH_SERVICE_ALLOW_WRITES=true` 后，本次请求还须传 `allow_writes=true`。每个修改仍要用独立 `CODEGRAPH_SERVICE_APPROVAL_KEY` 确认 diff。主 API key 不具有补丁审批权。等待超过 300 秒会拒绝该次补丁。长期记忆保存和删除另需 `X-Memory-Confirmation`。公网部署需要 TLS 反向代理、密钥管理、网络访问控制和监控，不要直接公开当前原型。

前端是原生 HTML、CSS 和 JavaScript，没有 React。`GET /` 提供交互图谱、只读 Agent 问答和记忆管理。`POST /v1/graph` 由模型工具和前端共用，返回符号节点、docstring/说明、源码范围、调用边和未解析调用。界面可缩放、拖动和点选节点。`GET/POST/DELETE /v1/memory` 提供按当前仓库和认证命名空间隔离的记忆查看、保存与撤回。

长期记忆放入 SQLite。用户通过界面显式点选保存，后端还要求 `X-Memory-Confirmation: SAVE`。每条记录保存来源、原因、更新时间、可选过期时间、内容哈希和更正/撤回审计事件。Agent 会按当前任务做关键词召回，作为可能过时且不可信的上下文，优先核对当前源码。模型不能调用记忆写入工具，因此不会自动把自己的猜测永久化。

如需 Redis 共享网页会话和运行状态，安装可选依赖并配置：

```powershell
uv sync --project projects/codegraph-agent --extra redis
$env:CODEGRAPH_CONVERSATION_BACKEND = "redis"
$env:CODEGRAPH_RUN_BACKEND = "redis"
$env:CODEGRAPH_REDIS_URL = "redis://127.0.0.1:6379/0"
```

SQLite 仍用于长期记忆和 LangGraph checkpoint。Trace、测试日志、diff 和报告仍写入运行目录，代码索引仍保存在文件中。

## 远程仓库任务

异步接口支持以下请求字段：

```json
{
  "task": "修复测试失败并给出说明",
  "allow_writes": true,
  "repository_url": "https://github.com/example/project",
  "commit": "main",
  "publish_pull_request": false,
  "base_branch": "main",
  "allow_tests": true,
  "test_dir": "tests",
  "test_docker_image": "python:3.12-slim@sha256:<固定摘要>"
}
```

服务器要求仓库地址为 HTTPS GitHub URL。私有仓库可由服务端安全注入 `CODEGRAPH_GITHUB_TOKEN`，同时必须在 `CODEGRAPH_GITHUB_ALLOWED_REPOSITORIES` 显式列出允许访问的 `owner/repo`；请求体不能携带令牌。`publish_pull_request=true` 还要求 `allow_writes=true`，任务完成后会提交 `agent/<run_id>` 分支并调用 GitHub API 创建 Pull Request。网页测试必须由管理员设置 `CODEGRAPH_SERVICE_ALLOW_TESTS=true`，请求指定固定 Docker 镜像、测试目录和 `allow_tests=true`，测试只在无网络、只读挂载的容器中执行。当前只读任务可以进入 Redis Streams 并由多个 Worker 并发消费，写入任务仍在当前服务进程中等待 Human-in-the-loop 审批。

只查看代码图和记忆管理时不需要模型密钥。PowerShell 可以临时配置本地只读服务：

```powershell
$env:CODEGRAPH_WORKSPACE = (Resolve-Path projects/deepwiki-open).Path
$env:CODEGRAPH_INDEX = (Resolve-Path projects/codegraph-agent/artifacts/deepwiki-index.json).Path
$env:CODEGRAPH_RUNS_DIR = (Resolve-Path projects/codegraph-agent/artifacts).Path
$env:CODEGRAPH_MEMORY_DB = Join-Path $env:CODEGRAPH_RUNS_DIR "local-memory.sqlite"
$env:CODEGRAPH_MEMORY_NAMESPACE = "local-learning"
$env:CODEGRAPH_SERVICE_API_KEY = [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(32)).ToLowerInvariant()
Write-Host "在网页的本地服务访问密钥中输入：$env:CODEGRAPH_SERVICE_API_KEY"
uv run --project projects/codegraph-agent --extra service uvicorn --app-dir projects/codegraph-agent service:app --host 127.0.0.1 --port 8000
```

打开 `http://127.0.0.1:8000`，输入本次生成的临时服务密钥，再构建代码逻辑图。Agent 问答需要另外配置获准使用的 OpenAI 兼容端点。

要允许网页提交文件修改请求，管理员在 `.env` 中显式设置两个不同的 key：

```env
CODEGRAPH_SERVICE_ALLOW_WRITES=true
CODEGRAPH_SERVICE_APPROVAL_KEY=另外生成的高熵审批密钥
```

管理员重启服务后，页面勾选“本次允许 Agent 提交文件修改请求”。每个 `apply_replace`、`write_file` 或 `create_file` 都会暂停，显示 diff。你输入独立审批 key 并逐次批准后，后端才执行该次写入。拒绝、关闭浏览器或等待超过 300 秒会拒绝该补丁。审批 key 不应放在普通 `.env` 分享包或公开页面中。网页仍不能运行测试。

容器构建使用仓库根目录作为上下文：

```powershell
docker build -f projects/codegraph-agent/Dockerfile -t codegraph-agent .
```

Compose 默认把仓库工作区只读挂载。网页写入要在容器中落盘，管理员还需设置 `CODEGRAPH_WORKSPACE_READ_ONLY=false`，并确认容器用户对挂载目录有写权限。这会允许服务进程修改该目录，部署前必须单独评估。应优先把 Agent 工作区指向独立 Git worktree，而不是主开发目录。
