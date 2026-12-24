import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import codegraph_agent as cg
from agent_runner import ChatCompletions, _dispatch, run_agent, sanitize
from langgraph_runner import run_agent_langgraph
from memory_store import MemoryStore, scope_for_workspace
from workspace_tools import WorkspaceTools


class FakeModel:
    def __init__(self):
        self.calls = 0

    def complete(self, messages, tools):
        self.calls += 1
        if self.calls == 1:
            self.assert_tool = any(t["function"]["name"] == "search_code" for t in tools)
            return {"finish_reason": "tool_calls", "usage": {"prompt_tokens": 9,
                    "completion_tokens": 2, "total_tokens": 11, "reasoning": "discard"},
                    "message": {"role": "assistant", "content": None,
                                "reasoning_content": "do not persist this",
                                "tool_calls": [{"id": "call-1", "type": "function",
                                                "function": {"name": "search_code",
                                                             "arguments": json.dumps({"query": "find greeting"})}}]}}
        return {"finish_reason": "stop", "usage": {"prompt_tokens": 12,
                "completion_tokens": 4, "total_tokens": 16},
                "message": {"role": "assistant", "content": "The greeting is in greet().",
                            "reasoning_content": "do not persist this"}}


class FakeRepairModel:
    """用于完整 Harness 集成测试的确定性脚本化工具调用模型。"""
    def __init__(self):
        self.turn = 0
        self.saw_diff = False
    def _tool(self, call_id, name, args):
        return {"finish_reason": "tool_calls", "usage": None,
                "message": {"role": "assistant", "content": None, "tool_calls": [
                    {"id": call_id, "type": "function", "function": {
                        "name": name, "arguments": json.dumps(args)}}]}}
    def complete(self, messages, tools):
        self.turn += 1
        tool_messages = [m for m in messages if m.get("role") == "tool"]
        if self.turn == 1:
            self.asserted_tools = {x["function"]["name"] for x in tools}
            return self._tool("read", "read_file", {"path": "mod.py"})
        if self.turn == 2:
            snap = json.loads(tool_messages[-1]["content"])
            return self._tool("preview", "preview_replace", {
                "path": "mod.py", "old": "return 'old'", "new": "return 'new'",
                "expected_sha256": snap["sha256"]})
        if self.turn == 3:
            preview = json.loads(tool_messages[-1]["content"])
            self.saw_diff = "-    return 'old'" in preview["diff"] and "+    return 'new'" in preview["diff"]
            return self._tool("apply", "apply_replace", {
                "path": "mod.py", "old": "return 'old'", "new": "return 'new'",
                "expected_sha256": preview["old_sha256"]})
        if self.turn == 4:
            return self._tool("tests", "run_tests", {"test_dir": "tests"})
        return {"finish_reason": "stop", "usage": None,
                "message": {"role": "assistant", "content": "The patch passes the required test."}}


class FakeLangGraphModel:
    def __init__(self):
        self.calls = 0
    def complete(self, messages, tools):
        self.calls += 1
        if self.calls == 1:
            return {"finish_reason": "tool_calls", "usage": {"total_tokens": 4},
                    "message": {"role": "assistant", "content": None, "tool_calls": [{
                        "id": "lg-call-1", "type": "function", "function": {
                            "name": "search_code", "arguments": json.dumps({"query": "greeting"})}}]}}
        return {"finish_reason": "stop", "usage": {"total_tokens": 5},
                "message": {"role": "assistant", "content": "greet() implements the greeting."}}


class FakePlanningModel:
    def __init__(self):
        self.turn = 0
        self.saw_review = False

    def complete(self, messages, tools):
        self.turn += 1
        if self.turn == 1:
            self.assert_no_tools = tools == []
            return {"finish_reason": "stop", "usage": {"total_tokens": 2},
                    "message": {"role": "assistant",
                                "content": json.dumps({"goal": "找到问候函数并返回源码证据",
                                    "steps": ["搜索仓库中的问候函数符号",
                                              "检查函数源码和所在文件位置"],
                                    "done_when": ["最终回答包含正确符号和文件路径"]},
                                    ensure_ascii=False)}}
        if self.turn == 2:
            self.saw_plan = any("搜索仓库中的问候函数" in item.get("content", "")
                                for item in messages if item.get("role") == "system")
            return {"finish_reason": "tool_calls", "usage": {"total_tokens": 3},
                    "message": {"role": "assistant", "content": None, "tool_calls": [{
                        "id": "plan-search", "type": "function", "function": {
                            "name": "search_code", "arguments": json.dumps({"query": "greet"})}}]}}
        if self.turn == 3:
            return {"finish_reason": "stop", "usage": {"total_tokens": 3},
                    "message": {"role": "assistant", "content": "greet() is in mod.py."}}
        self.saw_review = True
        return {"finish_reason": "stop", "usage": {"total_tokens": 4},
                "message": {"role": "assistant", "content": json.dumps({
                    "completed_steps": ["step_1", "step_2"], "unmet_steps": [],
                    "reason": "搜索工具返回 greet，最终回答包含文件位置。"})}}


class FakeMemoryClient:
    def complete(self, messages, tools):
        self.saw_memory = any("Prefer small focused tests" in item.get("content", "")
                              for item in messages if item.get("role") == "system")
        return {"finish_reason": "stop", "usage": None,
                "message": {"role": "assistant", "content": "I will check the current repository first."}}


class InvalidPlanModel:
    def complete(self, messages, tools):
        return {"finish_reason": "stop", "usage": None,
                "message": {"role": "assistant", "content": "Please inspect code first."}}


class FakeCreateFileModel:
    def __init__(self):
        self.calls = 0
        self.saw_create_tool = False
        self.saw_created_result = False

    def complete(self, messages, tools):
        self.calls += 1
        if self.calls == 1:
            self.saw_create_tool = any(
                item["function"]["name"] == "create_file" for item in tools)
            return {"finish_reason": "tool_calls", "usage": None,
                    "message": {"role": "assistant", "content": None, "tool_calls": [{
                        "id": "create-1", "type": "function", "function": {
                            "name": "create_file", "arguments": json.dumps({
                                "path": "new_module.py", "content": "VALUE = 42\n"})}}]}}
        tool_result = json.loads([item for item in messages if item.get("role") == "tool"][-1]["content"])
        self.saw_created_result = tool_result.get("created") is True
        return {"finish_reason": "stop", "usage": None,
                "message": {"role": "assistant", "content": "Created new_module.py after approval."}}


class ResumeModel:
    def __init__(self):
        self.calls = 0
        self.fail_on_second = True

    def complete(self, messages, tools):
        self.calls += 1
        if self.calls == 1:
            return {"finish_reason": "tool_calls", "usage": None,
                    "message": {"role": "assistant", "content": None, "tool_calls": [{
                        "id": "resume-search", "type": "function", "function": {
                            "name": "search_code", "arguments": json.dumps({"query": "greet"})}}]}}
        if self.calls == 2 and self.fail_on_second:
            raise RuntimeError("temporary mock provider failure")
        return {"finish_reason": "stop", "usage": None,
                "message": {"role": "assistant", "content": "Resumed after checkpoint."}}


class RunnerTests(unittest.TestCase):
    def test_dispatch_exposes_build_logic_graph_tool(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "mod.py").write_text(
                'def entry():\n    """Entry description."""\n    return helper()\n\n'
                'def helper():\n    """Helper description."""\n    return 1\n',
                encoding="utf-8")
            index = cg.build_index(root)
            workspace = WorkspaceTools(root, index)
            result = _dispatch(index, workspace, "build_logic_graph",
                               {"symbol_id": "mod::entry", "direction": "calls", "depth": 1},
                               allow_writes=False, allow_tests=False)
        self.assertTrue(result["ok"])
        self.assertEqual(result["root"], "mod::entry")
        self.assertTrue(any(edge["to"] == "mod::helper" for edge in result["edges"]))
    def test_read_only_tool_loop_records_metadata_not_prompt(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "greet.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
            index = cg.build_index(root)
            tools = WorkspaceTools(root, index)
            report_dir = root / "report"
            model = FakeModel()
            report = run_agent(model, "find greeting", index, tools, report_dir=report_dir)
            self.assertEqual(report["status"], "completed")
            self.assertEqual(report["model_calls"], 2)
            self.assertEqual(report["tool_calls"], 1)
            self.assertEqual(report["usage"][0], {"prompt_tokens": 9, "completion_tokens": 2,
                                                   "total_tokens": 11})
            requests = (report_dir / "requests.jsonl").read_text(encoding="utf-8")
            self.assertNotIn("find greeting", requests)
            self.assertNotIn("do not persist", requests)
            trace = (report_dir / "agent_trace.jsonl").read_text(encoding="utf-8")
            self.assertIn('"call_id": "call-1"', trace)

    def test_remote_plain_http_rejected(self):
        with self.assertRaises(ValueError):
            ChatCompletions("http://example.com/v1", "key", "model")
        local = ChatCompletions("http://127.0.0.1:8000/v1", "key", "model")
        self.assertTrue(local.url.endswith("/chat/completions"))

    def test_chat_completions_http_adapter_roundtrip_local_only(self):
        observed = {}
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                observed["path"] = self.path
                observed["authorization"] = self.headers.get("Authorization")
                observed["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                payload = json.dumps({"choices": [{"finish_reason": "stop",
                    "message": {"role": "assistant", "content": "ok"}}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                              "total_tokens": 2}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers(); self.wfile.write(payload)
            def log_message(self, *_):
                return
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}/v1"
            client = ChatCompletions(base, "local-test-key", "test-model", timeout=3)
            response = client.complete([{"role": "user", "content": "hello"}], [])
            self.assertEqual(response["message"]["content"], "ok")
            self.assertEqual(observed["path"], "/v1/chat/completions")
            self.assertEqual(observed["authorization"], "Bearer local-test-key")
            self.assertEqual(observed["body"]["model"], "test-model")
            self.assertFalse(observed["body"]["stream"])
        finally:
            server.shutdown(); server.server_close(); thread.join(timeout=2)

    def test_sanitizer_redacts_common_credentials(self):
        value = sanitize({"code": "API_KEY='abcdefghijklmnopqrst'", "token": "ghp_" + "a" * 32})
        self.assertNotIn("abcdefghijklmnopqrst", value["code"])
        self.assertNotIn("ghp_", value["token"])

    def test_workspace_index_refreshes_after_edit(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); source = root / "module.py"
            source.write_text("def old_name(): return 1\n", encoding="utf-8")
            index = cg.build_index(root)
            ws = WorkspaceTools(root, index, allow_writes=True,
                                approval_callback=lambda path, diff: True)
            self.assertFalse(ws.refresh_index())
            old = ws.execute("read_file", {"path": "module.py"})
            applied = ws.execute("apply_replace", {
                "path": "module.py", "old": "old_name", "new": "new_name",
                "expected_sha256": old["sha256"]})
            self.assertTrue(applied["applied"])
            self.assertFalse(cg.index_is_fresh(index))
            self.assertTrue(ws.refresh_index())
            self.assertTrue(any(s["name"] == "new_name" for s in ws.index["symbols"]))

    def test_context_budget_stops_before_sending_oversized_context(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);(root/'mod.py').write_text('def f(): pass\n',encoding='utf-8')
            index=cg.build_index(root); workspace=WorkspaceTools(root,index)
            model=FakeModel()
            report=run_agent(model,"x"*20000,index,workspace,max_context_chars=10000,
                             report_dir=root/'report')
            self.assertEqual(report['status'],'context_budget_exhausted')
            self.assertEqual(report['model_calls'],0)
            self.assertEqual(model.calls,0)

    def test_fake_model_search_read_preview_apply_test_loop(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);(root/'tests').mkdir()
            (root/'mod.py').write_text("def f():\n    return 'old'\n",encoding='utf-8')
            (root/'tests/test_mod.py').write_text(
                "import unittest\nfrom mod import f\nclass T(unittest.TestCase):\n"
                " def test_f(self): self.assertEqual(f(), 'new')\n",encoding='utf-8')
            index=cg.build_index(root); approvals=[]; model=FakeRepairModel()
            ws=WorkspaceTools(root,index,allowed_test_dirs={'tests'},allow_writes=True,
                              allow_test_execution=True,
                              approval_callback=lambda path,diff: approvals.append((path,diff)) or True)
            report=run_agent(model,"Fix f",index,ws,allow_writes=True,allow_tests=True,
                             report_dir=root/'report')
            self.assertEqual(report['status'],'completed')
            self.assertEqual(report['model_calls'],5)
            self.assertEqual(report['tool_calls'],4)
            self.assertTrue(model.saw_diff)
            self.assertEqual(len(approvals),1)
            self.assertIn("return 'new'",(root/'mod.py').read_text(encoding='utf-8'))

    def test_langgraph_tool_loop_returns_to_model_and_checkpoints(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "mod.py").write_text("def greet(): return 'hello'\n", encoding="utf-8")
            index = cg.build_index(root)
            workspace = WorkspaceTools(root, index)
            model = FakeLangGraphModel()
            report = run_agent_langgraph(model, "find greeting", index, workspace,
                                         report_dir=root / "report")
            self.assertEqual(report["status"], "completed")
            self.assertEqual(report["orchestrator"], "langgraph")
            self.assertEqual(report["model_calls"], 2)
            self.assertEqual(report["tool_calls"], 1)
            self.assertEqual(report["tool_events"][0]["call_id"], "lg-call-1")
            self.assertEqual(report["answer"], "greet() implements the greeting.")

    def test_langgraph_can_use_opt_in_sqlite_checkpoint(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "mod.py").write_text("def greet(): return 'hello'\n", encoding="utf-8")
            index = cg.build_index(root)
            workspace = WorkspaceTools(root, index)
            database = root / "private" / "checkpoints.sqlite"
            report = run_agent_langgraph(FakeLangGraphModel(), "find greeting", index,
                                         workspace, report_dir=root / "report",
                                         checkpoint_db=database)
            self.assertEqual(report["status"], "completed")
            self.assertEqual(report["checkpoint"], str(database.resolve()))
            self.assertTrue(database.is_file())

    def test_langgraph_fake_model_runs_repair_and_test_feedback(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "tests").mkdir()
            (root / "mod.py").write_text("def f():\n    return 'old'\n", encoding="utf-8")
            (root / "tests/test_mod.py").write_text(
                "import unittest\nfrom mod import f\nclass T(unittest.TestCase):\n"
                " def test_f(self): self.assertEqual(f(), 'new')\n", encoding="utf-8")
            index = cg.build_index(root)
            approvals = []
            model = FakeRepairModel()
            workspace = WorkspaceTools(
                root, index, allowed_test_dirs={"tests"}, allow_writes=True,
                allow_test_execution=True,
                approval_callback=lambda path, diff: approvals.append((path, diff)) or True,
            )
            report = run_agent_langgraph(
                model, "Fix f", index, workspace, allow_writes=True, allow_tests=True,
                report_dir=root / "langgraph-report")
            self.assertEqual(report["status"], "completed")
            self.assertEqual(report["model_calls"], 5)
            self.assertEqual(report["tool_calls"], 4)
            self.assertEqual(len(approvals), 1)
            self.assertTrue(model.saw_diff)
            self.assertIn("return 'new'", (root / "mod.py").read_text(encoding="utf-8"))

    def test_langgraph_can_create_file_only_after_host_approval(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
            index = cg.build_index(root)
            approvals = []
            workspace = WorkspaceTools(
                root, index, allow_writes=True,
                approval_callback=lambda path, diff: approvals.append((path, diff)) or True)
            model = FakeCreateFileModel()
            report = run_agent_langgraph(
                model, "Create a module with VALUE set to 42", index, workspace,
                allow_writes=True, report_dir=root / "report")
            self.assertEqual(report["status"], "completed")
            self.assertTrue(model.saw_create_tool)
            self.assertTrue(model.saw_created_result)
            self.assertEqual(len(approvals), 1)
            self.assertEqual((root / "new_module.py").read_text(encoding="utf-8"), "VALUE = 42\n")

    def test_langgraph_sqlite_checkpoint_can_resume_after_provider_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "mod.py").write_text("def greet(): return 'hello'\n", encoding="utf-8")
            index = cg.build_index(root)
            workspace = WorkspaceTools(root, index)
            checkpoint = root / "private" / "runs.sqlite"
            report_dir = root / "report"
            client = ResumeModel()
            first = run_agent_langgraph(
                client, "inspect greeting", index, workspace,
                checkpoint_db=checkpoint, thread_id="resume-test",
                report_dir=report_dir)
            self.assertEqual(first["status"], "error")
            self.assertEqual(first["thread_id"], "resume-test")
            client.fail_on_second = False
            mismatch = run_agent_langgraph(
                client, "inspect greeting", index, workspace,
                checkpoint_db=checkpoint, thread_id="resume-test", resume=True,
                max_tool_calls=23, report_dir=report_dir)
            self.assertEqual(mismatch["status"], "error")
            self.assertIn("configuration does not match", mismatch["failure"]["message"])
            self.assertEqual(client.calls, 2)
            resumed = run_agent_langgraph(
                client, "inspect greeting", index, workspace,
                checkpoint_db=checkpoint, thread_id="resume-test", resume=True,
                report_dir=report_dir)
            self.assertEqual(resumed["status"], "completed")
            self.assertEqual(resumed["answer"], "Resumed after checkpoint.")
            self.assertEqual(resumed["model_calls"], 2)

    def test_planning_node_precedes_tool_react_loop(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "mod.py").write_text("def greet(): return 'hello'\n", encoding="utf-8")
            index = cg.build_index(root)
            workspace = WorkspaceTools(root, index)
            model = FakePlanningModel()
            result = run_agent_langgraph(
                model, "Find the greeting function", index, workspace,
                planning_enabled=True, report_dir=root / "planned-run")
            self.assertEqual(result["status"], "completed")
            self.assertTrue(model.assert_no_tools)
            self.assertTrue(model.saw_plan)
            self.assertEqual(result["plan"]["steps"][0]["id"], "step_1")
            self.assertTrue(model.saw_review)
            self.assertEqual(result["plan_review"]["status"], "verified")
            self.assertEqual(result["model_calls"], 4)
            self.assertEqual(result["tool_calls"], 1)

    def test_planner_rejects_unstructured_plan_without_calling_tools(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "mod.py").write_text("def greet(): pass\n", encoding="utf-8")
            index = cg.build_index(root)
            workspace = WorkspaceTools(root, index)
            result = run_agent_langgraph(
                InvalidPlanModel(), "Find greet", index, workspace,
                planning_enabled=True, report_dir=root / "invalid-plan")
            self.assertEqual(result["status"], "error")
            self.assertIn("planner_response_not_json_object", result["failure"]["message"])
            self.assertEqual(result["tool_calls"], 0)

    def test_plan_review_reports_budget_exhaustion(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "mod.py").write_text("def greet(): pass\n", encoding="utf-8")
            index = cg.build_index(root)
            workspace = WorkspaceTools(root, index)
            model = FakePlanningModel()
            result = run_agent_langgraph(
                model, "Find the greeting function", index, workspace,
                planning_enabled=True, max_model_calls=3,
                report_dir=root / "review-budget")
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["plan_review"]["status"], "not_run_budget")
            self.assertEqual(model.turn, 3)

    def test_approved_persistent_memory_is_recalled_as_untrusted_context(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "mod.py").write_text("def greet(): pass\n", encoding="utf-8")
            index = cg.build_index(root)
            workspace = WorkspaceTools(root, index)
            memory_store = MemoryStore(root / "memory.sqlite")
            memory = memory_store.add(
                scope=scope_for_workspace(root), kind="preference", subject="tests",
                content="Prefer small focused tests.", source="user", reason="explicit request",
                confirm=True)
            client = FakeMemoryClient()
            result = run_agent_langgraph(
                client, "Please explain how to test greet", index, workspace,
                memory_store=memory_store, memory_scope=scope_for_workspace(root),
                report_dir=root / "memory-run")
            self.assertEqual(result["status"], "completed")
            self.assertTrue(client.saw_memory)
            self.assertEqual(result["memory_ids"], [memory["id"]])


if __name__ == "__main__":
    unittest.main(verbosity=2)
