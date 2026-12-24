"""无需第三方依赖的 Python 仓库索引与可解释代码检索。

扫描器用 ``ast`` 解析源码，不导入或执行被索引的代码。
静态关系采取保守策略，无法解析的动态分派会保留为未解析状态。
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import math
import os
import re
import sys
import tokenize
from collections import Counter, OrderedDict, defaultdict
from pathlib import Path, PurePosixPath
from threading import RLock
from typing import Any

INDEX_VERSION = 3 # 索引格式版本
DEFAULT_IGNORES = {".git", ".hg", ".svn", ".venv", "venv", "env", "node_modules",
                   "__pycache__", "site-packages", "build", "dist", "target", ".mypy_cache"} # 默认忽略目录
STOP = {"a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "how", "in", "is",
        "it", "of", "on", "or", "the", "to", "what", "where", "which", "with", "this", "that",
        "函数", "代码", "模块", "文件", "怎么", "如何", "什么", "这个", "一个"} # 中英文停用词，分词后过滤
_SECRET_PATTERNS = [
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----[\s\S]*?-----END (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(r"(?i)\b(api[_-]?key|access[_-]?token|client[_-]?secret|password|secret|token)(\s*[:=]\s*['\"]?)[A-Za-z0-9_./+=-]{12,}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]{12,}={0,2}"),
] # 常见凭据格式的正则表达式，用于索引前屏蔽敏感信息。


def redact_text(text: str) -> tuple[str, int]: # 脱敏
    """
    源码建立索引或展示给模型前，屏蔽常见凭据格式。
    **凭据脱敏（redact）函数**，作用：在把源码发给模型、建立索引之前，把密钥、token、apikey 这类敏感内容替换成 `[REDACTED]`，同时尽量保留原换行，避免打乱代码行号
    """
    count = 0
    out = text
    for pattern in _SECRET_PATTERNS:
        if pattern.groups >= 2:
            def replacement(m):
                prefix = m.group(1) + m.group(2)
                return prefix + "[REDACTED]" + "\n" * m.group(0).count("\n")
            out, n = pattern.subn(replacement, out)
        else:
            out, n = pattern.subn(lambda m: "[REDACTED]" + "\n" * m.group(0).count("\n"), out)
        count += n
    return out, count # 返回：脱敏后的文本 + 屏蔽条数。

# 为常见仓库分析问题提供一组小型、显式的词汇映射规则。
ALIASES = {
    "引用": "citation citations", "证据": "citation snippet source", "校准": "ground citation",
    "行号": "line start end", "片段": "snippet source", "代码地图": "codemap",
    "代码地图骨架": "codemap skeleton", "初始结构": "skeleton", "补充": "enrich enrichment",
    "重试": "retry attempts", "修复": "repair", "尾逗号": "trailing comma",
    "路径越界": "path traversal escape", "目录穿越": "path traversal escape",
    "文件": "file source", "读取": "read source", "流式": "stream collect",
    "依赖": "import dependency", "调用方": "caller calls", "被谁调用": "caller calls",
    "调用链": "calls graph", "导入": "import", "地图": "map", "搜索": "search query",
    "source lines": "start_line end_line lineno line tracking",
    "line numbers": "start_line end_line lineno",
    "text chunk": "LineTrackingTextSplitter chunk splitter",
    "each chunk": "LineTrackingTextSplitter chunk splitter",
    "url path": "quote_git_ref percent encoding",
    "encode a branch": "quote_git_ref percent encode url",
    "tokenizer library": "tiktoken token count_tokens",
    "nested directories": "recursive walk read_all_documents",
    "clean state": "reset_database reset index",
    "indexed database": "prepare_db_index embedding vector",
    "repository retriever": "prepare_retriever retrieval",
    "active checked out branch": "detect_default_branch git branch",
}


TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z_0-9]*|[0-9]+|[\u4e00-\u9fff]+")

def _tokens(text: str) -> list[str]: # 分词
    """
    规范化代码标识符；不依赖第三方库，对中文生成有重叠的字元片段。
    **轻量、无依赖的自定义分词器（不是 BPE /jieba）**，专门给代码标识符 + 少量中文文本做特征切分
    """
    out: list[str] = []
    for raw in TOKEN_RE.findall(text.lower()):
        # 对中文做**重叠 n-gram**：
        # - 短词（≤3 字）保留原词
        # - 一定生成所有连续二元组（2-gram）
        # - 长词额外生成连续三元组（3-gram）
        # 例子：`断桥残雪`
        # 会得到：`断桥`、`桥残`、`残雪`，再加 `断桥残`、`桥残雪`。
        if "\u4e00" <= raw[0] <= "\u9fff":
            if len(raw) <= 3:
                out.append(raw)
            out.extend(raw[i:i + 2] for i in range(len(raw) - 1))
            if len(raw) > 3:
                out.extend(raw[i:i + 3] for i in range(len(raw) - 2))
        # - 驼峰拆分：`savePlan` → `save plan`
        # - 下划线拆分：`save_plan` → `save`、`plan`
        # 然后对每一小段做简单归一：
        # - `ies` → `y`：`categories` → `category`
        # - `ing` 结尾：去掉 ing，双写尾字母还原（`running` → `run`）
        # - `ed` 结尾：去掉 ed
        # - 末尾 `s`（非 `ss`）：去掉 s，简单处理复数
        # 最后过滤停用词 `STOP`，只把有效词放进结果。
        else:
            parts = re.sub(r"([a-z])([A-Z])", r"\1 \2", raw).lower().split("_")
            for part in parts:
                for token in re.findall(r"[a-z]+|[0-9]+", part):
                    # 使用小型词形归一规则，不引入通用词干提取器。
                    # 仅合并常见复数和时态变化，尽量保留标识符可读性。
                    if len(token) > 5 and token.endswith("ies"):
                        token = token[:-3] + "y"
                    elif len(token) > 4 and token.endswith("ing"):
                        token = token[:-3]
                        if len(token) > 2 and token[-1] == token[-2]:
                            token = token[:-1]
                    elif len(token) > 4 and token.endswith("ed"):
                        token = token[:-2]
                    elif len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
                        token = token[:-1]
                    out.extend(x for x in re.findall(r"[a-z]+|[0-9]+", token) if x and x not in STOP)
    return out


def _module_for(path: str) -> str:
    """
    把一个 Python 文件路径转换成对应的**模块导入名**
    例如：
    - `travel_assistant/registry.py` → `travel_assistant.registry`
    - `travel_assistant/tools/__init__.py` → `travel_assistant.tools`
    """
    p = Path(path).with_suffix("")
    parts = list(p.parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _package_for(path: str) -> list[str]:
    """
    把一个 Python 文件路径转换成对应的**包名**
    例如：
    - `travel_assistant/registry.py` → `travel_assistant`
    - `travel_assistant/tools/__init__.py` → `travel_assistant.tools`
    """
    parts = _module_for(path).split(".")
    if Path(path).name != "__init__.py" and parts:
        parts.pop()
    return parts


def _resolve_from(module: str, path: str, level: int, imported: str | None) -> str:
    """
    把相对导入转换成等价绝对模块名，方便静态分析找符号来源
    """
    if level == 0:
        return imported or ""
    package = _package_for(path)
    keep = max(0, len(package) - level + 1)
    base = package[:keep]
    if imported:
        base.extend(imported.split("."))
    return ".".join(base)


def _source_paths(root: Path, *, max_file_bytes: int,
                  ignores: set[str] | None = None) -> list[Path]:
    """
    遍历目录，返回所有可索引的 Python 源码文件路径。
    - 忽略隐藏目录和文件（以 `.` 开头）
    - 忽略符号链接
    - 忽略指定目录（`ignores`）和默认忽略目录（`DEFAULT_IGNORES`）
    - 忽略大于 `max_file_bytes` 的文件
    """
    ignored = DEFAULT_IGNORES | (ignores or set())
    files: list[Path] = []
    for current, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in ignored
                         and not (Path(current) / d).is_symlink())
        for name in sorted(names):
            path = Path(current) / name
            try:
                allowed = (not name.startswith(".") and name.endswith(".py") and
                           not path.is_symlink() and path.stat().st_size <= max_file_bytes)
            except OSError:
                allowed = False
            if allowed:
                files.append(path)
    return sorted(files)


class _Definitions(ast.NodeVisitor):
    """
    收集 Python 定义（函数、类、模块常量）及其签名、文档字符串、源码片段。
    """
    def __init__(self, module: str, path: str, source: str):
        self.module, self.path, self.source = module, path, source # 模块名、文件路径、源码全文
        self.scopes: list[str] = [] # 当前作用域的名称列表，按嵌套顺序
        self.scope_kinds: list[str] = [] # 当前作用域的类型，"module"、"class"、"function"
        self.rows: list[dict[str, Any]] = [] # 最终结果列表，每一条是一个符号的结构化记录
        self.node_ids: dict[int, str] = {} # AST 节点对象 ID 到符号 SID 的映射
        self.nodes: dict[str, ast.AST] = {} # 符号 ID 到 AST 节点对象的映射
        self.used_ids: set[str] = set() # 已使用的符号 ID 集合，避免重复

    def _add(self, node: ast.AST, kind: str, name: str) -> str:
        qual = ".".join(self.scopes + [name]) # **全限定名 `qual`**：`scopes + name` 用点拼接，如 `TravelAssistant.plan`
        sid = f"{self.module}::{qual}" # **sid 唯一标识**：`模块::qualname`；如果重复，追加 `@L行号` 区分
        lineno = getattr(node, "lineno", 1)
        if sid in self.used_ids:
            sid = f"{sid}@L{lineno}"
        self.used_ids.add(sid)
        end = getattr(node, "end_lineno", lineno)
        # 按节点类型生成 `signature`：
        # - 函数：`def f(a) -> int` / `async def ...`，用 `ast.unparse` 还原参数和返回标注
        # - 类：`class X(Base1, Base2)`
        # - 变量：直接用名字
        # 提取 docstring：`ast.get_docstring`
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            prefix = "async def " if isinstance(node, ast.AsyncFunctionDef) else "def "
            signature = prefix + name + "(" + ast.unparse(node.args) + ")"
            if node.returns:
                signature += " -> " + ast.unparse(node.returns)
            doc = ast.get_docstring(node) or ""
        elif isinstance(node, ast.ClassDef):
            bases = ", ".join(ast.unparse(x) for x in node.bases)
            signature = f"class {name}({bases})" if bases else f"class {name}"
            doc = ast.get_docstring(node) or ""
        elif kind == "variable":
            signature, doc = name, ""
        else:
            signature, doc = name, ""
        lines = self.source.splitlines()
        excerpt = "\n".join(lines[max(0, lineno - 1):min(len(lines), end)]) # 截取源码片段 `excerpt` 上限 5000 字符，超长截断
        if len(excerpt) > 5000:
            excerpt = excerpt[:5000] + "\n… <excerpt truncated>"
        excerpt, redacted_source_count = redact_text(excerpt) # 脱敏
        doc, redacted_doc_count = redact_text(doc)
        # 组装一行字典：包含 id、位置、签名、文档、源码片段、预留字段 `calls / called_by / bases` 等（后面可以做调用图、继承分析）
        row = {"id": sid, "module": self.module, "path": self.path, "name": name,
               "qualname": qual, "kind": kind, "start": lineno, "end": end,
               "signature": signature, "docstring": doc, "source": excerpt,
               "redacted_secret_count": redacted_source_count + redacted_doc_count,
               "calls": [], "called_by": [], "bases": [], "inherits": [], "inherits_from": [],
               "unresolved_calls": []}
        self.rows.append(row)
        self.node_ids[id(node)] = sid
        self.nodes[sid] = node
        return sid

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        """
        - 调用 `_add` 登记 class
        - 压入栈：`scopes.append`，标记 scope 类型为 `class`
        - 递归访问内部所有节点（方法、类属性、嵌套类）
        - 遍历完弹出栈，恢复外层作用域
        """
        self._add(node, "class", node.name)
        self.scopes.append(node.name)
        self.scope_kinds.append("class")
        for child in node.body:
            self.visit(child)
        self.scopes.pop()
        self.scope_kinds.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        """
        - 调用 `_add` 登记 function
        - 压入栈：`scopes.append`，标记 scope 类型为 `function`
        - 递归访问内部所有节点
        - 遍历完弹出栈，恢复外层作用域
        """
        self._add(node, "function", node.name)
        self.scopes.append(node.name)
        self.scope_kinds.append("function")
        for child in node.body:
            self.visit(child)
        self.scopes.pop()
        self.scope_kinds.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def _visit_data_binding(self, node: ast.AST, targets: list[ast.AST]) -> None:
        # 保留可检索的模块常量和类属性，避免把函数局部变量大量加入索引。
        if self.scope_kinds and self.scope_kinds[-1] == "function":
            return
        for target in targets:
            if isinstance(target, ast.Name):
                self._add(node, "variable", target.id)


    # 普通赋值、带类型注解的赋值，都交给 `_visit_data_binding`，之后继续 `generic_visit` 遍历子节点。
    def visit_Assign(self, node: ast.Assign) -> None:
        self._visit_data_binding(node, node.targets)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._visit_data_binding(node, [node.target])
        self.generic_visit(node)


class _Calls(ast.NodeVisitor):
    """
    收集一个定义本身的调用，不把嵌套定义中的调用混进来。
    - 你在 `foo()` 里面跑这个 visitor：只抓 `foo` 直接写在顶层的调用；
    - 如果 `foo` 里面又 `def bar(): ...`，`bar` 内部的 `xxx()` 不会被收集；
    - 同理，`foo` 里 `class C:` 内部的调用也不收。
    """
    def __init__(self):
        self.items: list[dict[str, str]] = []

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        return

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        return

    def visit_Call(self, node: ast.Call) -> None:
        fn = node.func
        if isinstance(fn, ast.Name):
            expr, attr = fn.id, fn.id
        elif isinstance(fn, ast.Attribute):
            expr, attr = ast.unparse(fn), fn.attr
        else:
            expr = attr = ast.unparse(fn)
        self.items.append({"expr": expr, "attr": attr, "line": str(node.lineno)})
        self.generic_visit(node)


# 整套代码索引的入口函数 `build_index`，目标：**对项目目录做静态代码分析，产出一个代码图索引（codegraph-index）**
def build_index(root: str | Path, *, max_file_bytes: int = 1_000_000,
                ignores: set[str] | None = None) -> dict[str, Any]:
    """索引 Python 定义、导入、保守解析的调用关系和继承关系。"""
    # 前置校验 + 收集文件
    base = Path(root).resolve()
    if not base.is_dir():
        raise ValueError(f"Not a directory: {base}")
    if type(max_file_bytes) is not int or max_file_bytes < 1:
        raise ValueError("max_file_bytes must be a positive integer")
    files = _source_paths(base, max_file_bytes=max_file_bytes, ignores=ignores)

    # 模块名冲突处理 `default_modules` / `module_by_path`
    default_modules: dict[str, list[str]] = defaultdict(list)
    for file in files:
        rel = file.relative_to(base).as_posix()
        # {
        # "pkg":        ["pkg/__init__.py", "pkg.py"],   # 撞名
        # "pkg.mod":    ["pkg/mod.py"],                   # 正常
        # "utils":      ["a/utils.py", "b/utils.py"],     # 撞名（扁平化后同名）
        # }
        default_modules[_module_for(rel)].append(rel)
    module_by_path: dict[str, str] = {}
    warnings: list[dict[str, Any]] = []
    for module, paths in default_modules.items():
        # 排序键是个二元组，第一个元素是**布尔值**
        # Python 里 `False < True`，所以所有 `__init__.py` 无条件排到最前，同组内部再按路径字符串字典序排
        paths.sort(key=lambda p: (Path(p).name != "__init__.py", p))
        module_by_path[paths[0]] = module
        # 给落选文件发影子 ID
        if len(paths) > 1:
            # 记录警告 `module_name_collision`
            warnings.append({"type": "module_name_collision", "module": module,
                             "paths": paths, "resolution": "package-preferred; other files receive synthetic module IDs"})
            for path in paths[1:]:
                suffix = hashlib.sha1(path.encode("utf-8")).hexdigest()[:8]
                module_by_path[path] = f"{module}.__cg_shadow_{suffix}"
        else:
            module_by_path[paths[0]] = module
    # `modules` 字典反过来：模块 id → 文件路径
    modules: dict[str, str] = {module_by_path[p]: p for p in module_by_path}

    # 读取源码、AST 
    # `parsed`：相对路径 →（AST 根节点，源码字符串）
    parsed: dict[str, tuple[ast.Module, str]] = {}
    errors: list[dict[str, str]] = []
    for file in files:
        rel = file.relative_to(base).as_posix()
        module = module_by_path[rel]
        try:
            with tokenize.open(file) as stream:
                source = stream.read()
            parsed[rel] = (ast.parse(source, filename=rel), source)
        except (SyntaxError, UnicodeError, OSError) as exc:
            errors.append({"path": rel, "error": f"{type(exc).__name__}: {exc}"})

    # 预收集定义
    # 每个文件用 _Definitions 遍历，得到 rows。
    # 建 definition_lookup[(module, qualname)] = id；顶层还加 (module, name)。
    # 如果同一个 key 出现两次不同 id，置 None，表示歧义。
    # class_ids 收集类 id。
    collectors: dict[str, _Definitions] = {}
    definition_lookup: dict[tuple[str, str], str | None] = {}
    class_ids: set[str] = set()
    for rel, (tree, source) in parsed.items():
        precollector = _Definitions(module_by_path[rel], rel, source)
        precollector.visit(tree)
        collectors[rel] = precollector
        for row in precollector.rows:
            keys = {(row["module"], row["qualname"])}
            if "." not in row["qualname"]:
                keys.add((row["module"], row["name"]))
            for key in keys:
                previous = definition_lookup.get(key, row["id"])
                definition_lookup[key] = row["id"] if previous == row["id"] else None
            if row["kind"] == "class":
                class_ids.add(row["id"])
    # 模块级 import / alias
    # 对每个文件：
    # ast.Import：记录模块名。
    # ast.ImportFrom：_resolve_from 得绝对目标模块，记录。
    # import_modules：
    # import a.b as x：x -> a.b
    # import a.b：a -> a
    # from m import f as g：如果 m.f 是模块，g -> m.f
    # import_members：from m import f as g -> g -> (m, f)。
    # 写入 module_row：imports, module_aliases, symbol_aliases
    symbols: list[dict[str, Any]] = []
    module_rows: dict[str, dict[str, Any]] = {}
    for rel, (tree, source) in parsed.items():
        module = module_by_path[rel]
        collector = collectors[rel]
        module_row = {"name": module, "path": rel, "imports": [],
                      "module_aliases": {}, "symbol_aliases": {}}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    target = alias.name
                    module_row["imports"].append(target)
            elif isinstance(node, ast.ImportFrom):
                target = _resolve_from(module, rel, node.level, node.module)
                if target:
                    module_row["imports"].append(target)
        module_row["imports"] = sorted(set(module_row["imports"]))
        module_rows[module] = module_row

        import_modules: dict[str, str] = {}
        import_members: dict[str, tuple[str, str]] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    local = alias.asname or alias.name.split(".")[0]
                    import_modules[local] = alias.name if alias.asname else local
            elif isinstance(node, ast.ImportFrom):
                target = _resolve_from(module, rel, node.level, node.module)
                for alias in node.names:
                    if alias.name != "*":
                        import_members[alias.asname or alias.name] = (target, alias.name)
                        imported_module = (target + "." + alias.name).strip(".")
                        if imported_module in modules:
                            import_modules[alias.asname or alias.name] = imported_module
        module_row["module_aliases"] = import_modules
        module_row["symbol_aliases"] = {k: {"module": v[0], "name": v[1]}
                                        for k, v in import_members.items()}

        by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
        by_qual: dict[str, dict[str, Any]] = {}
        for row in collector.rows:
            by_name[row["name"]].append(row)
            by_qual[row["qualname"]] = row
        for row in collector.rows:
            node = collector.nodes.get(row["id"])
            if node is None:
                continue
            if isinstance(node, ast.ClassDef):
                for base_expr in node.bases:
                    label = ast.unparse(base_expr)
                    row["bases"].append(label)
                    target = None
                    if isinstance(base_expr, ast.Name):
                        member = import_members.get(base_expr.id)
                        candidates = by_name.get(base_expr.id, [])
                        if member:
                            target = definition_lookup.get((member[0], member[1]))
                        elif len(candidates) == 1 and candidates[0]["kind"] == "class":
                            target = candidates[0]["id"]
                    if target:
                        row["inherits"].append({"target": target, "via": label})
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            local_types: dict[str, tuple[str, str] | None] = {}

            def record_local_type(name: str, binding: tuple[str, str] | None) -> None:
                if name in local_types and local_types[name] != binding:
                    local_types[name] = None
                else:
                    local_types[name] = binding

            class AssignmentVisitor(ast.NodeVisitor):
                def visit_FunctionDef(self, child):
                    return
                visit_AsyncFunctionDef = visit_FunctionDef
                def visit_ClassDef(self, child):
                    return
                def visit_Assign(self, child):
                    binding = None
                    if isinstance(child.value, ast.Call) and isinstance(child.value.func, ast.Name):
                        cname = child.value.func.id
                        mod, symbol_name = import_members.get(cname, (module, cname))
                        cls_id = definition_lookup.get((mod, symbol_name))
                        if cls_id and cls_id in class_ids:
                            binding = (mod, symbol_name)
                    for target_node in child.targets:
                        if isinstance(target_node, ast.Name):
                            record_local_type(target_node.id, binding)
                        elif isinstance(target_node, (ast.Tuple, ast.List)):
                            for item in target_node.elts:
                                if isinstance(item, ast.Name):
                                    record_local_type(item.id, None)
                    self.generic_visit(child)
                def visit_AnnAssign(self, child):
                    binding = None
                    if child.value and isinstance(child.value, ast.Call) and isinstance(child.value.func, ast.Name):
                        cname = child.value.func.id
                        mod, symbol_name = import_members.get(cname, (module, cname))
                        cls_id = definition_lookup.get((mod, symbol_name))
                        if cls_id and cls_id in class_ids:
                            binding = (mod, symbol_name)
                    if isinstance(child.target, ast.Name):
                        record_local_type(child.target.id, binding)
                    self.generic_visit(child)

            assign_visitor = AssignmentVisitor()
            for child in node.body:
                assign_visitor.visit(child)
            scan = _Calls()
            for child in node.body:
                scan.visit(child)
            for call in scan.items:
                expr, attr = call["expr"], call["attr"]
                target = None
                resolution = "unresolved"
                if (expr.startswith(("self.", "cls.")) and expr.count(".") == 1
                        and "." in row["qualname"]):
                    cls = row["qualname"].rsplit(".", 1)[0]
                    local_target = by_qual.get(cls + "." + attr)
                    if local_target:
                        target, resolution = local_target["id"], "same_class"
                elif (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and expr.count(".") == 1
                      and expr.split(".", 1)[0] in local_types
                      and local_types[expr.split(".", 1)[0]] is not None):
                    root = expr.split(".", 1)[0]
                    class_module, class_name = local_types[root]
                    target = definition_lookup.get((class_module, class_name + "." + attr))
                    if target:
                        resolution = "local_instance_method"
                elif expr in import_members:
                    mod, member_name = import_members[expr]
                    target = definition_lookup.get((mod, member_name))
                    if target:
                        resolution = "imported_symbol"
                elif "." not in expr and len(by_name.get(attr, [])) == 1:
                    target, resolution = by_name[attr][0]["id"], "same_module_name"
                elif "." in expr:
                    binding = _imported_attribute(expr, import_modules, modules)
                    if binding:
                        target = definition_lookup.get(binding)
                        if target:
                            resolution = "imported_module_attribute"
                record = {"expr": expr, "attr": attr, "line": int(call["line"]), "target": target,
                          "resolution": resolution}
                if target and target != row["id"]:
                    row["calls"].append(record)
                elif target == row["id"]:
                    row["calls"].append(record)
                else:
                    row["unresolved_calls"].append(record)
        symbols.extend(collector.rows)

    # 所有文件建好索引后，再解析导入符号和同模块名称。
    by_id = {s["id"]: s for s in symbols}
    for module, module_row in module_rows.items():
        module_row["imports"] = [m for m in module_row["imports"] if m in modules]
    module_info = {m["name"]: m for m in module_rows.values()}
    for row in symbols:
        bindings = module_info[row["module"]]
        for call in list(row["unresolved_calls"]):
            expr, attr = call["expr"], call["attr"]
            alias = bindings["symbol_aliases"].get(expr)
            if alias:
                target = definition_lookup.get((alias["module"], alias["name"]))
                if target:
                    row["calls"].append({**call, "target": target, "resolution": "imported_symbol"})
                    row["unresolved_calls"].remove(call)
                    continue
            if "." in expr:
                head = expr.split(".", 1)[0]
                mod = bindings["module_aliases"].get(head)
                if mod:
                    target = definition_lookup.get((mod, attr))
                    if target:
                        row["calls"].append({**call, "target": target,
                                             "resolution": "imported_module_attribute"})
                        row["unresolved_calls"].remove(call)
    # 跨模块导入作为模块关系单独索引，不与函数调用关系混为一类。
    for row in symbols:
        for call in row["unresolved_calls"]:
            expr = call["expr"]
            # 全项目只有一个同名目标时，也只记作低置信候选，绝不升级为已确认调用边。
            candidates = [s["id"] for s in symbols if s["name"] == call["attr"]]
            if len(candidates) == 1:
                call["candidate"] = candidates[0]
    for row in symbols:
        for edge in row["calls"] + row["inherits"]:
            target = by_id.get(edge.get("target"))
            if target:
                back = {"source": row["id"], "via": edge.get("expr", edge.get("via")),
                        "line": edge.get("line", row["start"]),
                        "resolution": edge.get("resolution", "inheritance")}
                target["called_by" if "expr" in edge else "inherits_from"].append(back)
    fingerprint = _fingerprint(base, files)
    return {"format": "codegraph-index", "version": INDEX_VERSION, "root": str(base),
            "fingerprint": fingerprint, "file_count": len(files),
            "indexed_module_count": len(module_rows), "symbol_count": len(symbols),
            "modules": sorted(module_rows.values(), key=lambda x: x["name"]),
            "symbols": sorted(symbols, key=lambda x: (x["path"], x["start"], x["id"])),
            "errors": errors, "warnings": warnings}


def _imported_attribute(expr: str, aliases: dict[str, str], modules: dict[str, str]) -> tuple[str, str] | None:
    """通过最长的导入模块前缀解析点分隔的符号名。"""
    for alias in sorted(aliases, key=len, reverse=True):
        prefix = alias + "."
        if not expr.startswith(prefix):
            continue
        suffix = expr[len(prefix):].split(".")
        if not suffix:
            continue
        base = aliases[alias]
        candidate = ".".join([base] + suffix[:-1]) if len(suffix) > 1 else base
        if candidate in modules:
            return candidate, suffix[-1]
    return None


def _fingerprint(root: Path, files: list[Path]) -> str:
    """生成整个代码索引对应的**项目快照指纹**，用来判断：项目有没有改动、旧索引是否过期"""
    h = hashlib.sha256()
    for path in files:
        h.update(path.relative_to(root).as_posix().encode())
        try:
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(65536), b""):
                    h.update(block)
        except OSError:
            h.update(b"<unreadable>")
    return h.hexdigest()


def index_is_fresh(index: dict[str, Any], *, max_file_bytes: int = 1_000_000) -> bool:
    """检查索引对应的源码是否仍与记录的指纹一致。"""
    root = Path(index.get("root", ""))
    if not root.is_dir():
        return False
    files = _source_paths(root, max_file_bytes=max_file_bytes)
    return _fingerprint(root, files) == index.get("fingerprint")


def load_index(path: str | Path) -> dict[str, Any]:
    """读 json，做全套合法性校验，防止加载损坏、版本不对、图边断裂、路径逃逸风险"""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if data.get("format") != "codegraph-index" or data.get("version") != INDEX_VERSION:
        raise ValueError("Unsupported or invalid CodeGraph index")
    if not isinstance(data.get("root"), str) or not isinstance(data.get("fingerprint"), str):
        raise ValueError("Invalid CodeGraph index metadata")
    if not re.fullmatch(r"[0-9a-f]{64}", data["fingerprint"]):
        raise ValueError("Invalid CodeGraph source fingerprint")
    symbols = data.get("symbols")
    modules = data.get("modules")
    if not isinstance(symbols, list) or not isinstance(modules, list):
        raise ValueError("Invalid CodeGraph index tables")
    if data.get("symbol_count") != len(symbols) or len(modules) > data.get("file_count", -1):
        raise ValueError("CodeGraph index counts do not match content")
    if data.get("indexed_module_count", len(modules)) != len(modules):
        raise ValueError("CodeGraph module count does not match content")
    seen = set()
    module_names: set[str] = set()
    for module in modules:
        if not isinstance(module, dict) or not isinstance(module.get("name"), str) or \
                not isinstance(module.get("path"), str):
            raise ValueError("Invalid module row in CodeGraph index")
        rel = PurePosixPath(module["path"])
        if rel.is_absolute() or ".." in rel.parts or module["name"] in module_names:
            raise ValueError("Duplicate module or unsafe module path in CodeGraph index")
        module_names.add(module["name"])
    for symbol in symbols:
        required = {"id", "path", "module", "name", "qualname", "kind", "start", "end",
                    "signature", "docstring", "source", "calls", "called_by", "unresolved_calls",
                    "inherits", "inherits_from"}
        if not isinstance(symbol, dict) or not required <= symbol.keys():
            raise ValueError("Invalid symbol row in CodeGraph index")
        if not isinstance(symbol["id"], str) or symbol["id"] in seen:
            raise ValueError("Duplicate or invalid symbol ID in CodeGraph index")
        seen.add(symbol["id"])
        rel = PurePosixPath(symbol["path"])
        if rel.is_absolute() or ".." in rel.parts:
            raise ValueError("Index contains an unsafe repository-relative path")
        if type(symbol["start"]) is not int or type(symbol["end"]) is not int or \
                symbol["start"] < 1 or symbol["end"] < symbol["start"]:
            raise ValueError("Index contains an invalid source range")
        if symbol["module"] not in module_names:
            raise ValueError("Symbol refers to a missing module")
    for symbol in symbols:
        for field in ("calls", "called_by", "inherits", "inherits_from"):
            if not isinstance(symbol[field], list):
                raise ValueError(f"Invalid relation list: {field}")
        for edge in symbol["calls"] + symbol["inherits"]:
            if edge.get("target") not in seen:
                raise ValueError("Graph edge refers to a missing target symbol")
        for edge in symbol["called_by"] + symbol["inherits_from"]:
            if edge.get("source") not in seen:
                raise ValueError("Reverse graph edge refers to a missing source symbol")
    return data


def save_index(index: dict[str, Any], path: str | Path) -> None:
    """先写临时文件，成功后原子替换，避免中途断电导致索引文件半残"""
    import tempfile

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp_name = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=target.parent,
                                         prefix=target.name + ".", suffix=".tmp", delete=False) as stream:
            temp_name = stream.name
            json.dump(index, stream, ensure_ascii=False, indent=2)
        os.replace(temp_name, target)
    finally:
        if temp_name and os.path.exists(temp_name):
            os.unlink(temp_name)


def _query_terms(query: str) -> Counter[str]:
    """输入用户查询文本，产出查询词计数"""
    expanded = query.lower()
    for phrase, synonyms in ALIASES.items():
        if phrase in query:
            expanded += " " + synonyms
    # 重复查询词通常不能可靠表示用户意图，因此限制词频，避免反复出现的
    # “path”等通用词压过更有区分度的短语。
    return Counter({t: 1 for t in _tokens(expanded) if t not in STOP})


def _documents(symbols: list[dict[str, Any]]) -> list[dict[str, Counter[str]]]:
    """把符号列表转换为可搜索的文档向量，每个符号对应一个文档，包含 name/path/signature/doc/calls/source 等字段的词频计数"""
    docs = []
    for s in symbols:
        calls = " ".join(c["expr"] for c in s["calls"] + s["unresolved_calls"])
        docs.append({
            "name": Counter(_tokens(s["name"] + " " + s["qualname"])),
            "path": Counter(_tokens(s["path"] + " " + s["module"])),
            "signature": Counter(_tokens(s["signature"])),
            "doc": Counter(_tokens(s["docstring"])),
            "calls": Counter(_tokens(calls)),
            "source": Counter(_tokens(s["source"])),
        })
    return docs


FIELD_WEIGHTS = {"name": 4.0, "path": 2.2, "signature": 1.5, "doc": 1.8,
                 "calls": 1.3, "source": 0.65}
_SEARCH_CACHE: OrderedDict[int, tuple[dict[str, Any], str, list[dict[str, Counter[str]]], dict[str, Any]]] = OrderedDict()
_SEARCH_CACHE_LOCK = RLock()


def _search_corpus(index: dict[str, Any]) -> tuple[list[dict[str, Counter[str]]], dict[str, Any]]:
    """为代码图索引构建多字段检索倒排表 + LRU 缓存"""
    key = id(index)
    with _SEARCH_CACHE_LOCK:
        cached = _SEARCH_CACHE.get(key)
        if cached and cached[0] is index and cached[1] == index.get("fingerprint"):
            _SEARCH_CACHE.move_to_end(key)
            return cached[2], cached[3]
    symbols = index["symbols"]
    docs = _documents(symbols)
    fields: dict[str, Any] = {}
    for field in FIELD_WEIGHTS:
        lengths = [sum(doc[field].values()) for doc in docs]
        postings: dict[str, list[tuple[int, int]]] = defaultdict(list)
        df: Counter[str] = Counter()
        for doc_id, doc in enumerate(docs):
            for term, freq in doc[field].items():
                postings[term].append((doc_id, freq))
                df[term] += 1
        fields[field] = {"lengths": lengths,
                         "avg_len": sum(lengths) / max(1, len(lengths)),
                         "postings": dict(postings), "df": df, "n": len(docs)}
    with _SEARCH_CACHE_LOCK:
        _SEARCH_CACHE[key] = (index, index.get("fingerprint", ""), docs, fields)
        _SEARCH_CACHE.move_to_end(key)
        while len(_SEARCH_CACHE) > 4:
            _SEARCH_CACHE.popitem(last=False)
    return docs, fields


def _bm25_from_postings(query: Counter[str], field: dict[str, Any]) -> list[float]:
    """**BM25 打分函数**，只针对单个字段、基于已经建好的倒排表（postings）计算每个文档的分数"""
    # - `query: Counter[str]`：查询词及词频
    # - `field`：前面 `_search_corpus` 建好的单字段倒排包，包含 `n, lengths, avg_len, df, postings`
    n = field["n"]
    scores = [0.0] * n
    if not n or not query:
        return scores
    lengths, avg_len = field["lengths"], field["avg_len"]
    for term, qf in query.items():
        df = field["df"].get(term, 0)
        if not df:
            continue
        idf = math.log(1.0 + (n - df + 0.5) / (df + 0.5))
        for doc_id, tf in field["postings"].get(term, ()):
            norm = tf + 1.2 * (1 - 0.75 + 0.75 * lengths[doc_id] / max(1.0, avg_len))
            scores[doc_id] += qf * idf * tf * 2.2 / norm
    return scores


# 整套代码搜索的入口 `search` 函数，支持三种模式：`lexical` / `hybrid` / `graph`，
# 核心是：**词法打分 + 精确匹配加分 +（可选）代码图关系传播加分**，最后返回 top 候选符号，附带证据
def search(index: dict[str, Any], query: str, *, mode: str = "graph", limit: int = 8,
           seeds: int = 5) -> list[dict[str, Any]]:
    """搜索符号并返回可核查的词项/关系图证据和评分。"""
    if mode not in {"lexical", "hybrid", "graph"}:
        raise ValueError("mode must be lexical, hybrid or graph")
    if limit < 1 or seeds < 1:
        raise ValueError("limit and seeds must be positive")
    symbols = index["symbols"]
    q = _query_terms(query)
    docs, corpus = _search_corpus(index)
    field_scores = {field: _bm25_from_postings(q, corpus[field])
                    for field in FIELD_WEIGHTS}
    scores: list[float] = []
    matches: list[dict[str, Any]] = []
    for i, symbol in enumerate(symbols):
        fields = {field: field_scores[field][i] for field in FIELD_WEIGHTS}
        if mode == "lexical":
            denominator = max(1, sum(q.values()))
            field_score = sum(
                FIELD_WEIGHTS[field] *
                sum(min(q[t], docs[i][field].get(t, 0)) for t in q) / denominator
                for field in FIELD_WEIGHTS
            )
        else:
            field_score = sum(fields[f] * w for f, w in FIELD_WEIGHTS.items())
        q_lower = query.lower()
        exact = 0.0
        if symbol["name"].lower() in q_lower and len(symbol["name"]) > 2:
            exact += 8.0
        if symbol["qualname"].lower() in q_lower:
            exact += 12.0
        if symbol["path"].lower() in q_lower:
            exact += 6.0
        scores.append(field_score + exact)
        matches.append({"matched_fields": [f for f, v in fields.items() if v > 0],
                        "matched_terms": {field: sorted(t for t in q if docs[i][field].get(t, 0))
                                          for field in FIELD_WEIGHTS
                                          if any(docs[i][field].get(t, 0) for t in q)},
                        "lexical_score": round(field_score, 5), "exact_boost": exact})
    by_id = {s["id"]: i for i, s in enumerate(symbols)}
    graph_evidence: dict[int, list[dict[str, str]]] = defaultdict(list)
    if mode == "graph" and symbols:
        ranked = sorted(range(len(symbols)), key=lambda i: (-scores[i], symbols[i]["id"]))
        selected_seeds = [i for i in ranked if scores[i] > 0][:seeds]
        for source_i in selected_seeds:
            source = symbols[source_i]
            for edge in source["calls"]:
                target_i = by_id.get(edge.get("target"))
                if target_i is not None and target_i != source_i:
                    scores[target_i] += max(0.05, scores[source_i] * 0.08)
                    graph_evidence[target_i].append({"from": source["id"], "relation": "calls",
                                                     "line": str(edge["line"])})
            for edge in source["called_by"]:
                target_i = by_id.get(edge.get("source"))
                if target_i is not None and target_i != source_i:
                    scores[target_i] += max(0.05, scores[source_i] * 0.07)
                    graph_evidence[target_i].append({"from": source["id"], "relation": "called_by",
                                                     "line": str(edge["line"])})
            for edge in source["inherits"]:
                target_i = by_id.get(edge.get("target"))
                if target_i is not None and target_i != source_i:
                    scores[target_i] += max(0.04, scores[source_i] * 0.05)
                    graph_evidence[target_i].append({"from": source["id"], "relation": "inherits",
                                                     "line": str(source["start"])})
            for edge in source.get("inherits_from", []):
                target_i = by_id.get(edge.get("source"))
                if target_i is not None and target_i != source_i:
                    scores[target_i] += max(0.04, scores[source_i] * 0.05)
                    graph_evidence[target_i].append({"from": source["id"], "relation": "subclass_of",
                                                     "line": str(source["start"])})
    ranked = sorted(range(len(symbols)), key=lambda i: (-scores[i], symbols[i]["path"], symbols[i]["start"]))
    results = []
    for i in ranked[:limit]:
        if scores[i] <= 0:
            continue
        s = symbols[i]
        results.append({"id": s["id"], "path": s["path"], "name": s["name"],
                        "qualname": s["qualname"], "kind": s["kind"],
                        "start": s["start"], "end": s["end"],
                        "resolved_call_count": len(s["calls"]),
                        "unresolved_call_count": len(s["unresolved_calls"]),
                        "unresolved_candidates": [
                            {"expr": e["expr"], "line": e["line"], "candidate": e.get("candidate")}
                            for e in s["unresolved_calls"] if e.get("candidate")
                        ][:8],
                        "score": round(scores[i], 5), **matches[i],
                        "graph_evidence": graph_evidence.get(i, []),
                        "snippet": s["source"][:1200]})
    return results


# **代码图单点邻接查询接口**：给定一个符号 id，把它在代码图上的直接邻居、关系、简要信息打包返回，给 Agent 做 “查看这个函数 / 类的周边关系”
def graph_neighbors(index: dict[str, Any], symbol_id: str) -> dict[str, Any]:
    by_id = {s["id"]: s for s in index["symbols"]}
    symbol = by_id.get(symbol_id)
    if symbol is None:
        raise KeyError(f"Unknown symbol: {symbol_id}")
    def brief(sid: str) -> dict[str, Any] | None:
        row = by_id.get(sid)
        return ({"id": sid, "path": row["path"], "name": row["qualname"],
                 "start": row["start"], "end": row["end"]} if row else None)
    return {"symbol": brief(symbol_id),
            "calls": [{**brief(e["target"]), "line": e["line"],
                       "resolution": e["resolution"]}
                      for e in symbol["calls"] if brief(e["target"])],
            "called_by": [{**brief(e["source"]), "line": e["line"],
                           "resolution": e["resolution"]}
                          for e in symbol["called_by"] if brief(e["source"])],
            "unresolved_calls": symbol["unresolved_calls"],
            "inherits": [{**brief(e["target"]), "via": e["via"]}
                         for e in symbol["inherits"] if brief(e["target"])],
            "subclasses": [{**brief(e["source"]), "via": e["via"]}
                           for e in symbol["inherits_from"] if brief(e["source"])],
            "imports": next((m["imports"] for m in index["modules"]
                             if m["name"] == symbol["module"]), [])}


# 这套代码检索系统的**离线评测函数**，用来对比 `lexical / hybrid / graph` 三种召回模式的检索效果，指标用 `Hit@k` 和 `MRR@k`
def evaluate(index: dict[str, Any], tasks: list[dict[str, Any]], *, modes: tuple[str, ...] =
             ("lexical", "hybrid", "graph"), k: int = 5) -> dict[str, Any]:
    """评估对目标符号的精确检索；评测任务和标准答案应事先固定。"""
    if type(k) is not int or k < 1:
        raise ValueError("k must be a positive integer")
    if any(mode not in {"lexical", "hybrid", "graph"} for mode in modes):
        raise ValueError("unknown retrieval mode")
    for task in tasks:
        if not isinstance(task.get("query"), str) or not isinstance(task.get("targets"), (str, list)):
            raise ValueError("each evaluation task requires a query and target symbol ID(s)")
    report: dict[str, Any] = {"task_count": len(tasks), "k": k, "modes": {}}
    for mode in modes:
        hits, reciprocal = 0, 0.0
        rows = []
        for task in tasks:
            ranked = search(index, task["query"], mode=mode, limit=max(k, 10))
            targets = set(task["targets"] if isinstance(task["targets"], list)
                          else [task["targets"]])
            rank = next((i for i, item in enumerate(ranked, 1) if item["id"] in targets), None)
            hit = rank is not None and rank <= k
            hits += int(hit)
            reciprocal += (1.0 / rank) if hit and rank else 0.0
            rows.append({"id": task.get("id"), "query": task["query"],
                         "targets": sorted(targets), "rank": rank,
                         "hit_at_k": hit, "top": [x["id"] for x in ranked[:k]]})
        n = len(tasks)
        report["modes"][mode] = {"hit_at_k": hits / n if n else 0.0,
                                 "mrr_at_k": reciprocal / n if n else 0.0,
                                 "hits": hits, "denominator": n, "rows": rows}
    return report


# 读取 **JSONL（json lines）** 文件的工具函数
def _load_jsonl(path: str | Path) -> list[dict[str, Any]]:
    rows = []
    for line_no, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if line.strip():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSONL at {path}:{line_no}: {exc}") from exc
    return rows


def main(argv: list[str] | None = None) -> int:
    # PowerShell 使用旧版代码页时，也尽量保证中文帮助和提示信息正常显示。
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="无需第三方依赖的 Python 代码关系索引与可解释检索工具")
    sub = parser.add_subparsers(dest="command", required=True)
    p_index = sub.add_parser("index", help="扫描仓库并建立索引，不执行源码")
    p_index.add_argument("root")
    p_index.add_argument("--out", default="codegraph-index.json")
    p_index.add_argument("--max-file-bytes", type=int, default=1_000_000)
    p_search = sub.add_parser("search", help="搜索已索引的函数和类")
    p_search.add_argument("query")
    p_search.add_argument("--index", default="codegraph-index.json")
    p_search.add_argument("--mode", choices=("lexical", "hybrid", "graph"), default="graph")
    p_search.add_argument("--limit", type=int, default=8)
    p_graph = sub.add_parser("graph", help="查看已静态解析确认的关系")
    p_graph.add_argument("symbol_id")
    p_graph.add_argument("--index", default="codegraph-index.json")
    p_show = sub.add_parser("show", help="查看指定符号的源码证据")
    p_show.add_argument("symbol_id")
    p_show.add_argument("--index", default="codegraph-index.json")
    p_eval = sub.add_parser("eval", help="使用已标注的 JSONL 题集比较检索模式")
    p_eval.add_argument("tasks")
    p_eval.add_argument("--index", default="codegraph-index.json")
    p_eval.add_argument("--k", type=int, default=5)
    args = parser.parse_args(argv)

    def read_index() -> dict[str, Any]:
        index = load_index(args.index)
        if not index_is_fresh(index):
            print("警告：源码目录不存在或索引后发生变化。请先重新建索引，再使用检索结果。",
                  file=sys.stderr)
        return index

    if args.command == "index":
        index = build_index(args.root, max_file_bytes=args.max_file_bytes)
        save_index(index, args.out)
        print(json.dumps({k: index[k] for k in ("root", "fingerprint", "file_count",
                                                   "symbol_count", "errors")}, ensure_ascii=False, indent=2))
    elif args.command == "search":
        print(json.dumps(search(read_index(), args.query, mode=args.mode,
                                limit=args.limit), ensure_ascii=False, indent=2))
    elif args.command == "graph":
        print(json.dumps(graph_neighbors(read_index(), args.symbol_id),
                         ensure_ascii=False, indent=2))
    elif args.command == "show":
        index = read_index()
        symbol = next((s for s in index["symbols"] if s["id"] == args.symbol_id), None)
        if symbol is None:
            raise SystemExit(f"Unknown symbol ID: {args.symbol_id}")
        print(json.dumps({k: symbol[k] for k in
                          ("id", "kind", "path", "start", "end", "signature", "docstring",
                           "calls", "called_by", "inherits", "unresolved_calls", "source")},
                         ensure_ascii=False, indent=2))
    else:
        report = evaluate(read_index(), _load_jsonl(args.tasks), k=args.k)
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

