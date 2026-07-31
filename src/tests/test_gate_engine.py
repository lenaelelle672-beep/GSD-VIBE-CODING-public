import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core.gate_engine import GateEngine


class TestGateEngine(unittest.TestCase):

    def test_detects_dirty_workspace_from_porcelain_output(self):
        with patch("core.gate_engine.subprocess.run", return_value=SimpleNamespace(stdout=" M a.py\n?? b.py\n")):
            gate = GateEngine().inspect_workspace("/tmp/ws")
        self.assertTrue(gate.dirty)
        self.assertEqual(gate.signals["status_lines"], 2)

    def test_worker_mode_skips_dirty_gate(self):
        with patch.dict(os.environ, {"GSD_WORKER_MODE": "1"}), \
             patch("core.gate_engine.subprocess.run") as run:
            gate = GateEngine().inspect_workspace("/tmp/ws")
        run.assert_not_called()
        self.assertFalse(gate.dirty)
        self.assertTrue(gate.signals["worker_mode"])


if __name__ == "__main__":
    unittest.main()
