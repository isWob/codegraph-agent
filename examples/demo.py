"""无需调用大模型的确定性演示，展示一段简短的 CodeGraph 工具轨迹。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import codegraph_agent as cg
import agent_tools


def main() -> None:
    index_path = ROOT / "artifacts" / "deepwiki-index.json"
    index = cg.load_index(index_path) if index_path.exists() else cg.build_index(
        ROOT.parent / "deepwiki-open")
    task = "function that verifies citation references against original source"
    print("任务：", task)
    result = agent_tools.execute_tool(index, "search_code", {
        "query": task, "mode": "graph", "limit": 3,
    })
    print("轨迹 1 search_code：", json.dumps(result, ensure_ascii=False))
    if not result.get("ok") or not result.get("results"):
        raise SystemExit("没有找到代码证据")
    first = result["results"][0]
    inspected = agent_tools.execute_tool(index, "inspect_symbol", {"symbol_id": first["id"]})
    print("轨迹 2 inspect_symbol：", json.dumps({
        "ok": inspected.get("ok"), "symbol": inspected.get("symbol", {}).get("id"),
        "path": inspected.get("symbol", {}).get("path"),
        "lines": [inspected.get("symbol", {}).get("start"), inspected.get("symbol", {}).get("end")],
    }, ensure_ascii=False))
    trace = agent_tools.execute_tool(index, "trace_symbol", {
        "symbol_id": first["id"], "direction": "both", "depth": 1,
    })
    print("轨迹 3 trace_symbol：", json.dumps(trace, ensure_ascii=False))
    print("最终定位：", first["id"], first["path"], f"{first['start']}-{first['end']}")


if __name__ == "__main__":
    main()
