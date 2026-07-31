import os
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from agents.planner import GsdPlanner


def run(coro):
    import asyncio

    return asyncio.run(coro)


class TestGsdPlanner(unittest.TestCase):
    def test_run_writes_to_requested_spec_file(self):
        with tempfile.TemporaryDirectory() as workspace:
            planner = GsdPlanner(workspace)
            planner.llm.generate = AsyncMock(return_value="# Generated Spec\n")
            requested = os.path.join(workspace, ".gsd", "generated_specs", "task.md")

            result = run(planner.run("build feature", requested))

            self.assertEqual(result, requested)
            self.assertTrue(os.path.exists(requested))
            self.assertFalse(os.path.exists(os.path.join(workspace, "spec.md")))

    def test_run_rewrites_placeholder_blocked_json_spec(self):
        with tempfile.TemporaryDirectory() as workspace:
            planner = GsdPlanner(workspace)
            planner.llm.generate = AsyncMock(return_value=(
                '{"blocked": true, "reason": "<一句话定性>", '
                '"missing_info_or_constraint": "<具体缺失项>"}'
            ))
            requested = os.path.join(workspace, ".gsd", "generated_specs", "blocked.md")

            result = run(planner.run("V14 应修点 修改下", requested))

            self.assertEqual(result, requested)
            with open(requested, "r", encoding="utf-8") as f:
                content = f.read()
            self.assertIn("Planner 未能从原始指令生成可执行规格", content)
            self.assertIn("structured blocked closeout", content)
            self.assertNotIn("<一句话定性>", content)
            self.assertNotIn("<具体缺失项>", content)


if __name__ == "__main__":
    unittest.main()
