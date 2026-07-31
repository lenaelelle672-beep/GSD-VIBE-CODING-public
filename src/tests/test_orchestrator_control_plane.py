import asyncio
import inspect
import logging
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core.gsd_orchestrator import GsdOrchestrator
from core.mutation_contract import MutationContract
from core.project_profile import ProjectProfile


def run(coro):
    return asyncio.run(coro)


class TestOrchestratorControlPlane(unittest.TestCase):

    def make_orchestrator_shell(self, workspace: str) -> GsdOrchestrator:
        orchestrator = GsdOrchestrator.__new__(GsdOrchestrator)
        orchestrator.workspace_path = workspace
        orchestrator.task_id = "test-task"
        orchestrator.project_name = "test-project"
        orchestrator.logger = logging.getLogger("test-orchestrator")
        orchestrator.project_profile = ProjectProfile(
            workspace_path=workspace,
            backend_root=".",
            backend_language="python",
            frontend_root=None,
            frontend_language="unknown",
            test_framework="pytest",
            source_roots=["."],
        )
        orchestrator.project_languages = orchestrator.project_profile.as_language_dict()
        orchestrator.graph_radar = SimpleNamespace(get_summary_of_impacted_nodes=lambda: "graph")
        orchestrator.context_optimizers = {"builder": MagicMock()}
        orchestrator.llm_client = MagicMock()
        orchestrator.builder = MagicMock()
        orchestrator.builder.run = AsyncMock(return_value={
            "success": True,
            "changed_files": ["app.py"],
            "summary": "ok",
        })
        orchestrator._preload_related_signatures = MagicMock(return_value="")
        return orchestrator

    def test_run_builder_allows_top_level_team_policy(self):
        with tempfile.TemporaryDirectory() as workspace:
            spec_path = os.path.join(workspace, "spec.md")
            with open(spec_path, "w", encoding="utf-8") as f:
                f.write("Update app.py")

            orchestrator = self.make_orchestrator_shell(workspace)
            contract = MutationContract(
                allowed_write_paths=["app.py"],
                required_read_paths=["app.py"],
            )
            plan = SimpleNamespace(
                ok=True,
                mutation_contract=contract,
                execution_policy=SimpleNamespace(mode="force_team", reason="test", signals={}),
                workspace_gate=SimpleNamespace(dirty=False, reason="clean", signals={}),
                safe_context="localization",
                graph_view="graph",
                workspace_tree="app.py",
                file_contents={"app.py": "print('old')\n"},
            )
            orchestrator.builder_plan_runner = SimpleNamespace(
                prepare=AsyncMock(return_value=plan),
                get_test_command=MagicMock(return_value="pytest -q"),
            )

            with patch("core.gsd_orchestrator.vib_bus.emit", new=AsyncMock()):
                success = run(orchestrator._run_builder(spec_path, extra_context="ctx"))

            self.assertTrue(success)
            builder_context = orchestrator.builder.run.await_args.args[0]
            self.assertNotIn("_worker_mode", builder_context)
            self.assertEqual(builder_context["team_mode"], "force_team")
            self.assertTrue(builder_context["freecode_gai"])
            self.assertEqual(builder_context["executor_workflow"], "gai-native")

    def test_orchestrator_no_longer_uses_repo_level_safety_mutations(self):
        source = inspect.getsource(GsdOrchestrator.execute_task)
        self.assertNotIn('"stash", "push"', source)
        self.assertNotIn('"checkout", "--", "."', source)

    def test_structured_builder_blocker_is_terminal_noop(self):
        self.assertTrue(GsdOrchestrator._is_terminal_builder_noop({
            "success": False,
            "changed_files": [],
            "summary": (
                "blocked: true\n"
                "reason: no safe business target authorized\n"
                "missing_info_or_constraint: target points at coverage output\n"
                "attempted_audit_summary: inspected allowed write paths"
            ),
        }))

    def test_unstructured_blocked_text_is_not_terminal_noop(self):
        self.assertFalse(GsdOrchestrator._is_terminal_builder_noop({
            "success": False,
            "changed_files": [],
            "summary": "test output mentioned blocked: true but no structured closeout fields",
        }))


if __name__ == "__main__":
    unittest.main()
