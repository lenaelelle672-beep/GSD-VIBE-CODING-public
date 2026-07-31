import asyncio
import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core.gsd_orchestrator import GsdOrchestrator
from core.plan_state import PlanStateStore
from memory.graph_memory import RepositoryMapMemory


class TestRepositoryMapMemoryJava(unittest.TestCase):

    def test_extracts_java_classes_and_methods(self):
        with tempfile.TemporaryDirectory() as workspace:
            src = os.path.join(workspace, "backend/src/main/java/org/demo/CustomerController.java")
            os.makedirs(os.path.dirname(src), exist_ok=True)
            with open(src, "w", encoding="utf-8") as f:
                f.write(
                    "public class CustomerController {\n"
                    "    public String createCustomer(String name) {\n"
                    "        return name;\n"
                    "    }\n"
                    "}\n"
                )

            ast_map = RepositoryMapMemory(workspace).generate_ast_map()

            self.assertIn("CustomerController.java", ast_map)
            self.assertIn("class CustomerController", ast_map)
            self.assertIn("method createCustomer", ast_map)


class TestPlanStateStore(unittest.TestCase):

    def test_marks_steps_and_saves_builder_plan_artifact(self):
        with tempfile.TemporaryDirectory() as workspace:
            store = PlanStateStore(workspace)
            store.mark_step("T1", 0, "planner", "done", artifact="spec.md")
            plan = SimpleNamespace(
                ok=True,
                target_files=["app.py"],
                safe_context="ctx",
                graph_view="graph",
                workspace_tree="app.py",
                file_contents={"app.py": "print(1)"},
                mutation_contract=SimpleNamespace(allowed_write_paths=["app.py"]),
                execution_policy=SimpleNamespace(mode="force_solo", reason="small", signals={}),
                workspace_gate=SimpleNamespace(dirty=False, reason="clean", signals={}),
                error="",
            )

            artifact = store.save_builder_plan("T1", 0, plan)

            state_path = os.path.join(workspace, ".gsd/plans/T1/iteration-0-state.json")
            with open(state_path, encoding="utf-8") as f:
                state = json.load(f)
            self.assertEqual([s["id"] for s in state["steps"]], ["planner", "builder_plan"])

            artifact_path = os.path.join(workspace, artifact)
            with open(artifact_path, encoding="utf-8") as f:
                payload = json.load(f)
            self.assertEqual(payload["target_files"], ["app.py"])
            self.assertEqual(payload["execution_policy"]["mode"], "force_solo")

    def test_saves_contract_and_gate_snapshots(self):
        with tempfile.TemporaryDirectory() as workspace:
            store = PlanStateStore(workspace)
            contract = SimpleNamespace(
                to_snapshot=lambda: {
                    "contract_id": "contract-1",
                    "allowed_write_paths": ["app.py"],
                    "required_read_paths": ["app.py"],
                }
            )

            artifact = store.save_contract_snapshot("T1", 0, contract)
            store.save_gate_snapshot("T1", 0, "compile_gate", "passed", {"cmd": "compile"})

            with open(os.path.join(workspace, artifact), encoding="utf-8") as f:
                payload = json.load(f)
            self.assertEqual(payload["contract_id"], "contract-1")
            state_path = os.path.join(workspace, ".gsd/plans/T1/iteration-0-state.json")
            with open(state_path, encoding="utf-8") as f:
                state = json.load(f)
            self.assertEqual(state["gates"][0]["id"], "compile_gate")
            self.assertEqual(state["gates"][0]["status"], "passed")


class TestMemoryOrchestratorWiring(unittest.TestCase):

    def test_repository_map_is_wired_to_target_workspace(self):
        with patch("core.gsd_orchestrator.hijack_root_logger"), \
             patch("core.gsd_orchestrator.ProjectProfile.detect") as detect, \
             patch("core.gsd_orchestrator.LanceDBMemory") as lancedb_cls, \
             patch("core.gsd_orchestrator.RepositoryMapMemory") as repo_map_cls, \
             patch("core.gsd_orchestrator.OllamaClient"), \
             patch("core.gsd_orchestrator.FreecodeExecutor"), \
             patch("core.gsd_orchestrator.RootCauseInvestigator"), \
             patch("core.gsd_orchestrator.SwarmSupervisor"), \
             patch("core.gsd_orchestrator.GsdLocalizer"), \
             patch("core.gsd_orchestrator.GsdEvaluator"), \
             patch("core.gsd_orchestrator.GsdPlanner"):
            profile = MagicMock()
            profile.as_language_dict.return_value = {"backend": "python", "frontend": "unknown"}
            profile.build_path_rules.return_value = "rules"
            detect.return_value = profile
            orchestrator = GsdOrchestrator("/tmp/project", task_id="T1")

        self.assertEqual(lancedb_cls.call_args.kwargs["db_path"], "/tmp/project/.gsd/memory/lancedb")
        repo_map_cls.assert_called_once_with(workspace_path="/tmp/project")

    def test_persist_task_experience_writes_success_or_failure(self):
        orchestrator = GsdOrchestrator.__new__(GsdOrchestrator)
        orchestrator.project_name = "demo"
        orchestrator.logger = MagicMock()
        orchestrator.vector_archive = MagicMock()

        orchestrator._persist_task_experience("build feature", {"score": 90, "feedback": "ok"}, "success")

        orchestrator.vector_archive.persist_sprint_experience.assert_called_once()
        kwargs = orchestrator.vector_archive.persist_sprint_experience.call_args.kwargs
        self.assertEqual(kwargs["spec"], "build feature")
        self.assertIn("success", kwargs["tags"])
        self.assertIn("score=90", kwargs["outcome"])

    def test_dual_reasoning_policy_conserves_cloud_after_429_memory(self):
        orchestrator = GsdOrchestrator.__new__(GsdOrchestrator)

        policy = orchestrator._derive_dual_reasoning_policy("previous task hit HTTP 429 Too Many Requests")

        self.assertEqual(policy["cloud_budget"], "conserve")
        self.assertIn("memory:cloud-rate-limit", policy["reasons"])

    def test_dual_reasoning_policy_marks_read_loop_memory(self):
        orchestrator = GsdOrchestrator.__new__(GsdOrchestrator)

        policy = orchestrator._derive_dual_reasoning_policy("stopped read-only tool loop after repeated read_file")

        self.assertEqual(policy["read_strategy"], "guarded_local_first")
        self.assertIn("memory:read-loop", policy["reasons"])

    def test_terminal_builder_noop_detects_max_turns_without_changes(self):
        self.assertTrue(GsdOrchestrator._is_terminal_builder_noop({
            "changed_files": [],
            "summary": "max turns reached or loop interrupted",
        }))
        self.assertFalse(GsdOrchestrator._is_terminal_builder_noop({
            "changed_files": ["src/app.py"],
            "summary": "max turns reached or loop interrupted",
        }))

    def test_statistical_policy_uses_observation_count_not_unique_patterns(self):
        orchestrator = GsdOrchestrator.__new__(GsdOrchestrator)
        orchestrator.logger = MagicMock()
        orchestrator.vector_archive = MagicMock()
        orchestrator.vector_archive.get_error_pattern_stats.return_value = {
            "total_patterns": 1,
            "total_observations": 12,
            "overall_success_rate": 10.0,
            "success_rate_by_type": {"read_loop": 0.0},
            "top_failure_modes": [{"error_type": "read_loop", "fail_count": 12}],
            "total_fail": 12,
        }

        policy = orchestrator._derive_statistical_policy()

        self.assertIsNotNone(policy)
        self.assertEqual(policy["cloud_budget"], "conserve")
        self.assertEqual(policy["read_strategy"], "guarded_local_first")

    def test_auto_ship_is_disabled_by_default(self):
        orchestrator = GsdOrchestrator.__new__(GsdOrchestrator)
        orchestrator.logger = MagicMock()

        with patch.dict(os.environ, {}, clear=True), \
             patch("core.gsd_orchestrator.subprocess.run") as run_mock:
            asyncio.run(orchestrator._ship_to_github("build feature"))

        run_mock.assert_not_called()
        orchestrator.logger.info.assert_called()


if __name__ == "__main__":
    unittest.main()
