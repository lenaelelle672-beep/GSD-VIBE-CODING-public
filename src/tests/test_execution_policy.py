import asyncio
import os
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from agents.freecode_executor import FreecodeExecutor, TaskNode
from core.execution_policy import ExecutionPolicyEngine
from core.mutation_contract import MutationContract
from core.project_profile import ProjectProfile


def run(coro):
    return asyncio.run(coro)


def make_executor() -> FreecodeExecutor:
    client = MagicMock()
    client.set_role = MagicMock()
    client.generate = AsyncMock(return_value="<done>ok</done>")
    client._local_draft = MagicMock(return_value=None)
    client._cloud_verify = MagicMock(return_value=None)
    return FreecodeExecutor(workspace="/tmp/test_ws", llm_client=client)


class TestExecutionPolicyEngine(unittest.TestCase):

    def setUp(self):
        self.engine = ExecutionPolicyEngine()
        self.profile = ProjectProfile(
            workspace_path="/tmp/test_ws",
            backend_root="backend",
            backend_language="java",
            frontend_root=None,
            frontend_language="unknown",
            test_framework="mvn",
            source_roots=["backend/src/main/java"],
        )

    def test_force_solo_when_workspace_dirty(self):
        contract = MutationContract(allowed_write_paths=["backend/src/main/java/org/demo/controller/A.java"])
        policy = self.engine.decide(contract, self.profile, workspace_dirty=True)
        self.assertEqual(policy.mode, "force_solo")
        self.assertIn("工作区", policy.reason)

    def test_force_solo_for_foundational_files(self):
        contract = MutationContract(allowed_write_paths=[
            "backend/src/main/java/org/demo/dto/OrderDTO.java",
            "backend/src/main/java/org/demo/controller/OrderController.java",
        ])
        policy = self.engine.decide(contract, self.profile, workspace_dirty=False)
        self.assertEqual(policy.mode, "force_solo")
        self.assertIn("DTO", policy.reason)

    def test_force_team_for_parallelizable_targets(self):
        contract = MutationContract(allowed_write_paths=[
            "backend/src/main/java/org/demo/controller/BillingController.java",
            "backend/src/main/java/org/demo/service/impl/BillingServiceImpl.java",
            "backend/src/main/java/org/demo/mapper/BillingMapper.java",
            "backend/src/test/java/org/demo/controller/BillingControllerTest.java",
            "backend/src/main/java/org/demo/controller/NotificationController.java",
            "backend/src/test/java/org/demo/controller/NotificationControllerTest.java",
        ])
        policy = self.engine.decide(contract, self.profile, workspace_dirty=False)
        self.assertEqual(policy.mode, "force_team")


class TestFreecodeExecutorPolicyOverride(unittest.TestCase):

    def test_force_solo_skips_team_routing(self):
        ex = make_executor()
        with patch.object(ex, "_assess_complexity", return_value=(True, {"score": 99})) as assess, \
             patch.object(ex, "_decompose_tasks", new=AsyncMock(return_value=[])) as decompose:
            result = run(ex.run({"spec": "task", "team_mode": "force_solo"}, max_turns=1))
        assess.assert_not_called()
        decompose.assert_not_called()
        self.assertTrue(result["success"])

    def test_force_team_uses_team_runner(self):
        ex = make_executor()
        tasks = [
            TaskNode(id="t1", role="implementer", files=["a.py"], assignment="A", wave=1),
            TaskNode(id="t2", role="implementer", files=["b.py"], assignment="B", wave=2),
        ]
        with patch.object(ex, "_decompose_tasks", new=AsyncMock(return_value=tasks)) as decompose, \
             patch.object(ex, "_run_team", new=AsyncMock(return_value={
                 "changed_files": ["a.py", "b.py"],
                 "summary": "team",
                 "turns_used": 3,
                 "success": True,
             })) as run_team:
            result = run(ex.run({"spec": "task", "team_mode": "force_team"}, max_turns=2))
        decompose.assert_awaited_once()
        run_team.assert_awaited_once()
        self.assertEqual(result["summary"], "team")


if __name__ == "__main__":
    unittest.main()
