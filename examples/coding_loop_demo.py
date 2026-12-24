"""运行无需大模型的确定性“搜索→编辑→测试”编码智能体练习。

这是按脚本预设步骤运行的 Harness 演示，不是由模型自主操作的智能体。
脚本会创建并删除一个临时示例仓库，并通过 WorkspaceTools 的固定命令白名单
只运行其中的 unittest 测试目录。
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

import sys
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import codegraph_agent as cg
from workspace_tools import WorkspaceTools


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="codegraph-coding-loop-") as temp:
        workspace = Path(temp)
        (workspace / "tests").mkdir()
        (workspace / "string_utils.py").write_text(
            "def normalize_tag(text):\n    return text.strip()\n", encoding="utf-8")
        (workspace / "tests/test_string_utils.py").write_text(
            "import unittest\nfrom string_utils import normalize_tag\n\n"
            "class TestNormalizeTag(unittest.TestCase):\n"
            "    def test_strips_and_lowercases(self):\n"
            "        self.assertEqual(normalize_tag('  Agent  '), 'agent')\n",
            encoding="utf-8")
        index = cg.build_index(workspace)
        trace_path = workspace / "artifacts/tool_trace.jsonl"
        tools = WorkspaceTools(workspace, index, allowed_test_dirs={"tests"},
                                allow_writes=True, allow_test_execution=True,
                                approval_callback=lambda path, diff: True,
                                trace_path=trace_path, command_timeout=10)
        report = {"kind": "scripted_harness_demo_not_autonomous_llm_agent", "steps": []}

        baseline = tools.execute("run_tests", {"test_dir": "tests"}, call_id="demo-001")
        report["steps"].append({"step": "baseline_tests", "ok": baseline["ok"],
                                "exit_code": baseline.get("exit_code")})

        found = tools.execute("search_code", {"query": "normalize a tag by stripping whitespace and lower casing"},
                              call_id="demo-002")
        symbol = found["results"][0]
        report["steps"].append({"step": "search", "symbol": symbol["id"],
                                "path": symbol["path"], "lines": [symbol["start"], symbol["end"]]})

        file = tools.execute("read_file", {"path": "string_utils.py"}, call_id="demo-003")
        preview = tools.execute("preview_replace", {
            "path": "string_utils.py", "old": "return text.strip()",
            "new": "return text.strip().lower()", "expected_sha256": file["sha256"]},
            call_id="demo-004")
        report["steps"].append({"step": "preview_patch", "ok": preview["ok"],
                                "diff": preview.get("diff")})
        applied = tools.execute("apply_replace", {
            "path": "string_utils.py", "old": "return text.strip()",
            "new": "return text.strip().lower()", "expected_sha256": file["sha256"]},
            call_id="demo-005")
        report["steps"].append({"step": "apply_compare_and_swap_patch", "ok": applied["ok"],
                                "new_sha256": applied.get("new_sha256")})

        final = tools.execute("run_tests", {"test_dir": "tests"}, call_id="demo-006")
        report["steps"].append({"step": "final_tests", "ok": final["ok"],
                                "exit_code": final.get("exit_code"),
                                "stdout": final.get("stdout"), "stderr": final.get("stderr")})
        report["passed"] = baseline.get("ok") is False and applied.get("applied") is True and final.get("ok") is True
        report_path = ROOT / "artifacts" / "coding_loop_demo.json"
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        trace_copy = ROOT / "artifacts" / "coding_loop_trace.jsonl"
        trace_copy.write_text(trace_path.read_text(encoding="utf-8"), encoding="utf-8")
        print(json.dumps({"passed": report["passed"], "report": str(report_path),
                          "trace": str(trace_copy), "baseline_exit": baseline.get("exit_code"),
                          "final_exit": final.get("exit_code")}, ensure_ascii=False, indent=2))
        if not report["passed"]:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
