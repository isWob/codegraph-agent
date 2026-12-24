# CodeGraph Agent 从零到面试学习手册

本手册以当前仓库代码为准，面向想从零理解项目的 Python 初学者。目标不是背文件名，而是最终能自己把请求从入口一路追到结果，解释模型负责什么、程序负责什么、失败时怎样停止，并说明哪些能力还没有真实模型证据。

建议按课程顺序学习。每课先运行命令，再读指定函数，最后不看答案口头复述一次。项目已安装依赖，可在仓库根目录用 PowerShell 执行文中的命令。

## 0. 一句话理解项目

CodeGraph Agent 有三层。

1. **CodeGraph 代码知识层**用 Python AST 扫描代码，记录函数、类和部分静态关系，并按查询返回源码证据。
2. **Agent 执行层**用 LangGraph 先规划，再让模型在可用工具之间循环，最后核验计划完成情况。
3. **主机治理层**决定模型能读什么、能不能改文件、能运行什么测试、记忆能否持久化。

```mermaid
flowchart TD
    A[用户任务] --> B[主机准备固定仓库和索引]
    B --> C[Planning 结构化计划]
    C --> D[LangGraph call_model]
    D --> E{模型要用工具吗}
    E -->|是| F[程序解析参数并执行工具]
    F --> G[结果用 tool_call_id 回填]
    G --> D
    E -->|否| H[review_plan 核验计划]
    H --> I[最终回答与运行记录]
    J[AST 符号索引和静态图] --> D
    K[SQLite 长期记忆] --> D
    L[API / SVG 前端] --> A
```

`CodeGraph` 是静态代码关系图。`Agent` 是围绕模型的工具调用循环。当前 Planning、工具使用和计划核验是同一模型的不同调用节点，不是多个独立 Agent。项目没有 React 前端，也不保存模型隐藏推理内容。

## 1. 你先要知道的 Python 和 Agent 术语

### Python 术语

- **函数**：一段可被调用的代码，例如 `search(...)`。
- **类**：一组数据和相关方法，例如 `WorkspaceTools`。
- **字典**：用名字取值的数据结构，例如 `{"path": "a.py"}`。
- **异常**：程序报告失败的方式。`raise ValueError(...)` 主动报错，`try/except` 负责处理。
- **模块**：一个 Python 文件。`import agent_tools` 是引用另一个文件里的代码。
- **类型标注**：例如 `list[str]` 表示“预期是字符串列表”，帮助阅读和检查，不会替代运行时校验。

### Agent 术语

- **模型**理解用户文字并生成回答或工具请求。
- **Tool Use**是模型请求程序执行工具。模型不能凭工具说明直接访问文件。
- **Harness**是围绕模型的执行框架。它提供上下文、工具、权限、预算、观察和停止条件。
- **Planning**是开始行动前形成计划。
- **ReAct 风格循环**在这里指“模型发工具请求 → 程序执行 → 结果回到模型 → 继续或回答”。
- **Human-in-the-loop**指有风险动作需要人确认。本项目本地 CLI 每次文件修改都要求主机确认 diff。
- **Checkpoint**保存某次运行的状态，使失败或中断后能继续。
- **长期记忆**是跨运行保留的用户确认资料。本项目把它与单次运行 checkpoint 分开存储。

## 2. 文件导航和推荐阅读顺序

| 文件 | 负责什么 | 核心函数或类 |
|---|---|---|
| `codegraph_agent.py` | Python 索引、检索、静态图、CLI | `build_index`、`search`、`graph_neighbors` |
| `agent_tools.py` | 给模型可用的只读代码工具 | `tool_definitions`、`execute_tool`、`build_logic_graph` |
| `workspace_tools.py` | 固定工作区的读写和测试权限 | `WorkspaceTools` |
| `agent_runner.py` | OpenAI 兼容 HTTP 客户端、工具装配、命令行 | `ChatCompletions`、`_dispatch`、`main` |
| `langgraph_runner.py` | Planning、模型/工具循环、计划核验、续跑 | `build_graph`、`run_agent_langgraph` |
| `memory_store.py` | SQLite 用户批准的长期记忆 | `MemoryStore.add`、`recall`、`withdraw` |
| `service.py` | Bearer 鉴权 HTTP API 和前端静态文件；写入需双重门控 | `/v1/agent/runs`、审批 API、`/v1/graph`、`/v1/memory` |
| `frontend/` | SVG 代码图、Agent 提问、记忆面板 | `app.js` |
| `tests/` | 小仓库、fake model、mock HTTP 服务测试 | 每个测试模块 |
| `benchmarks/` | 固定检索任务与评测脚本 | `run_benchmarks.py`、`run_multi_repo_benchmark.py` |

完整学习顺序建议是 `codegraph_agent.py → agent_tools.py → workspace_tools.py → agent_runner.py → langgraph_runner.py → memory_store.py → service.py/frontend → tests/benchmarks`。

## 第 1 课：运行项目并认识索引

### 学习目标

会区分“建立索引”“搜索候选”“看源码”和“看静态关系”。明白搜索分数不是正确率。

### 运行建立索引

```powershell
python -B projects/codegraph-agent/codegraph_agent.py index projects/deepwiki-open --out projects/codegraph-agent/artifacts/deepwiki-index.json
```

输出包含文件数、符号数和错误数。符号包括函数、类以及少量模块/类级变量。索引是一份 JSON 结构化目录，不是训练出来的模型参数。

### 搜索与查看

```powershell
python -B projects/codegraph-agent/codegraph_agent.py search "查找哪个函数用真实源码片段校准代码引用的起止行号" --index projects/codegraph-agent/artifacts/deepwiki-index.json --mode graph --limit 5
python -B projects/codegraph-agent/codegraph_agent.py show api.services.codemap::_ground_citations --index projects/codegraph-agent/artifacts/deepwiki-index.json
python -B projects/codegraph-agent/codegraph_agent.py graph api.services.codemap::_ground_citations --index projects/codegraph-agent/artifacts/deepwiki-index.json
```

`search` 给候选符号和排序依据。`show` 给定义、签名、源码位置和证据。`graph` 给这个符号的调用者、被调用者和未解析调用。图边不是程序运行时 trace。

### 本次实际观察到的结果

重新索引后，DeepWiki-Open 有 73 个 Python 文件、780 个符号，语法或读取错误为 0。上面那条较完整的查询把 `api.services.codemap::_ground_citations` 排在第一位，位置是 `api/services/codemap.py` 第 197–217 行。

打开 `show` 会看到它在第 209 行调用 `_read_source`，第 215 行调用 `_locate_snippet`。`graph` 还能看到它被 `generate_codemap` 在第 304 行调用，也被一条 GBK 测试在第 43 行调用。`os.path.join` 留在 unresolved calls，因为此处静态关系规则无法确认目标符号。

读源码可以理解功能。模型生成的 citation 可能带有起止行号和 snippet。`_ground_citations` 读取真实文件，再让 `_locate_snippet` 按代码片段找真实位置，把 citation 行号更新为文件中的真实范围。

这也演示三种不同证据：BM25/词项排序只表示相关度，AST 边表示静态解析结果，源码片段才是解释代码行为时应继续核对的直接证据。

### 输出字段怎么理解

- `id` 是稳定符号 ID，格式通常为 `module::qualname`。
- `path` 是仓库内相对路径。
- `start`/`end` 是源码行号。
- `matched_fields` 显示名称、路径、文档、调用或源码字段中哪些匹配。
- `graph_evidence` 显示图关系如何影响排序。
- `score` 是内部排序值，不是概率或模型置信度。
- `unresolved_calls` 是当前静态规则无法确认目标的调用。

### 面试表达

> 我用 AST 建立可追踪到源码行的符号索引。检索结果包含文件、行号、片段和排序证据。关系图只表示静态分析确认的部分关系，动态分派会保留为未解析项。

## 第 2 课：`build_index` 怎样扫描仓库

入口在 [`build_index`](codegraph_agent.py#L265)。它不是把源码交给模型，而是按程序规则解析。

### 执行步骤

1. `Path(root).resolve()` 得到规范化仓库根目录，并确认是目录。
2. `_source_paths` 递归找 `.py` 文件。
3. 过滤隐藏目录、`.venv`、`node_modules` 等目录和符号链接。
4. `tokenize.open` 按文件编码读取源码。
5. `ast.parse` 把 Python 文本解析成 AST 树，不执行源码。
6. `_Definitions` 收集模块、类、函数、异步函数和模块/类变量。
7. 导入别名和相对导入规则构建跨文件查找表。
8. `_Calls` 收集调用表达式，再用保守规则解析能确认的调用目标。
9. 生成内容 fingerprint，保存版本化 JSON 索引。

### AST 可以做什么

比如源码：

```python
def read_plan(path):
    return open(path).read()
```

AST 会把 `FunctionDef(name="read_plan")` 和 `Call(open(...))` 表示成树节点。索引器因此能知道函数名、源码行、参数和调用表达式。

AST **不会**告诉我们运行时 `open` 一定指内置函数。函数可能被重定义，代码也可能通过反射或插件改变行为。所以项目保守地把调用边标为确认或未解析。

### `_Definitions` 为什么维护作用域

它维护 `self.scopes`。遇到模块中的 `run`，符号 ID 类似 `pkg.module::run`。遇到类方法，则类似 `pkg.module::Class.run`。若同一 ID 冲突，再加行号后缀。这避免不同模块里的同名函数混在一起。

### 索引里一条符号记录长什么样

```json
{
  "id": "pkg.api::run",
  "module": "pkg.api",
  "path": "pkg/api.py",
  "name": "run",
  "kind": "function",
  "start": 10,
  "end": 18,
  "signature": "def run(path)",
  "docstring": "Read a repository file.",
  "source": "def run(path): ...",
  "calls": [],
  "called_by": [],
  "unresolved_calls": []
}
```

`calls` 只放当前规则确认目标的调用边，`unresolved_calls` 则保留调用表达式和行号。源码片段会被限制长度并过滤常见凭据。索引顶层保存格式版本、文件数、符号数、模块清单和源码 fingerprint。

### 为什么扫描多遍

第一遍先收集所有函数和类，生成全仓库的 `definition_lookup`。后续再解析调用。这样 A 调用在源码后面才定义的 B 时，解析器仍能找到 B。若逐文件扫描到一处就立刻解析，在遇到 A 时可能还没看到 B。

模块名冲突会作为 warning 记录，冲突文件用 synthetic module ID 区分，不把两个文件静默合并。

### 面试追问

**问：为什么 AST 不 import 源码？**

答：导入会执行模块顶层语句，可能触发网络访问、写文件或其他副作用。AST 解析可以读取结构而不执行被索引代码。

**问：为什么未解析关系不强行连边？**

答：把不确定调用当真实调用会制造错误图。项目选择保留未解析证据，牺牲一部分召回来避免错误关系伪装成事实。

### `build_index` 的分阶段执行图

```text
输入 root
  ↓
规范化 root 与检查参数
  ↓
_source_paths 找出可处理的 .py 文件
  ↓
文件路径 → 模块名，并处理重名
  ↓
读取文本 → ast.parse → parsed
  ↓
第一遍 _Definitions 收集全仓库符号 → definition_lookup
  ↓
逐文件记录 imports/aliases，解析继承和部分函数调用
  ↓
第二遍补跨模块导入调用 + 建反向边 called_by
  ↓
fingerprint + 返回结构化 index
```

函数开头的校验负责拒绝错误输入。`Path(root).resolve()` 把相对路径变成绝对路径，`is_dir()` 确认它是目录。`max_file_bytes` 必须是正整数。这里 `type(x) is int` 也会拒绝 `True`，因为在 Python 中 `bool` 是 `int` 的子类。

### `_source_paths` 具体筛了什么

它调用 `os.walk(..., followlinks=False)`，只保留：

- 扩展名为 `.py` 的普通文件。
- 文件名不以点号开头。
- 文件和其路径中的目录都不是符号链接。
- 文件大小不超过上限。
- 目录不属于默认忽略名单，例如 `.git`、`.venv`、`node_modules`、`build`、`dist`。

文件名会排序，因此相同仓库多次运行时遍历顺序稳定。它返回的是待分析文件，不是已经成功解析的文件。某文件即使在这一步通过，也可能在读取或 AST 解析时失败。

### 路径怎样变成模块名

`_module_for` 会把路径分隔符和 `.py` 后缀转成点分隔模块名。例如：

```text
api/services/codemap.py → api.services.codemap
api/services/__init__.py → api.services
```

如果 `pkg/__init__.py` 和 `pkg.py` 同时映射到 `pkg`，代码优先保留包初始化文件，其余文件生成带短 hash 的 synthetic module ID，并把碰撞写入 `warnings`。这是为了让不同文件仍能有不同符号 ID。

### 读取源码和创建 AST

```python
with tokenize.open(file) as stream:
    source = stream.read()
tree = ast.parse(source, filename=rel)
parsed[rel] = (tree, source)
```

`tokenize.open` 会尊重 Python 源文件开头声明的编码。`ast.parse` 只构造语法树，不执行顶层代码。成功的文件进入 `parsed`。遇到 `SyntaxError`、编码错误或文件 I/O 错误，会把路径和错误类别放到 `errors`，扫描继续处理其他文件。

因此本地输出的 `file_count=73` 是被筛选的源码文件数，`parse_errors=0` 才表示这 73 个文件全部通过读取和语法解析。

### 为什么先收集定义再解析调用

程序先为每个 AST 创建 `_Definitions` visitor。visitor 访问函数、类和模块/类变量，得到每个符号的 ID、限定名、行号、签名、docstring 和源码片段。随后构建：

- `definition_lookup[(module, qualname)] -> symbol_id`，后续用它从导入/名称找目标。
- 顶层函数还加入 `(module, name)` 这种快捷键。
- `class_ids` 保存类 ID，用于确认一个局部变量是否由某个已知类创建。

若查找键映射到两个不同符号，程序将该键设为 `None`。这代表歧义，不能选择其中一个假装正确。

例如同一个模块里有两个同名 `parse`，调用 `parse()` 时静态分析不能只靠名字确认目标。

### `_Definitions` 里一条 symbol 怎样生成

访问类/函数时 `_add` 先组合：

```text
module::当前作用域.名字
```

它读取 AST 节点 `lineno` 和 `end_lineno`，用 `ast.unparse` 形成一个便于搜索显示的签名，用 `ast.get_docstring` 取说明文字。源码 excerpt 截到 5000 个字符，并经过 `redact_text` 屏蔽常见凭据。

`visit_ClassDef` 和 `visit_FunctionDef` 用 `scopes` 栈表示嵌套关系。进类时 push 类名，递归访问方法；离开类时 pop。异步函数复用同一逻辑，因为 `visit_AsyncFunctionDef = visit_FunctionDef`。

赋值语句只会把模块级和类级名字登记为变量。函数局部变量不入索引，避免海量局部临时名污染搜索。

### imports 和 aliases 为什么要分开存

两个例子：

```python
import pkg.worker as worker
from pkg.api import run_task as run
```

第二种导入会形成符号别名：本地名字 `run` 对应 `(pkg.api, run_task)`。第一种是模块别名：本地名字 `worker` 对应 `pkg.worker`。调用解析时需要这两类不同关系，不能用单一字符串表混在一起。

相对导入由 `_resolve_from` 根据当前文件所在包计算绝对模块名。例如 `from ..common import read` 会先转换相对层级，再查定义表。

当前实现还有一项边界：构建每文件 aliases 时使用 `ast.walk(tree)` 收集 Import 节点，包括函数体里的局部 import。因而局部导入可能被扩大为文件级别别名。严格处理 Python 词法作用域还需要给每个函数建立独立 import map。面试时可主动指出这是一个待改进点，不能声称支持全部导入语义。

### 调用边怎样解析

`_Calls` 只记录 `Call` 节点的表达式和行号。例如：

```python
helper()        # expr=helper, attr=helper
self.save()     # expr=self.save, attr=save
pkg.read()      # expr=pkg.read, attr=read
```

再由 `build_index` 按一定顺序尝试有限规则：

1. `self.method()` 或 `cls.method()`，在同类限定名中查找。
2. 简单局部变量 `obj = Class()`，后续 `obj.method()` 按已知 class 定义查找。
3. `from module import symbol` 导入的名字。
4. 当前文件内唯一同名函数。
5. 通过导入模块别名解析点分隔模块属性。

成功时加入 `calls`，并带 `resolution` 说明依据是哪一类规则。失败时放入 `unresolved_calls`。如果整个仓库只有一个同名符号，最多加 `candidate`，仍不会自动升级为确认边。

这里是“尽力但保守”的静态解析器，不是完整 Python 类型检查器。它不会运行代码来跟踪对象的真实类型。

### 继承边和反向边

类节点会保存文字形式的 `bases`。如果基类是当前文件唯一已知类，或可经已知导入找到，代码会加 `inherits` 关系。最后遍历每条正向调用/继承边，给目标符号补充反向关系：

- A 的 `calls` 指向 B 后，B 的 `called_by` 添加 A。
- Child 的 `inherits` 指向 Parent 后，Parent 的 `inherits_from` 添加 Child。

所以在图查询时，可以从函数查它调用谁，也能从函数查谁调用它。

### 指纹、落盘和 freshness

`_fingerprint` 按文件相对路径和文件原始字节计算 SHA-256 汇总值。源码任意位置变化，通常会得到不同 fingerprint。它不保存 git commit，而是本地源码快照标识。

`save_index` 先把 JSON 写到同目录临时文件，成功后 `os.replace` 替换目标文件，避免中途退出留下半个 JSON。`load_index` 检查格式版本、路径、计数、符号 ID 和关系目标是否存在。`index_is_fresh` 重新扫描并计算 fingerprint，判断索引是否仍对应当前源码。

当前索引是全量重建，没有逐文件增量缓存。对大仓库，每次全量扫描可能较慢，是后续可实现的优化点。

## 第 3 课：检索和 CodeGraph 的边

入口是 `search(index, query, mode, limit)`。

### 三种模式

1. `lexical`：透明的字段词项匹配基线。
2. `hybrid`：各字段分别计算 BM25，再按字段权重合并，加精确符号名/路径分。
3. `graph`：先做 hybrid 排序，再从前若干种子查看一跳调用、调用者和继承关系，为相关符号加少量分数。

### BM25 直觉

BM25 同时看：

- 查询词是否出现在候选字段。
- 词在当前符号字段中出现多少次。
- 这个词在整个索引里常不常见。
- 字段是否很长。

项目对名称、路径、签名、文档、调用和源码设不同权重。名称和文档通常比源码大段文字权重大。BM25 是检索排序函数，不是 embedding，也不会理解完整句子的语义。

可以把核心式子粗略看成 `IDF × 词频 / 长度归一化项`。罕见而匹配的词通常比“function”这样的常见词有用。当前代码对各字段分别建 postings，再按字段权重求和，并增加精确符号名和路径匹配分。

### CodeGraph 的具体含义

图节点是符号 ID。边包含 `from`、`to`、关系、调用行号和解析类型。例如函数 A 第 23 行调用函数 B，就可以有 A 到 B 的 `calls` 边。图搜索不重新解析代码，而是利用索引已经建立的边。

### 评测

现有单仓库题集包含 15 题和 16 题。新增三仓库开发集有 12 题，9 题可回答、3 题无答案。当前 hybrid 和 graph 可回答问题 Hit@5 都是 9/9。

这个成绩只能说明手工开发集表现。题目知道目标、非盲测且样本很小。无答案分数阈值只是一条开发曲线，不是校准过的置信度。

Hit@5 的分母只算可回答题。MRR@5 取正确目标首次出现位置的倒数并平均，未进入前五名记 0。多目标题按最靠前的正确目标计算。

## 第 4 课：给模型的工具是什么

入口在 `agent_tools.py`。

- `tool_definitions()` 把工具名、用途和 JSON 参数 schema 给模型。
- `execute_tool(index, name, arguments)` 先核对参数，再调用 Python 函数。
- `search_code` 调用 `cg.search`。
- `inspect_symbol` 按 ID 查源码记录。
- `trace_symbol` 返回有界的静态关系子图。
- `build_logic_graph` 在关系子图上补充节点说明、类型、签名、文件和行号，给模型或网页使用。

模型发请求不等于工具已执行。真正执行的是主机进程。执行后工具结果会绑定到相同 `tool_call_id`，再放回下一次模型输入。

Schema 是给模型看的接口说明，Python 分发器仍会再次检查参数。`build_logic_graph` 从已索引关系构建子图，不会让模型自己补写调用边。

## 第 5 课：工作区工具和 Human-in-the-loop

核心类是 `WorkspaceTools`。主机创建它时固定根目录、测试白名单、是否允许写入和审批回调。模型不能通过工具参数改这些能力。

### 路径安全

`_path` 检查绝对路径、`..`、符号链接、隐藏文件、`.env`、密钥文件扩展名及工作区边界。文件读取还有大小上限和常见凭据脱敏。

### 写文件三种方式

- `apply_replace`：读取当前文件，给 expected SHA-256 和旧/新文本，旧文本必须恰好出现一次。
- `write_file`：对已存在文件整体替换。读取时的哈希如果过期就拒绝。
- `create_file`：创建新文件；目标已存在时拒绝覆盖。

三者都需要主机 `approval_callback`。CLI 回调会显示 diff，要求人工输入 `YES`。这才是 Human-in-the-loop。模型只提出候选补丁，没有权限自行批准。

### 原子写和哈希

整文件写入先将完整内容写入同目录临时文件并 `fsync`，确认文件哈希仍与批准时一致，再用 `os.replace` 发布。新文件创建用排他 hard link，避免审批期间出现同名文件后被覆盖。

这是文件级控制，不是跨文件事务。多个文件修改失败时不会整体回滚。

### 测试

测试命令固定为 Python unittest discover，不接收模型传入的 shell 命令。宿主机模式仍使用当前用户权限。Docker 模式使用固定镜像、断网、只读仓库、非 root、移除 capabilities 和资源上限。当前 Docker Engine 未启动，因此只通过 mock 验证命令参数，不能声称真实沙盒已实跑。

### 审计日志保护什么

`execute` 会先写 started，再运行工具，再写 completed。若 started 审计失败，写入操作不会开始。审计不保存源码或补丁正文，而保存工具名、调用 ID、参数摘要、结果状态和耗时。如果文件已经改好但 completed 日志失败，工具返回 outcome 可能已改变。正确恢复动作是重新读文件和检查 SHA-256，不是无条件重放写入。

## 第 6 课：模型 HTTP 请求和自定义旧循环

`ChatCompletions` 构造 OpenAI 兼容的 `/chat/completions` 请求。远程端点要求 HTTPS，拒绝带凭据 URL 和 HTTP 重定向，避免把 bearer token 发送到另一个目标。

请求包含模型名、messages、工具定义和 `tool_choice=auto`。客户端检查响应中有 assistant message，再把供应商格式转换成项目内部的 `message`、`finish_reason` 和 `usage`。HTTP 错误时不打印供应商原始 body，减少源码或密钥意外进日志的机会。

`_tool_catalog` 合并代码只读工具与工作区工具。写入和测试 schema 只在主机明确开放时出现。

`_dispatch` 把模型返回的名字路由到固定 Python 函数，再重复检查主机 capability。写入成功后立即重建索引，下一轮观察到的是新代码。

旧版 `run_agent` 仍保留作对照。主要循环如下：

1. 把当前 messages 发给模型。
2. 验证角色、结束状态和工具调用 ID。
3. 解析 JSON arguments，执行工具。
4. 把结果用 `tool_call_id` 关联后追加到 messages。
5. 再调模型，直到无工具请求或预算耗尽。

CLI 默认走新版 LangGraph。

## 第 7 课：LangGraph Planning、ReAct 和核验

`CodeAgentState` 是图上的状态，主要保存消息、计划、工具事件、调用数、usage 和最终状态。

```text
plan_task → call_model → execute_tools ↺ call_model → review_plan → END
```

- `plan_task` 不给工具，要求模型输出 JSON 目标、步骤和完成标准。程序检查范围和字段，不符合就停止。
- `call_model` 检查调用预算和上下文上限，再调用模型。
- `execute_tools` 解析并执行每个工具请求，把结果和 `tool_call_id` 配对。
- 模型没要工具而准备结束时，如果启动了 Planning，则进入 `review_plan`。
- `review_plan` 只看计划、工具成功/失败事件和最终回答，输出已完成和未完成步骤。

计划核验只允许返回原计划中的 step id。未知 ID 会被丢弃，没提到的步骤会补到未完成列表。它能核对结构与工具失败，但核验模型和执行模型是同一个配置，因此不能叫独立客观评审。

这是 ReAct 风格工具循环加结构化 Planning。Planner、主执行循环和核验节点共享同一个模型，但每次有不同提示和输入。核验属于模型自评，不能拿来当客观独立评分。

模型调用预算包含 Planning 与核验调用。如果预算耗尽，计划核验会记录 `not_run_budget`，不会悄悄假装核验成功。

## 第 8 课：checkpoint 与续跑

- `MemorySaver` 是进程内 checkpoint，进程退出后不保留。
- SQLite checkpoint 可跨进程保存 LangGraph 状态。
- `--thread-id` 标识一次运行。
- `--resume` 会读取原状态，并比较任务哈希、仓库索引指纹、模型、工具权限、预算和记忆版本。

Checkpoint 里会有完整 messages 和源码上下文，属于敏感数据。应该限制目录权限和留存期限。它不等于分布式任务系统，没有多副本租约或队列。

续跑校验的不只是 thread id。运行 metadata 还保存任务 SHA-256、仓库索引 fingerprint、模型端点和名称、工具 schema 哈希、写入/测试权限、测试后端和 memory 版本。配置变了就拒绝接着跑，防止旧状态带着原授权继续执行。

长期记忆是另一回事：`MemoryStore` 中用户确认的事实跨任务存在；checkpoint 是某次执行过程的快照。

## 第 9 课：SQLite 长期记忆

`MemoryStore` 保存 `scope`、类型、主题、内容、来源、原因、哈希、创建/更新时间、过期时间和 supersedes 关系。SQLite WAL 适合本机小规模并发读写。

- `add` 必须收到明确确认，记忆更正可以通过 supersedes 把旧记录停用。
- `recall` 仅在同一 scope 下按关键词召回最多几条。
- `withdraw` 通过审计事件撤回。
- 服务默认按仓库路径和认证命名空间隔离。修改 namespace 或 API Key 会影响默认召回 scope。

这不是向量数据库或自动学习。用户必须手工批准；没有自动从模型回答写入记忆。

SQLite 数据库可能还伴随 WAL 文件，其中会包含用户记忆原文。scope 由仓库和 namespace 组合而成。TTL 过期或用户撤回后，记忆不参与召回。

## 第 10 课：HTTP API 与前端

`service.py` 提供：

- `GET /health` 服务状态。
- `POST /v1/agent/run` 同步只读兼容接口。
- `POST /v1/agent/runs` 启动异步 Agent 任务，`GET /v1/agent/runs/{run_id}` 查询状态。
- `POST /v1/agent/runs/{run_id}/approvals/{approval_id}` 提交逐次补丁审批。
- `POST /v1/graph` 局部代码逻辑图。
- `/v1/memory` 记忆列表、保存和撤回。
- `/` 静态前端。

受保护 API 用 Bearer key。前端的 `app.js` 用 `fetch` 发同源请求，使用 SVG 建节点和边，选择节点时显示签名、说明和行号。网页写入需管理员开启 `CODEGRAPH_SERVICE_ALLOW_WRITES`，且有另一个独立审批 key。每次 Agent 写入会暂停，前端显示 diff，人的 approve/reject 结果通过审批 API 回到执行线程。等待超过 300 秒会拒绝补丁。记忆写入前，浏览器 `confirm`，请求还必须有 `X-Memory-Confirmation: SAVE`。

前端使用 HTML/CSS/原生 JavaScript，没有 React。HTTP API 默认只读，配置管理员开关后网页能提交文件修改请求并逐次等待审批。容器 Compose 默认将工作区只读挂载；容器内要生效还需管理员明确切换可写挂载和工作树权限。服务仍缺少 SSO、RBAC、完整多租户管理、外部限流和告警。

数据流是“输入符号 ID → POST `/v1/graph` → `build_logic_graph` → JSON nodes/edges → SVG”。点击节点时右侧显示说明和源码范围。源码文本通过 `textContent` 放入页面，而不是当 HTML 解析。记忆保存先由浏览器确认，再带 `X-Memory-Confirmation: SAVE` 请求 API。

## 第 11 课：测试、评测与如何讲项目

运行测试：

```powershell
uv run --locked --project projects/codegraph-agent --extra service --extra dev python -B -m unittest discover -s projects/codegraph-agent/tests -v
uv run --locked --project projects/codegraph-agent --extra dev ruff check projects/codegraph-agent/agent_tools.py projects/codegraph-agent/memory_store.py projects/codegraph-agent/langgraph_runner.py projects/codegraph-agent/agent_runner.py projects/codegraph-agent/service.py projects/codegraph-agent/benchmarks/run_multi_repo_benchmark.py
```

58 项测试使用 fake model 和本地 mock HTTP，不产生模型费用。它们验证控制流、工具结果配对、CLI 和网页 Human-in-the-loop、路径限制、记忆确认、checkpoint 续跑和 API 鉴权。它们不能替代真实模型任务评测。

真实模型端到端尚未验证。项目目录当前没有 `.env`。我之前误覆盖并删除了原本存在的 `.env`，没有读或发送其中内容。需要从你的安全备份恢复，不要把密钥发到聊天。

### 真实运行遇到 502 的案例

在一次本地真实模型运行中，服务端保存的 `result.json` 表明：运行了 8 次模型调用、13 次工具调用，状态为 `model_call_limit`，没有得到最终回答。工具 trace 还发现 `build_logic_graph` 出现在模型工具清单，却曾经漏接到 `_dispatch`，导致工具返回 `unknown_tool`。这个分发缺陷已修复，服务默认模型调用预算提高到了 12；当前代码需要重启服务后才会生效。

该次运行的 `result.json` 中各轮 usage 合计 prompt tokens 约 99,664，说明每轮都把历史消息重新发给模型，工具结果会累积。遇到类似预算停止，不要只把上限无限提高。应先读 `result.json` 和 `workspace_trace.jsonl`，找出循环调用或大工具输出，再缩小任务或减少重复上下文。服务现在会把 `status`、调用次数、run id 和提示放进 502 响应。

### 90 秒面试介绍

> 我实现了一个 Python 仓库 CodeGraph Agent。索引器用 AST 收集符号和部分静态调用关系，BM25 与图扩展返回源码证据。LangGraph 先生成结构化计划，再执行模型工具循环，并在结束时核验计划步骤。模型能构建带源码位置和说明的逻辑图。CLI 与网页都支持受 Human-in-the-loop 保护的文件修改，网页写入由管理员双重开关控制，逐次审阅 diff 后执行。SQLite 用于 checkpoint 续跑与用户确认的项目长期记忆，两者分开管理。项目有原生 SVG 图形界面。58 项测试使用 fake model 和本地 mock 服务，真实模型修复成功率和 Docker 真实运行尚未验证。现有评测包含小型手工单仓库题集和三仓库开发集，都不是盲测。

### 面试必须主动说的限制

- AST 关系是静态近似，不能代表运行时全貌。
- Planning 核验由同一模型完成，不是独立裁判。
- 三仓库 12 题开发集太小且非盲测，9 个可回答问题 Hit@5 9/9 不能表示泛化准确率。
- Fake model 测试验证程序路径，不证明真实模型会正确改代码。
- Docker 测试参数经过 mock，真实容器没有运行。
- HTTP 服务是原型，缺企业 SSO/RBAC、多租户、外部限流和生产运维闭环。

## 第 12 课：从零开始的第一次学习练习

本课不需要模型密钥：

```powershell
python -B projects/codegraph-agent/codegraph_agent.py index projects/deepwiki-open --out projects/codegraph-agent/artifacts/deepwiki-index.json
python -B projects/codegraph-agent/codegraph_agent.py search "查找哪个函数用真实源码片段校准代码引用的起止行号" --index projects/codegraph-agent/artifacts/deepwiki-index.json --mode graph --limit 5
python -B projects/codegraph-agent/codegraph_agent.py show api.services.codemap::_ground_citations --index projects/codegraph-agent/artifacts/deepwiki-index.json
python -B projects/codegraph-agent/codegraph_agent.py graph api.services.codemap::_ground_citations --index projects/codegraph-agent/artifacts/deepwiki-index.json
```

看完结果后，练习回答三句：

1. 索引器把什么内容存成了符号记录？
2. 为什么 `graph` 里的边不能叫运行时 trace？
3. 为什么 `search` 的 score 不能说成模型正确概率？

这份手册是全项目的路线图。学习过程中应该回到源代码看每一步，而不是把文档当作源码行为的替代品。
