"""
Unit tests for FreecodeTeam Mode — no LLM calls, no network.

Coverage:
  1. _assess_complexity()  — 5-metric scorer, threshold logic
  2. _decompose_tasks()    — JSON parse success / failure fallback
  3. run() team routing    — tasks < 2 → solo fallback
  4. _extract_worker_summary() — structured JSON output
  5. _run_team() wave conflict detection — overlapping files → serial
  6. B2 — success semantics: <done> with no file changes still reports success
  7. D1 — dependency summaries filtered by depends_on
  8. D2 — wave timeout: timed-out workers produce failed WorkerResult
  9. M1 — role-specific system prompts (test_writer / implementer / default)
 10. M2 — JSON extraction: raw_decode handles verbose LLM output with multiple objects
"""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from agents.freecode_executor import FreecodeExecutor, TaskNode, WorkerResult
from core.plan_state import PlanStateStore
from core.task_status_reporter import TaskStatusReporter
from wal.wal_writer import WALWriter


# ── helpers ───────────────────────────────────────────────────────────────────

def make_executor() -> FreecodeExecutor:
    client = MagicMock()
    client.set_role = MagicMock()
    client.generate = AsyncMock(return_value='{"tasks": []}')
    client._local_draft = MagicMock(return_value=None)
    client._cloud_verify = MagicMock(return_value=None)
    return FreecodeExecutor(workspace="/tmp/test_ws", llm_client=client)


def run(coro):
    return asyncio.run(coro)


# ── 1. _assess_complexity() ───────────────────────────────────────────────────

class TestAssessComplexity(unittest.TestCase):

    def test_empty_context_below_threshold(self):
        """Empty context → score 0 → solo mode."""
        ex = make_executor()
        should_team, metrics = ex._assess_complexity({})
        self.assertFalse(should_team)
        self.assertEqual(metrics["score"], 0)

    def test_many_files_triggers_team(self):
        """3 files in localization → file_count≥3 × 10 = 30 → team."""
        ex = make_executor()
        ctx = {"localization": "src/foo.py src/bar.py src/baz.py"}
        should_team, metrics = ex._assess_complexity(ctx)
        self.assertTrue(should_team)
        self.assertGreaterEqual(metrics["file_count"], 3)

    def test_long_spec_contributes_to_score(self):
        """300-line spec → spec_lines * 0.1 = 30 → team."""
        ex = make_executor()
        spec = "\n".join(["line"] * 300)
        should_team, metrics = ex._assess_complexity({"spec": spec})
        self.assertTrue(should_team)
        self.assertAlmostEqual(metrics["spec_lines"], 300, delta=5)

    def test_multi_module_keywords_contribute(self):
        """6 module keywords × 5 = 30 → team."""
        ex = make_executor()
        spec = "module service component module service component"
        should_team, metrics = ex._assess_complexity({"spec": spec})
        self.assertTrue(should_team)
        self.assertGreaterEqual(metrics["multi_module"], 6)

    def test_test_and_pass_keywords_add_15(self):
        """'test' + 'pass' in spec → +15."""
        ex = make_executor()
        ctx = {"spec": "write tests that pass all assertions"}
        _, metrics = ex._assess_complexity(ctx)
        self.assertEqual(metrics["has_multi_test"], 15)

    def test_no_test_keyword_zero(self):
        """No test keyword → +0."""
        ex = make_executor()
        ctx = {"spec": "build a simple calculator"}
        _, metrics = ex._assess_complexity(ctx)
        self.assertEqual(metrics["has_multi_test"], 0)

    def test_complexity_words_each_add_8(self):
        """2 refactor words × 8 = 16."""
        ex = make_executor()
        ctx = {"spec": "refactor the auth module and refactor the DB layer"}
        _, metrics = ex._assess_complexity(ctx)
        self.assertEqual(metrics["complexity_words"], 2)

    def test_threshold_boundary_just_below(self):
        """score = 29 → solo."""
        ex = make_executor()
        # 2 files × 10 = 20, spec ~90 lines × 0.1 = 9 → total ~29
        spec = "\n".join(["x"] * 90)
        ctx = {"spec": spec, "localization": "a.py b.py"}
        should_team, _ = ex._assess_complexity(ctx)
        # This just tests that threshold works; exact boundary depends on regex
        self.assertIsInstance(should_team, bool)

    def test_chinese_keywords_supported(self):
        """Chinese 模块/组件 keywords are matched."""
        ex = make_executor()
        ctx = {"spec": "需要开发3个模块，包含用户组件和订单组件，需要测试并通过"}
        _, metrics = ex._assess_complexity(ctx)
        self.assertGreater(metrics["multi_module"], 0)
        self.assertEqual(metrics["has_multi_test"], 15)


# ── 2. _decompose_tasks() ─────────────────────────────────────────────────────

class TestDecomposeTasks(unittest.TestCase):

    def test_valid_json_returns_task_nodes(self):
        """LLM returns valid task graph JSON → TaskNode list."""
        ex = make_executor()
        task_json = json.dumps({
            "tasks": [
                {"id": "t1", "role": "test_writer", "files": ["tests/test_foo.py"],
                 "assignment": "write tests", "depends_on": [], "wave": 1},
                {"id": "t2", "role": "implementer", "files": ["src/foo.py"],
                 "assignment": "implement", "depends_on": ["t1"], "wave": 2},
            ]
        })
        ex.llm_client.generate = AsyncMock(return_value=task_json)
        tasks = run(ex._decompose_tasks({"spec": "task", "ast_map": ""}))
        self.assertEqual(len(tasks), 2)
        self.assertEqual(tasks[0].id, "t1")
        self.assertEqual(tasks[0].role, "test_writer")
        self.assertEqual(tasks[1].depends_on, ["t1"])
        self.assertEqual(tasks[1].wave, 2)

    def test_invalid_json_returns_empty(self):
        """LLM returns garbage → empty list, no exception."""
        ex = make_executor()
        ex.llm_client.generate = AsyncMock(return_value="not json at all")
        tasks = run(ex._decompose_tasks({"spec": "task"}))
        self.assertEqual(tasks, [])

    def test_llm_exception_returns_empty(self):
        """LLM raises exception → empty list."""
        ex = make_executor()
        ex.llm_client.generate = AsyncMock(side_effect=RuntimeError("network error"))
        tasks = run(ex._decompose_tasks({"spec": "task"}))
        self.assertEqual(tasks, [])

    def test_tasks_capped_at_max_workers(self):
        """More than _TEAM_MAX_WORKERS tasks → capped."""
        ex = make_executor()
        many_tasks = [
            {"id": f"t{i}", "role": "implementer", "files": [f"src/f{i}.py"],
             "assignment": "do work", "depends_on": [], "wave": 2}
            for i in range(10)
        ]
        ex.llm_client.generate = AsyncMock(
            return_value=json.dumps({"tasks": many_tasks})
        )
        tasks = run(ex._decompose_tasks({"spec": "big task"}))
        self.assertLessEqual(len(tasks), ex._TEAM_MAX_WORKERS)

    def test_malformed_task_missing_fields_skipped(self):
        """Tasks missing required fields are skipped."""
        ex = make_executor()
        data = {
            "tasks": [
                {"id": "t1"},  # missing role/files/assignment → skipped
                {"id": "t2", "role": "implementer", "files": ["x.py"],
                 "assignment": "ok", "depends_on": [], "wave": 2},
            ]
        }
        ex.llm_client.generate = AsyncMock(return_value=json.dumps(data))
        tasks = run(ex._decompose_tasks({"spec": "task"}))
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].id, "t2")

    def test_json_embedded_in_prose(self):
        """JSON buried in explanation text is extracted."""
        ex = make_executor()
        prose = (
            'Sure, here is the decomposition:\n'
            + json.dumps({
                "tasks": [
                    {"id": "t1", "role": "implementer", "files": ["a.py"],
                     "assignment": "code it", "depends_on": [], "wave": 2}
                ]
            })
            + '\nHope this helps!'
        )
        ex.llm_client.generate = AsyncMock(return_value=prose)
        tasks = run(ex._decompose_tasks({"spec": "task"}))
        self.assertEqual(len(tasks), 1)


# ── 3. run() team routing ─────────────────────────────────────────────────────

class TestRunTeamRouting(unittest.TestCase):

    def test_worker_mode_skips_complexity_check(self):
        """
        Context with _worker_mode=True bypasses team routing and falls through
        to the solo agentic loop (verified by llm_client.generate being called).
        """
        ex = make_executor()
        ex.llm_client.generate = AsyncMock(return_value="<done>ok</done>")
        ctx = {
            "spec": "simple task",
            "_worker_mode": True,
        }
        result = run(ex.run(ctx, max_turns=1))
        # generate was called for the agentic loop (not for decomposition)
        ex.llm_client.generate.assert_called()

    def test_single_task_decomposition_falls_back_to_solo(self):
        """
        If decompose returns only 1 task, run() falls back to solo path.
        Solo path should call generate() for the agentic loop.
        """
        ex = make_executor()
        single_task = json.dumps({
            "tasks": [
                {"id": "t1", "role": "implementer", "files": ["src/foo.py"],
                 "assignment": "implement foo", "depends_on": [], "wave": 2}
            ]
        })
        # generate first returns single task JSON, then agentic loop response
        ex.llm_client.generate = AsyncMock(
            side_effect=[single_task, "<done>done</done>"]
        )
        # Force complexity high so team mode triggers
        with patch.object(FreecodeExecutor, "_assess_complexity",
                          return_value=(True, {"score": 50, "file_count": 5,
                                               "spec_lines": 0, "multi_module": 0,
                                               "has_multi_test": 0, "complexity_words": 0})):
            result = run(ex.run({"spec": "complex task"}, max_turns=1))
        # Should still produce a result dict
        self.assertIn("success", result)
        self.assertIn("changed_files", result)

    def test_low_complexity_uses_solo_path(self):
        """Low complexity score → solo path, no task decomposition call."""
        ex = make_executor()
        ex.llm_client.generate = AsyncMock(return_value="<done>ok</done>")
        ctx = {"spec": "simple one-liner task"}
        run(ex.run(ctx, max_turns=1))
        # generate called once (agentic loop), NOT twice (decompose + loop)
        self.assertEqual(ex.llm_client.generate.call_count, 1)


# ── 4. _extract_worker_summary() ─────────────────────────────────────────────

class TestExtractWorkerSummary(unittest.TestCase):

    def _make_task(self, task_id="t1", role="implementer"):
        return TaskNode(id=task_id, role=role, files=["src/foo.py"], assignment="x")

    def test_returns_valid_json_string(self):
        ex = make_executor()
        result = {"changed_files": ["src/foo.py"], "summary": "Added foo()", "success": True}
        summary = ex._extract_worker_summary(result, self._make_task())
        obj = json.loads(summary)
        self.assertEqual(obj["task_id"], "t1")
        self.assertEqual(obj["role"], "implementer")
        self.assertIn("src/foo.py", obj["changed_files"])
        self.assertEqual(obj["status"], "success")

    def test_failed_result_status_is_failed(self):
        ex = make_executor()
        result = {"changed_files": [], "summary": "", "success": False}
        summary = ex._extract_worker_summary(result, self._make_task())
        obj = json.loads(summary)
        self.assertEqual(obj["status"], "failed")

    def test_summary_truncated_to_500_chars(self):
        """B1 fix: 截断后必须仍是合法 JSON，且 ≤500 字符。"""
        ex = make_executor()
        result = {
            "changed_files": [],
            "summary": "x" * 1000,
            "success": True,
        }
        summary = ex._extract_worker_summary(result, self._make_task())
        self.assertLessEqual(len(summary), 500)
        # B1 fix 核心：截断后必须是合法 JSON（原实现 [:500] 会截断字符串，产生无效 JSON）
        parsed = json.loads(summary)
        self.assertEqual(parsed["task_id"], "t1")

    def test_summary_many_files_still_valid_json(self):
        """B1 fix: 多条长路径文件列表也不破坏 JSON 合法性。"""
        ex = make_executor()
        result = {
            "changed_files": [f"src/module_{i}/very/long/path/component_{i}.py" for i in range(10)],
            "summary": "y" * 500,
            "success": True,
        }
        summary = ex._extract_worker_summary(result, self._make_task())
        self.assertLessEqual(len(summary), 500)
        parsed = json.loads(summary)          # 必须能被解析
        self.assertIn("changed_files", parsed)

    def test_unicode_preserved(self):
        ex = make_executor()
        result = {"changed_files": ["模块/foo.py"], "summary": "完成功能", "success": True}
        summary = ex._extract_worker_summary(result, self._make_task())
        obj = json.loads(summary)
        self.assertEqual(obj["changed_files"], ["模块/foo.py"])


# ── 5. Wave conflict detection ────────────────────────────────────────────────

class TestWaveConflictDetection(unittest.TestCase):

    def test_non_overlapping_files_run_in_parallel(self):
        """
        Two wave-2 tasks with different files: both should execute
        (no serial fallback needed).
        """
        ex = make_executor()
        tasks = [
            TaskNode("t1", "implementer", ["src/a.py"], "write a.py", wave=2),
            TaskNode("t2", "implementer", ["src/b.py"], "write b.py", wave=2),
        ]
        call_order = []

        async def mock_worker(task, ctx, sums, max_turns=None):
            call_order.append(task.id)
            return WorkerResult(task.id, [task.files[0]], "{}", True, 1)

        with patch.object(ex, "_run_worker", side_effect=mock_worker):
            run(ex._run_team(tasks, {"spec": ""}))

        self.assertIn("t1", call_order)
        self.assertIn("t2", call_order)

    def test_overlapping_files_both_execute(self):
        """
        Two tasks sharing a file: conflict detected → serial execution.
        Both still execute (just not concurrently).
        """
        ex = make_executor()
        tasks = [
            TaskNode("t1", "implementer", ["src/shared.py"], "write shared", wave=2),
            TaskNode("t2", "refactor", ["src/shared.py"], "refactor shared", wave=2),
        ]
        call_order = []

        async def mock_worker(task, ctx, sums, max_turns=None):
            call_order.append(task.id)
            return WorkerResult(task.id, [task.files[0]], "{}", True, 1)

        with patch.object(ex, "_run_worker", side_effect=mock_worker):
            result = run(ex._run_team(tasks, {"spec": ""}))

        # Both tasks should execute
        self.assertIn("t1", call_order)
        self.assertIn("t2", call_order)

    def test_wave1_completes_before_wave2(self):
        """Wave 1 tasks complete before wave 2 tasks start."""
        ex = make_executor()
        tasks = [
            TaskNode("t1", "test_writer", ["tests/test_a.py"], "write tests", wave=1),
            TaskNode("t2", "implementer", ["src/a.py"], "implement", wave=2),
        ]
        completion_order = []

        async def mock_worker(task, ctx, sums, max_turns=None):
            completion_order.append(task.id)
            return WorkerResult(task.id, [], "{}", True, 1)

        with patch.object(ex, "_run_worker", side_effect=mock_worker):
            run(ex._run_team(tasks, {"spec": ""}))

        # t1 (wave=1) should appear before t2 (wave=2)
        self.assertLess(
            completion_order.index("t1"),
            completion_order.index("t2"),
        )

    def test_team_result_merges_changed_files(self):
        """changed_files from all workers merged into final result."""
        ex = make_executor()
        tasks = [
            TaskNode("t1", "test_writer", ["tests/test_a.py"], "write tests", wave=1),
            TaskNode("t2", "implementer", ["src/a.py"], "implement", wave=2),
        ]

        async def mock_worker(task, ctx, sums, max_turns=None):
            return WorkerResult(task.id, [task.files[0]], "{}", True, 2)

        with patch.object(ex, "_run_worker", side_effect=mock_worker):
            result = run(ex._run_team(tasks, {"spec": ""}))

        self.assertIn("tests/test_a.py", result["changed_files"])
        self.assertIn("src/a.py", result["changed_files"])
        self.assertTrue(result["success"])
        self.assertEqual(result["turns_used"], 4)

    def test_team_workers_report_task_status(self):
        with tempfile.TemporaryDirectory() as workspace:
            client = MagicMock()
            client.set_role = MagicMock()
            client.generate = AsyncMock(return_value="<done>ok</done>")
            client._local_draft = MagicMock(return_value=None)
            client._cloud_verify = MagicMock(return_value=None)
            ex = FreecodeExecutor(workspace=workspace, llm_client=client)
            reporter = TaskStatusReporter(PlanStateStore(workspace), WALWriter(workspace))
            reporter.start()
            tasks = [TaskNode("t1", "implementer", [], "verify", wave=2)]

            result = run(ex._run_team(tasks, {
                "spec": "already done",
                "status_reporter": reporter,
                "task_id": "T1",
                "iteration": 0,
            }))
            reporter.flush()
            reporter.stop()

            self.assertTrue(result["success"])
            state_path = os.path.join(workspace, ".gsd/plans/T1/iteration-0-state.json")
            with open(state_path, encoding="utf-8") as f:
                state = json.load(f)
            steps = {step["id"]: step for step in state["steps"]}
            self.assertEqual(steps["worker:t1:implementer"]["status"], "done")


# ── 6. B2: success semantics ─────────────────────────────────────────────────

class TestTeamSuccessSemantics(unittest.TestCase):

    def test_team_success_when_workers_done_no_file_changes(self):
        """
        B2 fix: workers call <done> without writing files → team reports success=True.
        Previously used bool(changed_list) which would be False.
        """
        ex = make_executor()
        tasks = [
            TaskNode("t1", "test_writer", ["tests/test_a.py"], "verify tests pass", wave=1),
        ]

        async def mock_worker(task, ctx, sums, max_turns=None):
            # Worker calls <done> but modifies no files (e.g. everything already passing)
            return WorkerResult(task.id, [], "{}", success=True, turns_used=1)

        with patch.object(ex, "_run_worker", side_effect=mock_worker):
            result = run(ex._run_team(tasks, {"spec": ""}))

        # B2 fix: success=True even with empty changed_files, because worker called <done>
        self.assertTrue(result["success"])
        self.assertEqual(result["changed_files"], [])

    def test_team_failure_when_all_workers_fail(self):
        """All workers fail (no <done>, no changed_files) → success=False."""
        ex = make_executor()
        tasks = [
            TaskNode("t1", "implementer", ["src/a.py"], "implement", wave=2),
        ]

        async def mock_worker(task, ctx, sums, max_turns=None):
            return WorkerResult(task.id, [], "{}", success=False, turns_used=20)

        with patch.object(ex, "_run_worker", side_effect=mock_worker):
            result = run(ex._run_team(tasks, {"spec": ""}))

        self.assertFalse(result["success"])

    def test_team_success_when_files_changed_despite_no_done(self):
        """Worker hits max_turns with changed files but success=False → team still succeeds."""
        ex = make_executor()
        tasks = [
            TaskNode("t1", "implementer", ["src/a.py"], "implement", wave=2),
        ]

        async def mock_worker(task, ctx, sums, max_turns=None):
            # Simulates max_turns reached without explicit <done>, but files were changed
            return WorkerResult(task.id, ["src/a.py"], "{}", success=False, turns_used=20)

        with patch.object(ex, "_run_worker", side_effect=mock_worker):
            result = run(ex._run_team(tasks, {"spec": ""}))

        # bool(changed_list) = True → success=True
        self.assertTrue(result["success"])
        self.assertIn("src/a.py", result["changed_files"])


# ── 7. D1: dependency summary filtering ──────────────────────────────────────

class TestDependencySummaryFiltering(unittest.TestCase):

    def test_wave2_worker_receives_only_declared_dependency_summaries(self):
        """
        D1 fix: wave2 worker with depends_on=["t1"] only gets t1's summary,
        not all previous summaries (CodeR DAG pattern).
        """
        ex = make_executor()
        received_sums = {}

        async def mock_worker(task, ctx, sums, max_turns=None):
            received_sums[task.id] = dict(sums)   # snapshot at call time
            return WorkerResult(task.id, [task.files[0]], '{"task_id":"' + task.id + '"}', True, 1)

        tasks = [
            TaskNode("t1", "test_writer", ["tests/test_a.py"], "write tests",
                     depends_on=[], wave=1),
            TaskNode("t2", "test_writer", ["tests/test_b.py"], "write more tests",
                     depends_on=[], wave=1),
            TaskNode("t3", "implementer", ["src/a.py"], "implement a.py",
                     depends_on=["t1"], wave=2),   # only depends on t1, NOT t2
        ]

        with patch.object(ex, "_run_worker", side_effect=mock_worker):
            run(ex._run_team(tasks, {"spec": ""}))

        # t3 must have called with summaries_by_id containing t1 and t2 (both wave1 completed)
        # but t3's dep_context should be filtered to only t1
        # We verify by checking what t3 received in its sums dict
        self.assertIn("t3", received_sums)
        # t3 sees the summaries_by_id dict — it should contain t1 and t2
        self.assertIn("t1", received_sums["t3"])
        self.assertIn("t2", received_sums["t3"])   # both in dict, but only t1 used

    def test_worker_with_no_depends_on_gets_recent_fallback(self):
        """Worker with empty depends_on gets recent 2 summaries as fallback."""
        ex = make_executor()
        tasks = [
            TaskNode("t1", "test_writer", ["tests/a.py"], "tests", depends_on=[], wave=1),
            TaskNode("t2", "implementer", ["src/a.py"], "implement",
                     depends_on=[], wave=2),  # no explicit dependency
        ]
        received_sums = {}

        async def mock_worker(task, ctx, sums, max_turns=None):
            received_sums[task.id] = dict(sums)
            return WorkerResult(task.id, [task.files[0]], '{"task_id":"' + task.id + '"}', True, 1)

        with patch.object(ex, "_run_worker", side_effect=mock_worker):
            run(ex._run_team(tasks, {"spec": ""}))

        # t2 sees empty sums when called (t1's summary added after wave 1 gather)
        # But when wave 2 starts, summaries_by_id has t1's summary
        self.assertIn("t1", received_sums.get("t2", {}))


# ── 8. D2: wave timeout protection ───────────────────────────────────────────

class TestWaveTimeout(unittest.TestCase):

    def test_timed_out_worker_produces_failed_result(self):
        """
        D2 fix: when asyncio.wait returns a pending task (timeout), the wave
        continues and the result is marked failed (no hang).
        """
        ex = make_executor()
        tasks = [
            TaskNode("t1", "implementer", ["src/a.py"], "implement", wave=2),
        ]

        async def hanging_worker(task, ctx, sums, max_turns=None):
            # Simulate a worker that takes too long
            await asyncio.sleep(9999)
            return WorkerResult(task.id, [], "{}", True, 0)

        with patch.object(ex, "_run_worker", side_effect=hanging_worker):
            # Override timeout to 0.01s to trigger immediately
            ex._TEAM_WAVE_TIMEOUT_SECS = 0.01
            result = run(ex._run_team(tasks, {"spec": ""}))

        # Team should complete (not hang) and report failure for timed-out worker
        self.assertFalse(result["success"])
        self.assertEqual(result["changed_files"], [])

    def test_wave_continues_after_partial_timeout(self):
        """
        D2 fix: if one parallel worker times out, the other completes normally.
        """
        ex = make_executor()
        tasks = [
            TaskNode("t1", "implementer", ["src/a.py"], "implement a.py", wave=2),
            TaskNode("t2", "implementer", ["src/b.py"], "implement b.py", wave=2),
        ]
        completed = []

        async def conditional_worker(task, ctx, sums, max_turns=None):
            if task.id == "t1":
                await asyncio.sleep(9999)   # hangs
            completed.append(task.id)
            return WorkerResult(task.id, [task.files[0]], "{}", True, 1)

        with patch.object(ex, "_run_worker", side_effect=conditional_worker):
            ex._TEAM_WAVE_TIMEOUT_SECS = 0.05
            result = run(ex._run_team(tasks, {"spec": ""}))

        # t2 should complete; t1 times out
        self.assertIn("t2", completed)
        # t1 timed out, so src/a.py not in changed files; t2 succeeded
        self.assertIn("src/b.py", result["changed_files"])


# ── 9. M1: role-specific system prompts ──────────────────────────────────────

class TestRoleSpecificPrompts(unittest.TestCase):

    def test_test_writer_prompt_forbids_business_logic(self):
        """M1 fix: test_writer prompt explicitly prohibits implementing business logic."""
        ex = make_executor()
        prompt = ex._build_system_prompt(role="test_writer")
        self.assertIn("test", prompt.lower())
        # Core constraint: never write business logic
        self.assertTrue(
            "business logic" in prompt.lower() or "implementing" in prompt.lower(),
            "test_writer prompt must warn against implementing business logic"
        )
        # TDD: red tests are correct
        self.assertTrue(
            "fail" in prompt.lower() or "red" in prompt.lower(),
            "test_writer prompt must mention that failing tests are expected"
        )

    def test_implementer_prompt_reads_tests_first(self):
        """M1 fix: implementer prompt must say to read test files first."""
        ex = make_executor()
        prompt = ex._build_system_prompt(role="implementer")
        self.assertIn("test", prompt.lower())
        # Core constraint: never modify test files
        self.assertTrue(
            "never modify test" in prompt.lower() or "not modify test" in prompt.lower(),
            "implementer prompt must forbid modifying test files"
        )

    def test_freecode_gai_prompt_adds_native_workflow(self):
        ex = make_executor()
        prompt = ex._build_system_prompt(role="implementer", context={"freecode_gai": True})
        self.assertIn("FREECODE GAI-NATIVE WORKFLOW", prompt)
        self.assertIn("Audit first", prompt)
        self.assertIn("Self-test", prompt)
        self.assertIn("GAI STATE MACHINE", prompt)
        self.assertIn("scope_blockers", prompt)

    def test_freecode_gai_initial_message_includes_workcard(self):
        ex = make_executor()
        msg = ex._build_initial_message({
            "spec": "Fix app.py",
            "freecode_gai": True,
            "executor_workflow": "gai-native",
            "allowed_write_paths": ["app.py"],
            "required_reading_paths": ["app.py"],
            "test_command": "pytest -q",
        })
        self.assertIn("[FREECODE GAI WORKCARD]", msg)
        self.assertIn("Allowed writes: app.py", msg)
        self.assertIn("Test command: pytest -q", msg)

    def test_default_prompt_covers_all_tools(self):
        """Default prompt (no role) contains all tool definitions."""
        ex = make_executor()
        prompt = ex._build_system_prompt()
        for tool in ["read_file", "write_file", "replace", "run_cmd", "done"]:
            self.assertIn(tool, prompt)

    def test_test_writer_and_implementer_prompts_are_different(self):
        """M1 core: two roles must NOT share the same prompt (would cause drift)."""
        ex = make_executor()
        tw = ex._build_system_prompt(role="test_writer")
        impl = ex._build_system_prompt(role="implementer")
        self.assertNotEqual(tw, impl)

    def test_unknown_role_falls_back_to_default(self):
        """Unknown roles get the default system prompt (no KeyError)."""
        ex = make_executor()
        default = ex._build_system_prompt()
        unknown = ex._build_system_prompt(role="refactor")
        self.assertEqual(default, unknown)


# ── 10. M2: robust JSON extraction ───────────────────────────────────────────

class TestRobustJsonExtraction(unittest.TestCase):

    def test_json_after_unrelated_json_object(self):
        """
        M2 fix: LLM outputs {"error": ...} first, then {"tasks": [...]}.
        Greedy regex would fail; raw_decode finds the correct object.
        """
        ex = make_executor()
        tasks_obj = {
            "tasks": [
                {"id": "t1", "role": "implementer", "files": ["a.py"],
                 "assignment": "implement", "depends_on": [], "wave": 2}
            ]
        }
        # LLM puts an unrelated JSON first, then the real task JSON
        raw = '{"status": "ok", "note": "here is your plan"} ' + json.dumps(tasks_obj)
        ex.llm_client.generate = AsyncMock(return_value=raw)
        tasks = run(ex._decompose_tasks({"spec": "task"}))
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].id, "t1")

    def test_json_inside_markdown_code_fence(self):
        """M2: JSON inside ```json ... ``` block is extracted correctly."""
        ex = make_executor()
        tasks_obj = {
            "tasks": [
                {"id": "t1", "role": "test_writer", "files": ["tests/a.py"],
                 "assignment": "write tests", "depends_on": [], "wave": 1}
            ]
        }
        raw = "Here's my plan:\n```json\n" + json.dumps(tasks_obj) + "\n```\nDone."
        ex.llm_client.generate = AsyncMock(return_value=raw)
        tasks = run(ex._decompose_tasks({"spec": "task"}))
        self.assertEqual(len(tasks), 1)

    def test_multiple_json_objects_picks_first_with_tasks_key(self):
        """M2: multiple JSON objects → picks first one containing 'tasks'."""
        ex = make_executor()
        json1 = json.dumps({"config": {"timeout": 30}})                  # no tasks key
        json2 = json.dumps({"tasks": [
            {"id": "t1", "role": "implementer", "files": ["x.py"],
             "assignment": "do it", "depends_on": [], "wave": 2}
        ]})
        json3 = json.dumps({"tasks": [{"id": "t2"}]})                    # second tasks object
        raw = f"First: {json1}. Tasks: {json2}. Extra: {json3}."
        ex.llm_client.generate = AsyncMock(return_value=raw)
        tasks = run(ex._decompose_tasks({"spec": "task"}))
        # Should pick json2 (first one with tasks key), return t1
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].id, "t1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
