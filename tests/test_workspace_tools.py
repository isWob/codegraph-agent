import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import codegraph_agent as cg
from workspace_tools import WorkspaceTools


class WorkspaceToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "tests").mkdir()
        (self.root / "mod.py").write_text("def f():\n    return 'old'\n", encoding="utf-8")
        (self.root / "tests/test_mod.py").write_text(
            "import unittest\nfrom mod import f\nclass T(unittest.TestCase):\n"
            " def test_f(self): self.assertEqual(f(), 'new')\n", encoding="utf-8")
        self.index = cg.build_index(self.root)
        self.trace = self.root / "trace/events.jsonl"
        self.tools = WorkspaceTools(self.root, self.index, allowed_test_dirs={"tests"},
                                    allow_writes=True, allow_test_execution=True,
                                    approval_callback=lambda path, diff: True,
                                    trace_path=self.trace, command_timeout=10)

    def tearDown(self):
        self.tmp.cleanup()

    def test_path_traversal_rejected(self):
        outside = Path(self.tmp.name).parent / "outside-secret.txt"
        outside.write_text("secret", encoding="utf-8")
        try:
            result = self.tools.execute("read_file", {"path": "../outside-secret.txt"})
            self.assertFalse(result["ok"])
            self.assertIn("path_must_stay_inside_workspace", result["error"])
        finally:
            outside.unlink(missing_ok=True)

    def test_compare_and_swap_rejects_stale_patch(self):
        snapshot = self.tools.execute("read_file", {"path": "mod.py"})
        self.assertTrue(snapshot["ok"])
        preview = self.tools.execute("preview_replace", {
            "path": "mod.py", "old": "return 'old'", "new": "return 'new'",
            "expected_sha256": snapshot["sha256"]})
        self.assertTrue(preview["ok"])
        (self.root / "mod.py").write_text("def f():\n    return 'external'\n", encoding="utf-8")
        applied = self.tools.execute("apply_replace", {
            "path": "mod.py", "old": "return 'old'", "new": "return 'new'",
            "expected_sha256": snapshot["sha256"]})
        self.assertEqual(applied["error"], "stale_file_hash")
        self.assertIn("external", (self.root / "mod.py").read_text(encoding="utf-8"))

    def test_apply_patch_and_fixed_test_command(self):
        snapshot = self.tools.execute("read_file", {"path": "mod.py"})
        applied = self.tools.execute("apply_replace", {
            "path": "mod.py", "old": "return 'old'", "new": "return 'new'",
            "expected_sha256": snapshot["sha256"]})
        self.assertTrue(applied["applied"])
        tests = self.tools.execute("run_tests", {"test_dir": "tests"})
        self.assertTrue(tests["ok"], tests)
        denied = self.tools.execute("run_tests", {"test_dir": "."})
        self.assertEqual(denied["error"], "test_directory_not_allowlisted")

    def test_trace_omits_source_patch_contents(self):
        snapshot = self.tools.execute("read_file", {"path": "mod.py"}, call_id="read-1")
        self.assertTrue(snapshot["ok"])
        rejected = self.tools.execute("read_file", {"path": "mod.py", "secret": "not accepted"})
        self.assertFalse(rejected["ok"])
        events = [json.loads(x) for x in self.trace.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([x["phase"] for x in events],
                         ["started", "completed", "started", "completed"])
        self.assertNotIn("return 'old'", self.trace.read_text(encoding="utf-8"))
        self.assertEqual(events[0]["call_id"], "read-1")

    def test_host_capability_flags_default_to_denied(self):
        readonly_names = {item["function"]["name"] for item in WorkspaceTools.definitions()}
        self.assertTrue({"read_file", "search_text", "preview_replace"} <= readonly_names)
        self.assertFalse({"apply_replace", "write_file", "create_file", "run_tests"} & readonly_names)
        enabled_names = {item["function"]["name"] for item in
                         WorkspaceTools.definitions(include_writes=True, include_tests=True)}
        self.assertTrue({"apply_replace", "write_file", "create_file", "run_tests"} <= enabled_names)
        locked = WorkspaceTools(self.root, self.index, allowed_test_dirs={"tests"})
        snapshot = locked.execute("read_file", {"path": "mod.py"})
        blocked_write = locked.execute("apply_replace", {
            "path": "mod.py", "old": "old", "new": "new",
            "expected_sha256": snapshot["sha256"]})
        blocked_tests = locked.execute("run_tests", {"test_dir": "tests"})
        self.assertEqual(blocked_write["error"], "workspace_writes_not_approved_by_host")
        self.assertEqual(blocked_tests["error"], "test_execution_not_approved_by_host")
        blocked_full_write = locked.execute("write_file", {
            "path": "mod.py", "content": "def f(): pass\n",
            "expected_sha256": snapshot["sha256"]})
        blocked_create = locked.execute("create_file", {
            "path": "new_module.py", "content": "VALUE = 1\n"})
        self.assertEqual(blocked_full_write["error"], "workspace_writes_not_approved_by_host")
        self.assertEqual(blocked_create["error"], "workspace_writes_not_approved_by_host")

    def test_full_file_write_uses_hash_and_host_approval(self):
        snapshot = self.tools.execute("read_file", {"path": "mod.py"})
        approvals = []
        writer = WorkspaceTools(
            self.root, self.index, allow_writes=True,
            approval_callback=lambda path, diff: approvals.append((path, diff)) or True,
        )
        result = writer.execute("write_file", {
            "path": "mod.py", "content": "def f():\n    return 'updated'\n",
            "expected_sha256": snapshot["sha256"]})
        self.assertTrue(result["applied"], result)
        self.assertEqual(len(approvals), 1)
        self.assertIn("updated", approvals[0][1])
        self.assertIn("return 'updated'", (self.root / "mod.py").read_text(encoding="utf-8"))
        stale = writer.execute("write_file", {
            "path": "mod.py", "content": "def f(): return 0\n",
            "expected_sha256": snapshot["sha256"]})
        self.assertEqual(stale["error"], "stale_file_hash")

    def test_create_file_is_approved_and_never_overwrites(self):
        approvals = []
        creator = WorkspaceTools(
            self.root, self.index, allow_writes=True,
            approval_callback=lambda path, diff: approvals.append((path, diff)) or True,
        )
        result = creator.execute("create_file", {
            "path": "new_module.py", "content": "VALUE = 1\n"})
        self.assertTrue(result["created"], result)
        self.assertEqual((self.root / "new_module.py").read_text(encoding="utf-8"), "VALUE = 1\n")
        conflict = creator.execute("create_file", {
            "path": "new_module.py", "content": "VALUE = 2\n"})
        self.assertEqual(conflict["error"], "file_already_exists")
        self.assertEqual((self.root / "new_module.py").read_text(encoding="utf-8"), "VALUE = 1\n")
        self.assertEqual(len(approvals), 1)

    def test_patch_requires_host_confirmation_callback(self):
        snapshot = self.tools.execute("read_file", {"path": "mod.py"})
        no_approval = WorkspaceTools(self.root, self.index, allow_writes=True)
        result = no_approval.execute("apply_replace", {
            "path": "mod.py", "old": "old", "new": "new",
            "expected_sha256": snapshot["sha256"]})
        self.assertEqual(result["error"], "patch_approval_callback_required")
        rejecting = WorkspaceTools(self.root, self.index, allow_writes=True,
                                   approval_callback=lambda path, diff: False)
        result = rejecting.execute("apply_replace", {
            "path": "mod.py", "old": "old", "new": "new",
            "expected_sha256": snapshot["sha256"]})
        self.assertEqual(result["error"], "patch_rejected_by_host")
        self.assertIn("old", (self.root / "mod.py").read_text(encoding="utf-8"))

    def test_sensitive_files_are_not_readable(self):
        (self.root / ".env").write_text("API_KEY=secret", encoding="utf-8")
        result = self.tools.execute("read_file", {"path": ".env"})
        self.assertFalse(result["ok"])
        self.assertIn("hidden_or_sensitive", result["error"])

    def test_read_file_redacts_key_but_hashes_original_bytes(self):
        secret = "sk-" + "B" * 28
        source = self.root / "mod.py"
        source.write_text(f"API_KEY = '{secret}'\n", encoding="utf-8")
        index = cg.build_index(self.root)
        reader = WorkspaceTools(self.root, index)
        result = reader.execute("read_file", {"path": "mod.py"})
        self.assertTrue(result["ok"])
        self.assertNotIn(secret, result["text"])
        self.assertIn("[REDACTED]", result["text"])
        self.assertEqual(result["sha256"], hashlib.sha256(source.read_bytes()).hexdigest())
        searched = self.tools.execute("search_text", {"query": "API_KEY"})
        self.assertTrue(searched["ok"])
        self.assertTrue(searched["results"])
        self.assertNotIn(secret, searched["results"][0]["text"])

    def test_test_timeout_is_reported(self):
        (self.root / "tests/test_slow.py").write_text(
            "import time\ntime.sleep(3)\n", encoding="utf-8")
        limited = WorkspaceTools(self.root, self.index, allowed_test_dirs={"tests"},
                                 allow_test_execution=True, command_timeout=1)
        result = limited.execute("run_tests", {"test_dir": "tests"})
        self.assertEqual(result["error"], "test_timeout")

    def test_docker_test_runner_uses_readonly_networkless_bounded_container(self):
        isolated = WorkspaceTools(
            self.root, self.index, allowed_test_dirs={"tests"},
            allow_test_execution=True, test_runner="docker",
            test_docker_image="python:3.12-slim", command_timeout=15,
        )
        completed = subprocess.CompletedProcess([], 0, "tests passed", "")
        with patch("workspace_tools.subprocess.run", return_value=completed) as run:
            result = isolated.execute("run_tests", {"test_dir": "tests"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["runner"], "docker")
        self.assertEqual(result["sandbox_note"], "container has no network and read-only workspace mount")
        argv = run.call_args.args[0]
        self.assertIn("--network=none", argv)
        self.assertIn("--read-only", argv)
        self.assertIn("--user=65534:65534", argv)
        self.assertIn("--cap-drop=ALL", argv)
        self.assertIn("--security-opt=no-new-privileges:true", argv)
        self.assertIn("--memory=1g", argv)
        self.assertIn("--cpus=1.0", argv)
        self.assertIn("--pids-limit=128", argv)
        self.assertEqual(run.call_args.kwargs["shell"], False)
        self.assertIsNone(run.call_args.kwargs["cwd"])

    def test_docker_timeout_removes_running_container(self):
        isolated = WorkspaceTools(
            self.root, self.index, allowed_test_dirs={"tests"},
            allow_test_execution=True, test_runner="docker",
            test_docker_image="python:3.12-slim", command_timeout=1,
        )
        commands = []

        def run_command(argv, **kwargs):
            commands.append(argv)
            if argv[1] == "run":
                cidfile = Path(argv[argv.index("--cidfile") + 1])
                cidfile.write_text("a" * 64, encoding="ascii")
                raise subprocess.TimeoutExpired(argv, 1, output="", stderr="timeout")
            return subprocess.CompletedProcess(argv, 0, "", "")

        with patch("workspace_tools.subprocess.run", side_effect=run_command):
            result = isolated.execute("run_tests", {"test_dir": "tests"})
        self.assertEqual(result["error"], "test_timeout")
        self.assertEqual(result["container_cleanup"], "removed")
        self.assertEqual(commands[1][:3], ["docker", "rm", "--force"])
        self.assertEqual(commands[1][-1], "a" * 64)

    def test_docker_test_runner_requires_fixed_safe_image(self):
        with self.assertRaises(ValueError):
            WorkspaceTools(self.root, self.index, test_runner="docker",
                            test_docker_image="python:3.12 --privileged")

    def test_trace_start_failure_blocks_mutation(self):
        target = self.root / "trace-blocker"
        target.mkdir()
        broken = WorkspaceTools(self.root, self.index, allow_writes=True,
                                approval_callback=lambda path, diff: True, trace_path=target)
        snapshot = self.tools.execute("read_file", {"path": "mod.py"})
        with patch.object(broken, "_trace", side_effect=OSError("disk full")):
            result = broken.execute("apply_replace", {
                "path": "mod.py", "old": "old", "new": "new",
                "expected_sha256": snapshot["sha256"]})
        self.assertEqual(result["error"], "audit_trace_start_failed_not_executed")
        self.assertIn("old", (self.root / "mod.py").read_text(encoding="utf-8"))

    def test_trace_completion_failure_marks_write_outcome_unknown(self):
        broken = WorkspaceTools(self.root, self.index, allow_writes=True,
                                approval_callback=lambda path, diff: True)
        snapshot = broken.execute("read_file", {"path": "mod.py"})
        real_trace = broken._trace
        def fail_completion(call_id, name, args, result, elapsed_ms, *, phase):
            if phase == "completed":
                raise OSError("disk full")
            real_trace(call_id, name, args, result, elapsed_ms, phase=phase)
        with patch.object(broken, "_trace", side_effect=fail_completion):
            result = broken.execute("apply_replace", {
                "path": "mod.py", "old": "old", "new": "new",
                "expected_sha256": snapshot["sha256"]})
        self.assertEqual(result["error"], "audit_trace_completion_failed")
        self.assertTrue(result["outcome_may_have_changed"])
        self.assertIn("new", (self.root / "mod.py").read_text(encoding="utf-8"))

    def test_trace_completion_failure_marks_full_write_outcome_unknown(self):
        broken = WorkspaceTools(self.root, self.index, allow_writes=True,
                                approval_callback=lambda path, diff: True)
        snapshot = broken.execute("read_file", {"path": "mod.py"})
        real_trace = broken._trace

        def fail_completion(call_id, name, args, result, elapsed_ms, *, phase):
            if phase == "completed":
                raise OSError("disk full")
            real_trace(call_id, name, args, result, elapsed_ms, phase=phase)

        with patch.object(broken, "_trace", side_effect=fail_completion):
            result = broken.execute("write_file", {
                "path": "mod.py", "content": "def f():\n    return 'written'\n",
                "expected_sha256": snapshot["sha256"]})
        self.assertEqual(result["error"], "audit_trace_completion_failed")
        self.assertTrue(result["outcome_may_have_changed"])
        self.assertIn("written", (self.root / "mod.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
