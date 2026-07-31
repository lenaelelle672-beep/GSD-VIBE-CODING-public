import asyncio
import os
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core.gai_directive import GaiDirectiveRunner
from core.gsd_orchestrator import GsdOrchestrator
from core.project_profile import ProjectProfile


class TestGaiDirectiveRunner(unittest.TestCase):

    def test_detects_gai_triggers(self):
        self.assertTrue(GaiDirectiveRunner.is_gai_directive("/gai fix app.py"))
        self.assertTrue(GaiDirectiveRunner.is_gai_directive("run GAI fix app.py"))
        self.assertTrue(GaiDirectiveRunner.is_gai_directive("gai fix app.py"))
        self.assertFalse(GaiDirectiveRunner.is_gai_directive("fix app.py"))

    def test_builds_workcard_and_targets(self):
        profile = MagicMock()
        profile.normalize_path.side_effect = lambda p: p
        profile.build_path_rules.return_value = "rules"
        executor = MagicMock()
        runner = GaiDirectiveRunner("/tmp/ws", executor, project_profile=profile)

        directive = runner.build_directive("/gai fix src/app.py and src/test_app.py")

        self.assertEqual(directive.triage_level, "medium")
        self.assertEqual(directive.target_files, ["src/app.py", "src/test_app.py"])
        self.assertIn("GAI WORKCARD", directive.render_workcard())

    def test_no_target_write_intent_requires_confirmation(self):
        profile = MagicMock()
        profile.normalize_path.side_effect = lambda p: p
        profile.build_path_rules.return_value = "rules"
        executor = MagicMock()
        executor.run = AsyncMock(return_value={"success": True, "changed_files": [], "summary": "done"})
        runner = GaiDirectiveRunner("/tmp/ws", executor, project_profile=profile)

        result = asyncio.run(runner.run("/gai fix the broken flow", max_turns=3))

        executor.run.assert_not_called()
        self.assertEqual(result["status"], "needs_confirmation")
        self.assertEqual(result["mode"], "gai")
        self.assertIn("No target files", result["confirm_reason"])
        self.assertIn("No explicit target files", result["workcard"])

    def test_no_target_read_only_directive_uses_no_write_scope(self):
        profile = MagicMock()
        profile.normalize_path.side_effect = lambda p: p
        profile.build_path_rules.return_value = "rules"
        executor = MagicMock()
        executor.run = AsyncMock(return_value={"success": True, "changed_files": [], "summary": "inspected"})
        runner = GaiDirectiveRunner("/tmp/ws", executor, project_profile=profile)

        result = asyncio.run(runner.run("/gai inspect codebase", max_turns=3))

        context = executor.run.call_args.args[0]
        self.assertEqual(context["allowed_write_paths"], [".gsd/__gai_no_write_scope__"])
        self.assertTrue(context["freecode_gai"])
        self.assertEqual(context["executor_workflow"], "gai-native")
        self.assertIn("Do not invent files", context["assignment"])
        self.assertIn("workspace", result["audit"]["target_summaries"])
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["mode"], "gai")

    def test_existing_target_file_executes_with_audit_context_and_closeout(self):
        with tempfile.TemporaryDirectory() as workspace:
            app_path = os.path.join(workspace, "src", "app.py")
            os.makedirs(os.path.dirname(app_path), exist_ok=True)
            with open(app_path, "w", encoding="utf-8") as f:
                f.write("def main():\n    return 'ok'\n")
            profile = ProjectProfile.detect(workspace)
            executor = MagicMock()
            executor.run = AsyncMock(return_value={
                "success": True,
                "changed_files": ["src/app.py"],
                "summary": "patched app",
                "turns_used": 2,
            })
            runner = GaiDirectiveRunner(workspace, executor, project_profile=profile)

            result = asyncio.run(runner.run("/gai fix src/app.py", max_turns=3))

        context = executor.run.call_args.args[0]
        self.assertEqual(context["allowed_write_paths"], ["src/app.py"])
        self.assertEqual(context["required_reading_paths"], ["src/app.py"])
        self.assertIn("[GAI AUDIT]", context["gai_audit"])
        self.assertIn("Target exists: src/app.py", context["gai_audit"])
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["closeout"]["changed_files"], ["src/app.py"])
        self.assertEqual(result["closeout"]["turns_used"], 2)
        self.assertEqual(result["closeout"]["acceptance_status"], "met")

    def test_gai_closeout_fails_when_executor_omits_structured_fields(self):
        with tempfile.TemporaryDirectory() as workspace:
            app_path = os.path.join(workspace, "src", "app.py")
            os.makedirs(os.path.dirname(app_path), exist_ok=True)
            with open(app_path, "w", encoding="utf-8") as f:
                f.write("def main():\n    return 'ok'\n")
            executor = MagicMock()
            executor.run = AsyncMock(return_value={
                "success": True,
                "gai_native": True,
                "closeout_complete": False,
                "closeout_missing_fields": ["evidence", "tests"],
                "changed_files": ["src/app.py"],
                "summary": "done",
                "turns_used": 2,
            })
            runner = GaiDirectiveRunner(workspace, executor, project_profile=ProjectProfile.detect(workspace))

            result = asyncio.run(runner.run("/gai fix src/app.py", max_turns=3))

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["closeout"]["acceptance_status"], "not_met")
        self.assertFalse(result["closeout"]["closeout_complete"])
        self.assertEqual(result["closeout"]["closeout_missing_fields"], ["evidence", "tests"])

    def test_debate_lite_selects_test_first_for_testing_directives(self):
        with tempfile.TemporaryDirectory() as workspace:
            app_path = os.path.join(workspace, "src", "app.py")
            os.makedirs(os.path.dirname(app_path), exist_ok=True)
            with open(app_path, "w", encoding="utf-8") as f:
                f.write("def main():\n    return 'ok'\n")
            executor = MagicMock()
            executor.run = AsyncMock(return_value={"success": True, "changed_files": [], "summary": "done"})
            runner = GaiDirectiveRunner(workspace, executor, project_profile=ProjectProfile.detect(workspace))

            result = asyncio.run(runner.run("/gai add tests for src/app.py", max_turns=3))

        selected = [option for option in result["options"] if option["selected"]]
        self.assertEqual(selected[0]["name"], "Test-first change")

    def test_strategic_directive_requires_confirmation(self):
        with tempfile.TemporaryDirectory() as workspace:
            app_path = os.path.join(workspace, "src", "app.py")
            os.makedirs(os.path.dirname(app_path), exist_ok=True)
            with open(app_path, "w", encoding="utf-8") as f:
                f.write("def main():\n    return 'ok'\n")
            executor = MagicMock()
            executor.run = AsyncMock(return_value={"success": True})
            runner = GaiDirectiveRunner(workspace, executor, project_profile=ProjectProfile.detect(workspace))

            result = asyncio.run(runner.run("/gai strategic redesign src/app.py", max_turns=3))

        executor.run.assert_not_called()
        self.assertEqual(result["status"], "needs_confirmation")
        self.assertIn("Strategic", result["confirm_reason"])

    def test_phase_state_store_records_gai_steps(self):
        with tempfile.TemporaryDirectory() as workspace:
            app_path = os.path.join(workspace, "src", "app.py")
            os.makedirs(os.path.dirname(app_path), exist_ok=True)
            with open(app_path, "w", encoding="utf-8") as f:
                f.write("def main():\n    return 'ok'\n")
            plan_state_store = MagicMock()
            wal_writer = MagicMock()
            executor = MagicMock()
            executor.run = AsyncMock(return_value={"success": True, "changed_files": [], "summary": "done"})
            runner = GaiDirectiveRunner(
                workspace,
                executor,
                project_profile=ProjectProfile.detect(workspace),
                task_id="task-1",
                iteration=7,
                plan_state_store=plan_state_store,
                wal_writer=wal_writer,
            )

            result = asyncio.run(runner.run("/gai fix src/app.py", max_turns=3))

        self.assertEqual(result["status"], "success")
        recorded_steps = [call.args[2] for call in plan_state_store.mark_step.call_args_list]
        self.assertIn("gai:triage", recorded_steps)
        self.assertIn("gai:audit", recorded_steps)
        self.assertIn("gai:execute", recorded_steps)
        self.assertIn("gai:closeout", recorded_steps)
        wal_writer.write_step_started.assert_called_with("task-1", 7, "gai:execute")


class TestGaiOrchestratorRouting(unittest.TestCase):

    def test_orchestrator_routes_gai_before_full_gsd_pipeline(self):
        orchestrator = GsdOrchestrator.__new__(GsdOrchestrator)
        orchestrator.workspace_path = "/tmp/ws"
        orchestrator.builder = MagicMock()
        orchestrator.project_profile = MagicMock()
        orchestrator.logger = MagicMock()
        orchestrator._close_status_reporter = MagicMock()
        orchestrator._execute_task_inner = AsyncMock()

        with patch("core.gsd_orchestrator.GaiDirectiveRunner") as runner_cls:
            runner_cls.is_gai_directive.return_value = True
            runner = MagicMock()
            runner.run = AsyncMock(return_value={"status": "success", "mode": "gai"})
            runner_cls.return_value = runner

            result = asyncio.run(orchestrator.execute_task("/gai fix src/app.py"))

        self.assertEqual(result["mode"], "gai")
        orchestrator._execute_task_inner.assert_not_called()
        runner.run.assert_called_once()
        kwargs = runner_cls.call_args.kwargs
        self.assertEqual(kwargs["task_id"], "main")
        self.assertIsNone(kwargs["plan_state_store"])
        self.assertIsNone(kwargs["wal_writer"])
        orchestrator._close_status_reporter.assert_called_once()


if __name__ == "__main__":
    unittest.main()
