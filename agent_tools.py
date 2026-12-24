"""与模型服务无关的工具适配层，可将 CodeGraph 接入任意 Agent 运行支撑框架。"""
from __future__ import annotations

from typing import Any

import codegraph_agent as cg


def inspect_symbol(index: dict[str, Any], symbol_id: str) -> dict[str, Any]:
    row = next((s for s in index["symbols"] if s["id"] == symbol_id), None)
    if row is None:
        return {"ok": False, "error": "unknown_symbol", "symbol_id": symbol_id}
    return {"ok": True, "symbol": {k: row[k] for k in
            ("id", "kind", "path", "start", "end", "signature", "docstring", "source")}}


def trace_symbol(index: dict[str, Any], symbol_id: str, *, direction: str = "both",
                 depth: int = 2, node_limit: int = 60) -> dict[str, Any]:
    """仅追踪静态解析确认的关系；无法解析的动态分派单独列出。"""
    if direction not in {"calls", "called_by", "both"}:
        return {"ok": False, "error": "invalid_direction"}
    if type(depth) is not int or type(node_limit) is not int or not 1 <= depth <= 4 or not 1 <= node_limit <= 200:
        return {"ok": False, "error": "invalid_limit"}
    by_id = {s["id"]: s for s in index["symbols"]}
    if symbol_id not in by_id:
        return {"ok": False, "error": "unknown_symbol", "symbol_id": symbol_id}
    queue = [(symbol_id, 0)]
    seen = {symbol_id}
    edges: list[dict[str, Any]] = []
    while queue and len(seen) < node_limit:
        current, level = queue.pop(0)
        if level >= depth:
            continue
        row = by_id[current]
        choices = []
        if direction in {"calls", "both"}:
            choices.extend((e["target"], "calls", e) for e in row["calls"] if e.get("target"))
            choices.extend((e["target"], "inherits", e) for e in row["inherits"] if e.get("target"))
        if direction in {"called_by", "both"}:
            choices.extend((e["source"], "called_by", e) for e in row["called_by"])
            choices.extend((e["source"], "subclass_of", e) for e in row["inherits_from"])
        for other, relation, evidence in choices:
            forward = relation in {"calls", "inherits"}
            edges.append({"from": current if forward else other,
                          "to": other if forward else current,
                          "relation": relation, "line": evidence.get("line"),
                          "resolution": evidence.get("resolution")})
            if other not in seen and other in by_id:
                seen.add(other)
                queue.append((other, level + 1))
                if len(seen) >= node_limit:
                    break
    return {"ok": True, "root": symbol_id,
            "nodes": [{"id": sid, "path": by_id[sid]["path"], "start": by_id[sid]["start"],
                       "end": by_id[sid]["end"]} for sid in sorted(seen)],
            "edges": edges,
            "unresolved_calls": {sid: by_id[sid]["unresolved_calls"]
                                 for sid in sorted(seen) if by_id[sid]["unresolved_calls"]}}


def build_logic_graph(index: dict[str, Any], symbol_id: str, *,
                      direction: str = "both", depth: int = 2,
                      node_limit: int = 60) -> dict[str, Any]:
    """建立含节点说明、源码范围和关系边的局部代码逻辑图。"""
    traced = trace_symbol(index, symbol_id, direction=direction,
                          depth=depth, node_limit=node_limit)
    if not traced.get("ok"):
        return traced
    by_id = {symbol["id"]: symbol for symbol in index["symbols"]}
    adjacency: dict[str, set[str]] = {node["id"]: set() for node in traced["nodes"]}
    for edge in traced["edges"]:
        if edge["from"] in adjacency and edge["to"] in adjacency:
            adjacency[edge["from"]].add(edge["to"])
            adjacency[edge["to"]].add(edge["from"])
    distances = {symbol_id: 0}
    queue = [symbol_id]
    while queue:
        current = queue.pop(0)
        for neighbor in sorted(adjacency.get(current, set())):
            if neighbor not in distances:
                distances[neighbor] = distances[current] + 1
                queue.append(neighbor)

    sides = {symbol_id: "root"}
    for edge in traced["edges"]:
        if edge["from"] == symbol_id and edge["to"] != symbol_id:
            sides.setdefault(edge["to"], "outgoing")
        elif edge["to"] == symbol_id and edge["from"] != symbol_id:
            sides.setdefault(edge["from"], "incoming")
    for node_id, distance in sorted(distances.items(), key=lambda item: item[1]):
        if node_id == symbol_id or node_id in sides:
            continue
        parents = [neighbor for neighbor in adjacency.get(node_id, set())
                   if distances.get(neighbor) == distance - 1 and neighbor in sides]
        if parents:
            sides[node_id] = sides[min(parents)]
    nodes = []
    for node in traced["nodes"]:
        row = by_id[node["id"]]
        docstring = str(row.get("docstring") or "").strip()
        description = docstring.split("\n\n", 1)[0] if docstring else (
            f"{row.get('kind', 'symbol')} {row.get('qualname', row.get('name'))}，"
            f"定义于 {row.get('path')}:{row.get('start')}")
        nodes.append({
            **node,
            "name": row.get("name", node["id"].rsplit(".", 1)[-1]),
            "qualname": row.get("qualname", row.get("name", node["id"])),
            "kind": row.get("kind", "symbol"),
            "signature": row.get("signature", ""),
            "description": description[:1200],
            "side": sides.get(node["id"], "outgoing"),
            "distance": distances.get(node["id"], 0),
        })
    return {"ok": True, "root": symbol_id, "direction": direction,
            "depth": depth, "node_limit": node_limit, "nodes": nodes,
            "edges": traced["edges"], "unresolved_calls": traced["unresolved_calls"],
            "truncated": len(traced["nodes"]) >= node_limit}


def tool_definitions() -> list[dict[str, Any]]:
    """返回 OpenAI 兼容的函数参数结构；执行范围为本地只读操作。"""
    return [
        {"type": "function", "function": {"name": "search_code",
         "description": "搜索已索引的 Python 符号，返回源码路径、行号范围、评分依据和调用关系证据。",
         "parameters": {"type": "object", "properties": {
             "query": {"type": "string", "minLength": 1, "maxLength": 500},
             "mode": {"type": "string", "enum": ["lexical", "hybrid", "graph"]},
             "limit": {"type": "integer", "minimum": 1, "maximum": 20}},
             "required": ["query"], "additionalProperties": False}}},
        {"type": "function", "function": {"name": "inspect_symbol",
         "description": "按精确符号 ID 读取已索引的源码片段。",
         "parameters": {"type": "object", "properties": {
             "symbol_id": {"type": "string", "minLength": 1}},
             "required": ["symbol_id"], "additionalProperties": False}}},
        {"type": "function", "function": {"name": "trace_symbol",
         "description": "追踪指定符号中已静态解析确认的调用方或被调方。",
         "parameters": {"type": "object", "properties": {
             "symbol_id": {"type": "string", "minLength": 1},
             "direction": {"type": "string", "enum": ["calls", "called_by", "both"]},
             "depth": {"type": "integer", "minimum": 1, "maximum": 4}},
             "required": ["symbol_id"], "additionalProperties": False}}},
        {"type": "function", "function": {"name": "build_logic_graph",
         "description": "构建局部代码逻辑图，返回函数/类节点、说明文字、源码位置、调用边和未解析关系。",
         "parameters": {"type": "object", "properties": {
             "symbol_id": {"type": "string", "minLength": 1},
             "direction": {"type": "string", "enum": ["calls", "called_by", "both"]},
             "depth": {"type": "integer", "minimum": 1, "maximum": 4},
             "node_limit": {"type": "integer", "minimum": 1, "maximum": 200}},
             "required": ["symbol_id"], "additionalProperties": False}}},
    ]


def execute_tool(index: dict[str, Any], name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """适用于主机工具注册表的轻量防御式分发器。"""
    if not isinstance(arguments, dict):
        return {"ok": False, "error": "arguments_must_be_object"}
    try:
        if name == "search_code":
            if set(arguments) - {"query", "mode", "limit"}:
                raise ValueError("unknown_argument")
            query = arguments.get("query")
            if not isinstance(query, str) or not 1 <= len(query.strip()) <= 500:
                raise ValueError("invalid_query")
            limit = arguments.get("limit", 8)
            if type(limit) is not int or not 1 <= limit <= 20:
                raise ValueError("invalid_limit")
            mode = arguments.get("mode", "graph")
            if mode not in {"lexical", "hybrid", "graph"}:
                raise ValueError("invalid_mode")
            return {"ok": True, "results": cg.search(
                index, query, mode=mode, limit=limit)}
        if name == "inspect_symbol":
            if set(arguments) != {"symbol_id"} or not isinstance(arguments["symbol_id"], str):
                raise ValueError("invalid_symbol_id")
            return inspect_symbol(index, arguments["symbol_id"])
        if name == "trace_symbol":
            if set(arguments) - {"symbol_id", "direction", "depth"}:
                raise ValueError("unknown_argument")
            sid = arguments.get("symbol_id")
            if not isinstance(sid, str) or not sid:
                raise ValueError("invalid_symbol_id")
            return trace_symbol(index, sid, direction=arguments.get("direction", "both"),
                                depth=arguments.get("depth", 2))
        if name == "build_logic_graph":
            if set(arguments) - {"symbol_id", "direction", "depth", "node_limit"}:
                raise ValueError("unknown_argument")
            sid = arguments.get("symbol_id")
            if not isinstance(sid, str) or not sid:
                raise ValueError("invalid_symbol_id")
            return build_logic_graph(index, sid,
                                     direction=arguments.get("direction", "both"),
                                     depth=arguments.get("depth", 2),
                                     node_limit=arguments.get("node_limit", 60))
        return {"ok": False, "error": "unknown_tool"}
    except (KeyError, TypeError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}
