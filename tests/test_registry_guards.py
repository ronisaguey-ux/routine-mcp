#!/usr/bin/env python3
"""Guards that keep a routine from shipping a defect the box already paid for.

Two failures happened on 2026-12-08 while building the arsenal:

  * a python routine was registered as ``json.py``; the interpreter puts the
    script's own directory first on ``sys.path``, so ``import json`` loaded the
    routine and every run died with "partially initialized module";
  * ``register_routine`` accepted ``scope`` but did not advertise it, so every
    routine silently landed private and no other agent could see it.

Both are now write-time errors or advertised fields, and this file pins them.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from routine_mcp import registry, tools  # noqa: E402
from routine_mcp.util import RoutineError  # noqa: E402


class StdlibShadowGuard(unittest.TestCase):
    def test_python_script_named_after_a_stdlib_module_is_refused(self):
        for rel in ("json.py", "os.py", "types.py", "sub/queue.py"):
            with self.assertRaises(RoutineError, msg=rel):
                registry._check_stdlib_shadow(rel)

    def test_other_names_and_other_runtimes_are_allowed(self):
        for rel in ("jsonq.py", "fetch_json.py", "json.sh", "fetch.js", "runner.sh"):
            registry._check_stdlib_shadow(rel)

    def test_write_files_refuses_before_touching_the_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["ROUTINE_MCP_DIR"] = tmp
            try:
                with self.assertRaises(RoutineError):
                    registry.write_files(
                        "shadow",
                        [{"path": "json.py", "content": "import json\nprint(json.dumps({}))\n"}],
                        "json.py",
                        "private",
                    )
                written = registry.write_files(
                    "shadow",
                    [{"path": "jsonq.py", "content": "print('ok')\n"}],
                    "jsonq.py",
                    "private",
                )
                self.assertEqual([row["path"] for row in written], ["jsonq.py"])
            finally:
                os.environ.pop("ROUTINE_MCP_DIR", None)


class ScopeIsAdvertised(unittest.TestCase):
    def _schema(self, name):
        for spec in tools.STATIC_TOOLS:
            if spec["name"] == name:
                return spec
        raise AssertionError(f"{name} not advertised")

    def test_register_advertises_scope(self):
        schema = self._schema("register_routine")["inputSchema"]
        scope = schema["properties"]["scope"]
        self.assertEqual(scope["enum"], ["private", "global"])

    def test_update_advertises_scope(self):
        schema = self._schema("update_routine")["inputSchema"]
        self.assertIn("scope", schema["properties"])

    def test_register_documents_the_bash_contract(self):
        text = self._schema("register_routine")["description"]
        self.assertIn("/bin/bash -e -o pipefail", text)
        self.assertIn("sys.path", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
