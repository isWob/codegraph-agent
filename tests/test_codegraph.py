import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import agent_tools
import codegraph_agent as cg


class IndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "pkg").mkdir()
        (self.root / "pkg/__init__.py").write_text("", encoding="utf-8")
        (self.root / "pkg/core.py").write_text(
            "API_VERSION = 'v1'\n\nclass Base:\n    category = 'base'\n"
            "    def ping(self):\n        return 1\n\n"
            "class Store(Base):\n    def write(self, value):\n        return value\n"
            "    def read(self):\n        return self.write(3)\n\n"
            "    def chained(self):\n        return self.make().write(4)\n\n"
            "def helper():\n    return 2\n", encoding="utf-8")
        (self.root / "pkg/api.py").write_text(
            "from pkg.core import Store, helper as help_fn\n"
            "import pkg.core as core\n\n"
            "def run():\n    s = Store()\n    s.read()\n"
            "    help_fn()\n    core.helper()\n"
            "\ndef uncertain():\n    value = Store()\n    value = make_store()\n    value.read()\n", encoding="utf-8")
        (self.root / "pkg/bad.py").write_text("def broken(:\n", encoding="utf-8")
        (self.root / "pkg/.hidden.py").write_text("def hidden(): pass\n", encoding="utf-8")
        (self.root / "pkg/reexport.py").write_text(
            "import pkg.core\ndef use():\n    return pkg.core.helper()\n", encoding="utf-8")
        (self.root / "pkg/ambiguous.py").write_text(
            "def same(): return 1\ndef same(): return 2\n", encoding="utf-8")
        (self.root / "pkg/ambiguous_user.py").write_text(
            "from pkg.ambiguous import same\ndef call(): return same()\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_cross_file_import_calls_and_self_call(self):
        index = cg.build_index(self.root)
        self._last_index = index
        by_id = {s["id"]: s for s in index["symbols"]}
        run = by_id["pkg.api::run"]
        targets = {e["target"] for e in run["calls"]}
        self.assertIn("pkg.core::Store", targets)
        self.assertIn("pkg.core::helper", targets)
        helper_resolutions = {e["resolution"] for e in run["calls"]
                              if e["target"] == "pkg.core::helper"}
        self.assertEqual(helper_resolutions, {"imported_symbol", "imported_module_attribute"})
        uncertain = next(s for s in index["symbols"] if s["id"] == "pkg.api::uncertain")
        self.assertFalse(any(e.get("target", "").endswith("::Store.read")
                             for e in uncertain["calls"]))
        self.assertTrue(any(e["expr"] == "value.read" for e in uncertain["unresolved_calls"]))
        self.assertIn("pkg.api", [m["name"] for m in index["modules"]])
        read = by_id["pkg.core::Store.read"]
        self.assertEqual(read["calls"][0]["target"], "pkg.core::Store.write")
        self.assertEqual(read["calls"][0]["resolution"], "same_class")
        chained = by_id["pkg.core::Store.chained"]
        self.assertFalse(any(e.get("expr") == "self.make().write" for e in chained["calls"]))
        self.assertTrue(any(e.get("expr") == "self.make().write" for e in chained["unresolved_calls"]))

    def test_inheritance_and_reverse_edges(self):
        index = cg.build_index(self.root)
        by_id = {s["id"]: s for s in index["symbols"]}
        store = by_id["pkg.core::Store"]
        self.assertEqual(store["inherits"][0]["target"], "pkg.core::Base")
        self.assertIn("pkg.api::run", [e["source"] for e in by_id["pkg.core::Store.read"]["called_by"]])
        self.assertIn("pkg.core::API_VERSION", by_id)
        self.assertIn("pkg.core::Base.category", by_id)
        self.assertNotIn("pkg.api::run.s", by_id)

    def test_syntax_errors_reported_and_scan_does_not_execute(self):
        marker = self.root / "executed.txt"
        (self.root / "side_effect.py").write_text(
            f"from pathlib import Path\nPath({str(marker)!r}).write_text('bad')\n", encoding="utf-8")
        index = cg.build_index(self.root)
        self.assertFalse(marker.exists())
        self.assertEqual(len(index["errors"]), 1)
        self.assertNotIn("hidden", " ".join(s["name"] for s in index["symbols"]))

    def test_index_redacts_common_credentials_without_shifting_lines(self):
        secret = "sk-" + "A" * 28
        path = self.root / "pkg/credentials.py"
        path.write_text(f"API_KEY = '{secret}'\ndef call():\n    return API_KEY\n", encoding="utf-8")
        index = cg.build_index(self.root)
        func = next(s for s in index["symbols"] if s["id"] == "pkg.credentials::call")
        variable = next(s for s in index["symbols"] if s["id"] == "pkg.credentials::API_KEY")
        self.assertNotIn(secret, func["source"])
        self.assertIn("[REDACTED]", variable["source"])
        self.assertEqual(variable["redacted_secret_count"], 1)
        self.assertEqual(func["start"], 2)

    def test_private_key_redaction_preserves_line_count(self):
        private_key = "-----BEGIN PRIVATE KEY-----\nFAKE_PRIVATE_MATERIAL\n-----END PRIVATE KEY-----"
        redacted, count = cg.redact_text("before\n" + private_key + "\nafter")
        self.assertEqual(count, 1)
        self.assertNotIn("FAKE_PRIVATE_MATERIAL", redacted)
        self.assertEqual(redacted.count("\n"), ("before\n" + private_key + "\nafter").count("\n"))

    def test_index_roundtrip_and_unsupported_version(self):
        index = cg.build_index(self.root)
        self.assertTrue(cg.index_is_fresh(index))
        (self.root / "pkg/core.py").write_text(
            (self.root / "pkg/core.py").read_text(encoding="utf-8") + "\n# changed\n",
            encoding="utf-8")
        self.assertFalse(cg.index_is_fresh(index))
        index = cg.build_index(self.root)
        path = self.root / "index.json"
        cg.save_index(index, path)
        self.assertEqual(cg.load_index(path)["symbol_count"], index["symbol_count"])
        data = json.loads(path.read_text(encoding="utf-8")); data["version"] = 999
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(ValueError):
            cg.load_index(path)

    def test_search_and_graph_evidence(self):
        index = cg.build_index(self.root)
        result = cg.search(index, "which function is called by run to read a store", limit=5)
        self.assertTrue(result)
        graph = cg.graph_neighbors(index, "pkg.core::Store.read")
        self.assertTrue(any(x["id"] == "pkg.api::run" for x in graph["called_by"]))

    def test_tool_facade_is_bounded_and_returns_citations(self):
        index = cg.build_index(self.root)
        definitions = agent_tools.tool_definitions()
        self.assertEqual({x["function"]["name"] for x in definitions},
                         {"search_code", "inspect_symbol", "trace_symbol", "build_logic_graph"})
        bad = agent_tools.execute_tool(index, "search_code", {"query": "x", "surprise": 1})
        self.assertFalse(bad["ok"])
        inspected = agent_tools.execute_tool(index, "inspect_symbol",
                                              {"symbol_id": "pkg.core::Store.read"})
        self.assertEqual(inspected["symbol"]["start"], 11)
        self.assertIn("self.write", inspected["symbol"]["source"])
        logic = agent_tools.execute_tool(index, "build_logic_graph", {
            "symbol_id": "pkg.api::run", "direction": "both", "depth": 2})
        self.assertTrue(logic["ok"])
        self.assertTrue(any(node["id"] == "pkg.api::run" and node["side"] == "root"
                            for node in logic["nodes"]))
        self.assertTrue(all(node["description"] and node["kind"] for node in logic["nodes"]))
        self.assertTrue(any(edge["from"] == "pkg.api::run" for edge in logic["edges"]))
        invalid = agent_tools.execute_tool(index, "build_logic_graph", {
            "symbol_id": "pkg.api::run", "depth": 8})
        self.assertFalse(invalid["ok"])

    def test_plain_package_import_resolution(self):
        index = cg.build_index(self.root)
        run = next(s for s in index["symbols"] if s["id"] == "pkg.reexport::use")
        self.assertTrue(any(e["target"] == "pkg.core::helper" and
                            e["resolution"] == "imported_module_attribute"
                            for e in run["calls"]))

    def test_ambiguous_duplicate_definition_is_not_a_confirmed_edge(self):
        index = cg.build_index(self.root)
        caller = next(s for s in index["symbols"] if s["id"] == "pkg.ambiguous_user::call")
        self.assertFalse(caller["calls"])
        self.assertEqual(caller["unresolved_calls"][0]["expr"], "same")

    def test_module_package_name_collision_gets_distinct_ids(self):
        (self.root / "pkg.py").write_text("def top_file(): return 1\n", encoding="utf-8")
        (self.root / "pkg/__init__.py").write_text("def package_file(): return 2\n", encoding="utf-8")
        index = cg.build_index(self.root)
        ids = [s["id"] for s in index["symbols"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue(any(w["type"] == "module_name_collision" for w in index["warnings"]))
        saved = self.root / "collision-index.json"
        cg.save_index(index, saved)
        cg.load_index(saved)


if __name__ == "__main__":
    unittest.main(verbosity=2)
