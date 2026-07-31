import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core.plan_state import PlanStateStore
from core.task_status_reporter import TaskStatusReporter
from audit.trace import get_audit_context, get_trace_id, record_audit_event, reset_audit_context, start_audit_context
from wal.wal_writer import WALWriter


class TestTaskStatusReporter(unittest.TestCase):

    def test_background_thread_persists_step_events(self):
        with tempfile.TemporaryDirectory() as workspace:
            reporter = TaskStatusReporter(PlanStateStore(workspace), WALWriter(workspace))
            reporter.start()
            reporter.step_started("T1", 0, "planner")
            reporter.step_done("T1", 0, "planner", artifact="spec.md")
            reporter.step_failed("T1", 0, "builder", reason="compile failed")
            reporter.flush()
            reporter.stop()

            state_path = os.path.join(workspace, ".gsd/plans/T1/iteration-0-state.json")
            with open(state_path, encoding="utf-8") as f:
                state = json.load(f)
            steps = {step["id"]: step for step in state["steps"]}
            self.assertEqual(steps["planner"]["status"], "done")
            self.assertEqual(steps["planner"]["artifact"], "spec.md")
            self.assertEqual(steps["builder"]["status"], "failed")

            wal_path = os.path.join(workspace, ".gsd/wal.jsonl")
            with open(wal_path, encoding="utf-8") as f:
                entries = [json.loads(line) for line in f if line.strip()]
            self.assertEqual([e["type"] for e in entries], ["step_started", "step_done", "step_failed"])
            self.assertEqual([e["seq"] for e in entries], [1, 2, 3])

    def test_falls_back_to_sync_after_stop(self):
        with tempfile.TemporaryDirectory() as workspace:
            reporter = TaskStatusReporter(PlanStateStore(workspace), WALWriter(workspace))
            reporter.start()
            reporter.stop()
            reporter.step_done("T1", 0, "planner")

            state_path = os.path.join(workspace, ".gsd/plans/T1/iteration-0-state.json")
            with open(state_path, encoding="utf-8") as f:
                state = json.load(f)
            self.assertEqual(state["steps"][0]["status"], "done")

    def test_trace_and_audit_context_reset(self):
        start_audit_context("trace-1", task_id="T1", contract_id="contract-1")
        record_audit_event("read", {"path": "app.py"})

        self.assertEqual(get_trace_id(), "trace-1")
        self.assertEqual(get_audit_context()["reads"][0]["path"], "app.py")

        reset_audit_context()

        self.assertEqual(get_trace_id(), "")
        self.assertEqual(get_audit_context(), {})


if __name__ == "__main__":
    unittest.main()
