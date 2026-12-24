from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import codegraph_agent as cg
import service
from fastapi.testclient import TestClient


class CodeGraphServiceTests(unittest.TestCase):
    def test_health_discloses_no_secret(self):
        with TestClient(service.app) as client:
            response = client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["write_tools_enabled"])
        self.assertNotIn("api_key", response.text.lower())

    def test_requires_bearer_auth_before_touching_workspace(self):
        with (patch.dict(os.environ, {"CODEGRAPH_SERVICE_API_KEY": "x" * 32}),
              TestClient(service.app) as client):
            response = client.post("/v1/agent/run", json={"task": "inspect"},
                                   headers={"Authorization": "Bearer " + "y" * 32})
        self.assertEqual(response.status_code, 401)

    def test_serves_graph_ui_and_explained_graph_api(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "mod.py").write_text(
                'def entry():\n    """Public entry point."""\n    return helper()\n\n'
                'def helper():\n    """Performs the work."""\n    return 1\n',
                encoding="utf-8")
            index_path = root / "index.json"
            cg.save_index(cg.build_index(root), index_path)
            env = {"CODEGRAPH_SERVICE_API_KEY": "k" * 32,
                   "CODEGRAPH_WORKSPACE": str(root),
                   "CODEGRAPH_INDEX": str(index_path)}
            with (patch.dict(os.environ, env), TestClient(service.app) as client):
                page = client.get("/")
                graph = client.post("/v1/graph", json={
                    "symbol_id": "mod::entry", "direction": "calls", "depth": 1},
                    headers={"Authorization": "Bearer " + "k" * 32})
            self.assertEqual(page.status_code, 200)
            self.assertIn("CodeGraph Agent", page.text)
            self.assertEqual(graph.status_code, 200, graph.text)
            payload = graph.json()
            root_node = next(item for item in payload["nodes"] if item["id"] == "mod::entry")
            self.assertEqual(root_node["description"], "Public entry point.")
            self.assertTrue(any(edge["to"] == "mod::helper" for edge in payload["edges"]))

    def test_memory_api_requires_explicit_save_and_remove_confirmation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
            index_path = root / "index.json"
            cg.save_index(cg.build_index(root), index_path)
            token = "m" * 32
            env = {"CODEGRAPH_SERVICE_API_KEY": token,
                   "CODEGRAPH_WORKSPACE": str(root),
                   "CODEGRAPH_INDEX": str(index_path),
                   "CODEGRAPH_MEMORY_DB": str(root / "memories.sqlite")}
            payload = {"kind": "preference", "subject": "test style",
                       "content": "Run small focused unit tests.",
                       "source": "user request", "reason": "asked to persist"}
            with (patch.dict(os.environ, env), TestClient(service.app) as client):
                headers = {"Authorization": "Bearer " + token}
                denied = client.post("/v1/memory", json=payload, headers=headers)
                saved = client.post("/v1/memory", json=payload,
                                    headers={**headers, "X-Memory-Confirmation": "SAVE"})
                listed = client.get("/v1/memory", headers=headers)
                memory_id = saved.json()["memory"]["id"]
                remove_denied = client.delete(f"/v1/memory/{memory_id}", headers=headers)
                removed = client.delete(
                    f"/v1/memory/{memory_id}",
                    headers={**headers, "X-Memory-Confirmation": "REMOVE"})
            self.assertEqual(denied.status_code, 403)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(len(listed.json()["memories"]), 1)
            self.assertEqual(remove_denied.status_code, 403)
            self.assertEqual(removed.status_code, 200)

    def test_memory_api_scopes_data_to_authenticated_namespace(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
            index_path = root / "index.json"
            cg.save_index(cg.build_index(root), index_path)
            common_env = {"CODEGRAPH_WORKSPACE": str(root),
                          "CODEGRAPH_INDEX": str(index_path),
                          "CODEGRAPH_MEMORY_DB": str(root / "memories.sqlite")}
            token_one, token_two = "a" * 32, "b" * 32
            payload = {"kind": "preference", "subject": "theme", "content": "dark",
                       "source": "user", "reason": "explicit request"}
            with TestClient(service.app) as client:
                with patch.dict(os.environ, {**common_env, "CODEGRAPH_SERVICE_API_KEY": token_one}):
                    saved = client.post(
                        "/v1/memory", json=payload,
                        headers={"Authorization": "Bearer " + token_one,
                                 "X-Memory-Confirmation": "SAVE"})
                with patch.dict(os.environ, {**common_env, "CODEGRAPH_SERVICE_API_KEY": token_two}):
                    other = client.get("/v1/memory", headers={"Authorization": "Bearer " + token_two})
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(other.status_code, 200, other.text)
            self.assertEqual(other.json()["memories"], [])

    def test_agent_502_explains_call_limit_and_run_id(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "mod.py").write_text("def run(): pass\n", encoding="utf-8")
            index_path = root / "index.json"
            cg.save_index(cg.build_index(root), index_path)
            token = "x" * 32
            env = {"CODEGRAPH_SERVICE_API_KEY": token,
                   "CODEGRAPH_WORKSPACE": str(root),
                   "CODEGRAPH_INDEX": str(index_path),
                   "CODEGRAPH_BASE_URL": "http://127.0.0.1:8000/v1",
                   "CODEGRAPH_API_KEY": "local-test-key",
                   "CODEGRAPH_MODEL": "mock-model",
                   "CODEGRAPH_RUNS_DIR": str(root / "runs"),
                   "CODEGRAPH_MEMORY_DB": str(root / "memory.sqlite")}
            result = {"status": "model_call_limit", "failure": None,
                      "model_calls": 12, "tool_calls": 13}
            with (patch.dict(os.environ, env),
                  patch.object(service, "run_agent_langgraph", return_value=result),
                  TestClient(service.app) as client):
                response = client.post(
                    "/v1/agent/run", json={"task": "explain run"},
                    headers={"Authorization": "Bearer " + token})
            self.assertEqual(response.status_code, 502)
            detail = response.json()["detail"]
            self.assertEqual(detail["status"], "model_call_limit")
            self.assertEqual(detail["model_calls"], 12)
            self.assertTrue(detail["run_id"])
            self.assertIn("缩小任务", detail["hint"])

    def test_web_write_requires_admin_enablement(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
            index_path = root / "index.json"
            cg.save_index(cg.build_index(root), index_path)
            token = "w" * 32
            env = {"CODEGRAPH_SERVICE_API_KEY": token,
                   "CODEGRAPH_WORKSPACE": str(root),
                   "CODEGRAPH_INDEX": str(index_path),
                   "CODEGRAPH_SERVICE_ALLOW_WRITES": "false"}
            with (patch.dict(os.environ, env), TestClient(service.app) as client):
                response = client.post("/v1/agent/runs", json={
                    "task": "Create a file", "allow_writes": True},
                    headers={"Authorization": "Bearer " + token})
            self.assertEqual(response.status_code, 403)
            self.assertIn("disabled by the local service administrator", response.text)

    def test_web_write_requires_separate_high_entropy_approval_key(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
            index_path = root / "index.json"
            cg.save_index(cg.build_index(root), index_path)
            token = "q" * 32
            env = {"CODEGRAPH_SERVICE_API_KEY": token,
                   "CODEGRAPH_SERVICE_APPROVAL_KEY": token,
                   "CODEGRAPH_SERVICE_ALLOW_WRITES": "true",
                   "CODEGRAPH_WORKSPACE": str(root),
                   "CODEGRAPH_INDEX": str(index_path)}
            with (patch.dict(os.environ, env), TestClient(service.app) as client):
                response = client.post("/v1/agent/runs", json={
                    "task": "Create a file", "allow_writes": True},
                    headers={"Authorization": "Bearer " + token})
            self.assertEqual(response.status_code, 503)
            self.assertIn("must differ", response.text)

    def test_web_write_waits_for_approval_key_and_exact_diff_decision(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "mod.py"
            source.write_text("VALUE = 1\n", encoding="utf-8")
            index_path = root / "index.json"
            cg.save_index(cg.build_index(root), index_path)
            service_key = "s" * 32
            approval_key = "h" * 40
            env = {"CODEGRAPH_SERVICE_API_KEY": service_key,
                   "CODEGRAPH_SERVICE_APPROVAL_KEY": approval_key,
                   "CODEGRAPH_SERVICE_ALLOW_WRITES": "true",
                   "CODEGRAPH_BASE_URL": "http://127.0.0.1:8000/v1",
                   "CODEGRAPH_API_KEY": "local-test-key",
                   "CODEGRAPH_MODEL": "mock-model",
                   "CODEGRAPH_WORKSPACE": str(root),
                   "CODEGRAPH_INDEX": str(index_path),
                   "CODEGRAPH_RUNS_DIR": str(root / "runs"),
                   "CODEGRAPH_MEMORY_DB": str(root / "memory.sqlite")}

            def fake_runner(client, task, index, workspace, **kwargs):
                result = workspace.execute("create_file", {
                    "path": "created_by_agent.py", "content": "VALUE = 2\n"}, call_id="web-create")
                return {"status": "completed", "answer": "Finished tool loop.",
                        "plan": {"goal": "create file", "steps": [], "done_when": []},
                        "plan_review": {"status": "partial", "completed_steps": [],
                                        "unmet_steps": [], "reason": "mock"},
                        "failure": None, "model_calls": 2, "tool_calls": 1,
                        "tool_events": [{"tool": "create_file", "ok": result.get("created", False)}],
                        "usage": []}

            with (patch.dict(os.environ, env),
                  patch.object(service, "run_agent_langgraph", side_effect=fake_runner),
                  TestClient(service.app) as client):
                auth = {"Authorization": "Bearer " + service_key}
                started = client.post("/v1/agent/runs", json={
                    "task": "Create a file", "allow_writes": True}, headers=auth)
                self.assertEqual(started.status_code, 202, started.text)
                run_id = started.json()["run_id"]
                pending = None
                for _ in range(100):
                    snapshot = client.get(f"/v1/agent/runs/{run_id}", headers=auth).json()
                    if snapshot["pending_approvals"]:
                        pending = snapshot["pending_approvals"][0]
                        break
                    time.sleep(0.01)
                self.assertIsNotNone(pending, snapshot)
                self.assertIn("created_by_agent.py", pending["diff"])
                bad = client.post(
                    f"/v1/agent/runs/{run_id}/approvals/{pending['approval_id']}",
                    json={"decision": "approve"},
                    headers={**auth, "X-Human-Approval-Key": "wrong"})
                self.assertEqual(bad.status_code, 401)
                approved = client.post(
                    f"/v1/agent/runs/{run_id}/approvals/{pending['approval_id']}",
                    json={"decision": "approve"},
                    headers={**auth, "X-Human-Approval-Key": approval_key})
                self.assertEqual(approved.status_code, 200, approved.text)
                final = None
                for _ in range(100):
                    final = client.get(f"/v1/agent/runs/{run_id}", headers=auth).json()
                    if final["status"] == "completed":
                        break
                    time.sleep(0.01)
            self.assertEqual(final["status"], "completed")
            self.assertTrue((root / "created_by_agent.py").is_file())

    def test_web_write_rejection_returns_denial_to_agent_without_file_change(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "mod.py"
            source.write_text("VALUE = 1\n", encoding="utf-8")
            index_path = root / "index.json"
            cg.save_index(cg.build_index(root), index_path)
            service_key = "r" * 32
            approval_key = "a" * 40
            env = {"CODEGRAPH_SERVICE_API_KEY": service_key,
                   "CODEGRAPH_SERVICE_APPROVAL_KEY": approval_key,
                   "CODEGRAPH_SERVICE_ALLOW_WRITES": "true",
                   "CODEGRAPH_BASE_URL": "http://127.0.0.1:8000/v1",
                   "CODEGRAPH_API_KEY": "local-test-key",
                   "CODEGRAPH_MODEL": "mock-model",
                   "CODEGRAPH_WORKSPACE": str(root),
                   "CODEGRAPH_INDEX": str(index_path),
                   "CODEGRAPH_RUNS_DIR": str(root / "runs"),
                   "CODEGRAPH_MEMORY_DB": str(root / "memory.sqlite")}
            observed = {}

            def fake_runner(client, task, index, workspace, **kwargs):
                observed["result"] = workspace.execute("create_file", {
                    "path": "should_not_exist.py", "content": "VALUE = 2\n"})
                return {"status": "completed", "answer": "Host rejected the change.",
                        "plan": None, "plan_review": None, "failure": None,
                        "model_calls": 2, "tool_calls": 1, "tool_events": [], "usage": []}

            with (patch.dict(os.environ, env),
                  patch.object(service, "run_agent_langgraph", side_effect=fake_runner),
                  TestClient(service.app) as client):
                auth = {"Authorization": "Bearer " + service_key}
                started = client.post("/v1/agent/runs", json={
                    "task": "Create a file", "allow_writes": True}, headers=auth)
                run_id = started.json()["run_id"]
                pending = None
                for _ in range(100):
                    snapshot = client.get(f"/v1/agent/runs/{run_id}", headers=auth).json()
                    if snapshot["pending_approvals"]:
                        pending = snapshot["pending_approvals"][0]
                        break
                    time.sleep(0.01)
                self.assertIsNotNone(pending, snapshot)
                rejected = client.post(
                    f"/v1/agent/runs/{run_id}/approvals/{pending['approval_id']}",
                    json={"decision": "reject"},
                    headers={**auth, "X-Human-Approval-Key": approval_key})
                self.assertEqual(rejected.status_code, 200)
                final = None
                for _ in range(100):
                    final = client.get(f"/v1/agent/runs/{run_id}", headers=auth).json()
                    if final["status"] == "completed":
                        break
                    time.sleep(0.01)
            self.assertEqual(observed["result"]["error"], "patch_rejected_by_host")
            self.assertFalse((root / "should_not_exist.py").exists())
            self.assertEqual(final["status"], "completed")


if __name__ == "__main__":
    unittest.main()
