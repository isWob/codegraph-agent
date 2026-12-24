"""兼容 12/17 单文件 AST 练习的适配层。

完整项目位于 :mod:`codegraph_agent`。此适配层保留
``experiments/check.py`` 使用的旧版 ``index(text)`` 接口。
"""
from __future__ import annotations

import ast
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))

from codegraph_agent import _Calls, _Definitions

SOURCE = (Path(__file__).resolve().parents[1] / "deepwiki-open" /
          "api/services/codemap.py")


def index(text: str):
    """为文本中的顶层函数生成旧格式的名称、起止行号和调用关系记录。"""
    tree = ast.parse(text)
    collector = _Definitions("source", "source.py", text)
    collector.visit(tree)
    top_level = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    for node in top_level:
        sid = collector.node_ids.get(id(node))
        row = next((r for r in collector.rows if r["id"] == sid), None)
        if not row:
            continue
        calls = _Calls()
        for child in node.body:
            calls.visit(child)
        names = sorted({c["attr"] for c in calls.items
                        if c["attr"] in {r["name"] for r in collector.rows}})
        yield {"name": node.name, "start": node.lineno,
               "end": node.end_lineno, "calls": names}


if __name__ == "__main__":
    for row in index(SOURCE.read_text(encoding="utf-8")):
        print(json.dumps(row, ensure_ascii=False))
