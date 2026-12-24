from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from memory_store import MemoryStore, atomic_export


class MemoryStoreTests(unittest.TestCase):
    def test_memory_requires_confirmation_and_persists_across_connections(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "memory.sqlite"
            store = MemoryStore(path)
            with self.assertRaises(PermissionError):
                store.add(scope="repo:a", kind="preference", subject="style",
                          content="Prefer small functions.", source="user",
                          reason="user asked", confirm=False)
            saved = store.add(scope="repo:a", kind="preference", subject="style",
                              content="Prefer small functions.", source="user",
                              reason="user explicitly requested", confirm=True)
            reopened = MemoryStore(path)
            recalled = reopened.recall(scope="repo:a", query="small functions")
            self.assertEqual(recalled[0]["id"], saved["id"])
            self.assertEqual(recalled[0]["memory_trust"], "user_approved")
            self.assertEqual(reopened.recall(scope="repo:b", query="small functions"), [])

    def test_supersede_withdraw_and_audit_events(self):
        with tempfile.TemporaryDirectory() as temp:
            store = MemoryStore(Path(temp) / "memory.sqlite")
            old = store.add(scope="repo:a", kind="constraint", subject="python",
                            content="Use Python 3.11.", source="user", reason="initial",
                            confirm=True)
            new = store.add(scope="repo:a", kind="constraint", subject="python",
                            content="Use Python 3.12.", source="user", reason="version changed",
                            supersedes_id=old["id"], confirm=True)
            self.assertEqual(store.recall(scope="repo:a", query="Python") [0]["id"], new["id"])
            events = store.events(old["id"])
            self.assertEqual(events[0]["action"], "superseded")
            with self.assertRaises(PermissionError):
                store.withdraw(new["id"], reason="remove", confirm=False)
            store.withdraw(new["id"], reason="user requested removal", confirm=True)
            self.assertEqual(store.recall(scope="repo:a", query="Python"), [])
            self.assertEqual(store.events(new["id"])[0]["action"], "withdrawn")

    def test_export_has_version_and_atomic_file(self):
        with tempfile.TemporaryDirectory() as temp:
            store = MemoryStore(Path(temp) / "memory.sqlite")
            store.add(scope="repo:a", kind="project_note", subject="entry",
                      content="Entry point is main.py.", source="repo review",
                      reason="explicitly approved", confirm=True)
            output = atomic_export(store, "repo:a", Path(temp) / "export.json")
            text = output.read_text(encoding="utf-8")
            self.assertIn('"schema_version": 1', text)
            self.assertIn("main.py", text)


if __name__ == "__main__":
    unittest.main()
