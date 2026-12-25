"""CodeGraph-Agent 的只读 MCP Server。

它通过 stdio 暴露代码检索工具，写文件和测试仍留在主机控制的 Agent 运行器中。
启动示例：
  uv run --project projects/codegraph-agent --extra mcp python projects/codegraph-agent/mcp_server.py \
    --workspace projects/deepwiki-open --index projects/codegraph-agent/artifacts/deepwiki-index.json
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import agent_tools
import codegraph_agent as cg


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--index", required=True)
    args = parser.parse_args()
    root = Path(args.workspace).resolve(strict=True)
    index = cg.load_index(args.index)
    if Path(index["root"]).resolve() != root:
        raise SystemExit("index root does not match workspace")
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError as exc:
        raise SystemExit("MCP 依赖未安装，请运行 uv sync --project projects/codegraph-agent --extra mcp") from exc

    server = FastMCP("codegraph-agent")

    @server.tool()
    def search_code(query: str, mode: str = "graph", limit: int = 8) -> dict:
        """搜索已索引的代码符号，返回源码位置、评分和图证据。"""
        if mode not in {"lexical", "hybrid", "graph"} or not 1 <= limit <= 20:
            return {"ok": False, "error": "invalid_search_options"}
        return {"ok": True, "results": cg.search(index, query, mode=mode, limit=limit)}

    @server.tool()
    def inspect_symbol(symbol_id: str) -> dict:
        """读取指定符号的源码、签名、文档和行号。"""
        return agent_tools.inspect_symbol(index, symbol_id)

    @server.tool()
    def trace_symbol(symbol_id: str, direction: str = "both", depth: int = 2) -> dict:
        """追踪静态解析的调用方、被调方和继承关系。"""
        return agent_tools.trace_symbol(index, symbol_id, direction=direction, depth=depth)

    @server.tool()
    def build_logic_graph(symbol_id: str, direction: str = "both", depth: int = 2,
                          node_limit: int = 60) -> dict:
        """构建局部代码逻辑图。"""
        return agent_tools.build_logic_graph(index, symbol_id, direction=direction,
                                             depth=depth, node_limit=node_limit)

    server.run(transport="stdio")


if __name__ == "__main__":
    main()
