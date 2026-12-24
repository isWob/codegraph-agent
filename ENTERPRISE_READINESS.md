# CodeGraph Agent 的能力边界和落地状态

更新时间：2026-12-23

## 名称为什么叫 CodeGraph Agent

- **CodeGraph** 是 Python AST 构建的代码符号图。函数、类和模块变量形成节点，部分可解析的调用、导入、继承关系形成边。
- **Agent** 是由 LangGraph 编排的模型工具循环。模型能选工具并根据结果决定继续查代码还是结束。
- 代码图提供仓库上下文，工具循环利用这些上下文执行查找、读取和受控修改。

当前图只覆盖 Python 的静态近似关系。反射、动态分派、运行时插件和复杂依赖注入可能无法建边。

## 模型能做什么

在本地 CLI 中，主机配置后，模型可以搜索符号、查看源码、追踪关系、读取文件、搜索文本、申请精确替换、整文件重写、新建文件和运行批准的测试。

每种工具由程序执行。模型不能自己打开任意磁盘路径、执行任意 Shell 或打开主机未授予的能力。CLI 和 HTTP 写入默认关闭。CLI 每次要主机确认；网页还需要管理员开关、独立审批 key 和每个 diff 的逐次批准。网页 API 不开放测试工具。

## 与企业 Coding Agent 的差距

| 能力 | 当前项目 | 企业系统仍需完成的工作 |
| --- | --- | --- |
| 仓库理解 | Python AST、BM25、部分调用/继承图 | 多语言解析、增量索引、大仓库性能和盲测验证 |
| 模型闭环 | LangGraph 模型/工具循环、预算、上下文上限 | 真实任务集上的计划、工具选择、修复成功率和成本评估 |
| 文件修改 | 精确替换、整文件重写、新文件创建、SHA-256、逐次人工确认 | 多文件补丁工作区、Git 分支/工作树自动管理、冲突恢复和审阅 UI |
| 测试执行 | 固定 unittest 命令、主机白名单；可选 Docker 断网只读后端 | 语言/构建系统适配、正式沙盒集成、制品缓存和测试报告管理 |
| 运行恢复 | SQLite checkpoint、固定 thread id、配置核验后续跑 | 分布式队列、租约/锁、多副本协调、用户任务 API 和取消流程 |
| 服务安全 | Bearer Key、并发上限、默认禁写、独立人工审批 key、远端代码上传显式开关 | 组织身份/RBAC、边缘限流、密钥轮换、出口策略、SIEM 和留存策略 |
| 可观测性 | 请求摘要、usage、工具事件、工作区两阶段 trace | 结构化 span/trace backend、告警、仪表盘和故障运营流程 |
| 评测 | 两套原有单仓库集，加三仓库 12 题检索集；确定性 fake model 测试 | 独立盲测、多语言任务修复基准、真实模型失败分析与线上回归集 |

## 当前可以怎样使用

- **代码理解**：用离线索引、搜索、`show` 和 `graph` 查代码，不需要模型 Key。
- **模型辅助阅读**：配置 OpenAI 兼容模型后由 LangGraph 运行只读工具循环。
- **本地受控修改**：CLI 显式打开写入后，模型可以请求精确替换、完整重写和新文件创建。用户每次审阅 diff。
- **网页受控修改**：服务管理员先用 `CODEGRAPH_SERVICE_ALLOW_WRITES=true` 开放能力，再用不同于 Bearer API Key 的 `CODEGRAPH_SERVICE_APPROVAL_KEY` 逐次批准待处理 diff。审批请求最多等待 300 秒，超时拒绝。网页不开放测试工具。
- **容器工作区**：Compose 默认只读挂载仓库，所以网页审批后也不能写入容器工作区。启用网页写入时还必须由管理员把 `CODEGRAPH_WORKSPACE_READ_ONLY=false`，并确认容器用户的宿主机目录权限。应优先挂载专用 Git worktree。
- **测试反馈**：显式批准测试目录后，使用宿主机固定 unittest 命令，或指定固定 Docker 镜像运行断网只读测试容器。
- **长请求续跑**：使用 SQLite checkpoint 和稳定 thread id。续跑时必须保持任务、模型、仓库指纹和权限设置一致。
- **团队试用**：HTTP API 绑定固定仓库。网页写入默认关闭；配置双密钥人工审批后可申请逐个补丁。当前没有多租户身份管理或组织 SSO，建议留在本机或受控隔离环境。
- **逻辑图与前端**：模型工具和网页共用 `build_logic_graph`；节点包含类型、说明和源码位置，边包含关系和行号。网页使用原生 HTML/CSS/JavaScript/SVG，没有 React。
- **Planning 与 ReAct 风格循环**：生产入口默认先调用 LangGraph Planning 节点，再运行工具请求、观察和继续判断。Planner 与执行器共享同一个模型，不是独立规划 Agent。当前不保存隐藏思维链。
- **长期记忆**：SQLite 保存用户确认的偏好、约束、项目说明和代码发现，包括来源、原因、内容哈希、TTL、更正和撤回事件。模型只读召回并在当前源码里核实，不自动写入。HTTP 服务按仓库与认证 Key/配置 namespace 隔离记忆。

### 最新检索开发集

`benchmarks/multi_repo_tasks.jsonl` 覆盖 CodeGraph Agent、DeepWiki-Open 和 Open Deep Research 三个 Python 仓库。9 个可回答任务的 hybrid 与 graph Hit@5 均为 9/9。另有 3 个无答案问题，用原始分数阈值画出拒答取舍曲线。阈值 40 在这 3 个问题上全部拒答，但它没有留出集校准。题目由开发者手工编写，规模小且非盲测，所以这只是更广的开发集，不是泛化性能证明。

### 用 Git worktree 隔离一次真实修改

把 CLI 工作区指向独立 Git worktree，可以让主工作区保持原样。以下命令只作为流程示例，需在你自己的 Git clone 中执行：

```powershell
$taskWorkspace = "projects/deepwiki-worktrees/agent-task-001"
git -C projects/deepwiki-open worktree add -b agent/task-001 $taskWorkspace HEAD
python -B projects/codegraph-agent/codegraph_agent.py index $taskWorkspace --out projects/codegraph-agent/artifacts/task-001-index.json
```

然后把 CLI 的 `--workspace` 指向 `$taskWorkspace`，`--index` 指向新索引。完成后审阅 `git -C $taskWorkspace diff` 和测试结果，再决定是否提交或删除 worktree。CodeGraph 的模型工具无法替你运行 Git 命令。

## 明确不宣称

- 没有真实模型自动修复成功率或线上费用指标。
- fake model 的测试证明的是代码控制流，不证明任意模型会选对工具或写出正确补丁。
- Docker 测试后端命令通过 mock 参数测试。当前 Docker Engine 未运行，尚未真实启动沙盒容器。
- HTTP API 当前不是已通过企业安全审查的公网生产服务。

## 下一阶段落地顺序

1. 先在独立 Git worktree 中运行模型，完成一个小型、可回滚的真实 bugfix。
2. 记录一次真实 trace、模型和搜索配置、模型 token usage、修改 diff 及测试结果。
3. 建立由另一人标注的固定任务集，评估代码定位和修复成功率。
4. 为多个文件的补丁添加独立工作树提交与回滚流程。
5. 组织内部署前补齐身份认证、密钥轮换、限流、日志留存和漏洞扫描。

真实模型调用会上传任务和源码上下文，并可能产生费用。每次在线实验应在已批准的仓库和服务账户中执行。
