import asyncio
import os
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core.plan_runner import BuilderPlanRunner
from core.project_profile import ProjectProfile


class FakeOptimizer:
    async def optimize_context_if_needed(self, llm_client, extra_context, graph_info=""):
        return extra_context


def run(coro):
    return asyncio.run(coro)


class TestBuilderPlanRunner(unittest.TestCase):

    def make_profile(self, workspace):
        return ProjectProfile(
            workspace_path=workspace,
            backend_root="backend",
            backend_language="java",
            frontend_root=None,
            frontend_language="unknown",
            test_framework="mvn",
            source_roots=["backend/src/main/java"],
        )

    def test_prepare_falls_back_to_context_paths_and_builds_contract(self):
        with tempfile.TemporaryDirectory() as workspace:
            target = os.path.join(workspace, "backend/src/main/java/org/demo/controller")
            os.makedirs(target, exist_ok=True)
            file_path = os.path.join(target, "CustomerController.java")
            with open(file_path, "w", encoding="utf-8") as f:
                f.write("class CustomerController {}")

            llm = MagicMock()
            llm.set_role = MagicMock()
            llm.generate = AsyncMock(return_value="not-json")
            runner = BuilderPlanRunner(workspace, self.make_profile(workspace))

            plan = run(runner.prepare(
                spec="Fix customer controller",
                extra_context="touch src/main/java/org/demo/controller/CustomerController.java",
                llm_client=llm,
                context_optimizer=FakeOptimizer(),
                graph_view="graph",
            ))

            self.assertTrue(plan.ok)
            self.assertEqual(plan.mutation_contract.allowed_write_paths, [
                "backend/src/main/java/org/demo/controller/CustomerController.java"
            ])
            self.assertIn("backend/src/main/java/org/demo/controller/CustomerController.java", plan.file_contents)
            self.assertEqual(plan.execution_policy.mode, "force_solo")

    def test_get_test_command_uses_backend_root(self):
        with tempfile.TemporaryDirectory() as workspace:
            runner = BuilderPlanRunner(workspace, self.make_profile(workspace))
            self.assertTrue(runner.get_test_command().startswith("cd backend && mvn test"))


if __name__ == "__main__":
    unittest.main()
