import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core.swarm_agency import SwarmSupervisor
from core.swarm_scheduler import FilePartitionScheduler


class TestFilePartitionScheduler(unittest.TestCase):

    def test_non_overlapping_files_share_batch(self):
        items = [
            SimpleNamespace(name="a", files=["a.py"]),
            SimpleNamespace(name="b", files=["b.py"]),
            SimpleNamespace(name="c", files=["c.py"]),
        ]
        batches = FilePartitionScheduler().partition(items, lambda item: item.files)
        self.assertEqual(len(batches), 1)
        self.assertEqual([item.name for item in batches[0]], ["a", "b", "c"])

    def test_overlapping_files_are_serialized(self):
        items = [
            SimpleNamespace(name="a", files=["shared.py"]),
            SimpleNamespace(name="b", files=["other.py"]),
            SimpleNamespace(name="c", files=["shared.py"]),
        ]
        batches = FilePartitionScheduler().partition(items, lambda item: item.files)
        self.assertEqual([[item.name for item in batch] for batch in batches], [["a", "b"], ["c"]])

    def test_unknown_scope_conflicts_with_everything(self):
        items = [
            SimpleNamespace(name="unknown", files=[]),
            SimpleNamespace(name="specific", files=["a.py"]),
            SimpleNamespace(name="unknown2", files=[]),
        ]
        batches = FilePartitionScheduler().partition(items, lambda item: item.files)
        self.assertEqual([[item.name for item in batch] for batch in batches], [["unknown"], ["specific"], ["unknown2"]])


class TestSwarmMergeArtifacts(unittest.TestCase):

    def test_agent_role_slug_is_safe_for_branch_and_path(self):
        slug = SwarmSupervisor._safe_agent_slug("QA/Review Team #1")

        self.assertEqual(slug, "qa-review-team-1")
        self.assertNotIn("/", slug)
        self.assertNotIn(" ", slug)

    def test_apply_wave_changes_writes_single_author_change(self):
        with tempfile.TemporaryDirectory() as workspace:
            supervisor = SwarmSupervisor.__new__(SwarmSupervisor)
            supervisor.workspace_path = workspace
            supervisor.logger = MagicMock()

            result = supervisor._apply_wave_changes([
                {"success": True, "agent_name": "A", "changes": {"a.txt": "new\n"}}
            ])

            self.assertEqual(result, {"applied": 1, "conflicts": []})
            with open(os.path.join(workspace, "a.txt"), encoding="utf-8") as f:
                self.assertEqual(f.read(), "new\n")

    def test_conflicting_swarm_merge_does_not_write_markers_to_workspace(self):
        with tempfile.TemporaryDirectory() as workspace:
            original = os.path.join(workspace, "a.txt")
            with open(original, "w", encoding="utf-8") as f:
                f.write("base\n")

            supervisor = SwarmSupervisor.__new__(SwarmSupervisor)
            supervisor.workspace_path = workspace
            supervisor.logger = MagicMock()

            result = supervisor._apply_wave_changes([
                {"success": True, "agent_name": "A", "changes": {"a.txt": "one\n"}},
                {"success": True, "agent_name": "B", "changes": {"a.txt": "two\n"}},
            ])

            self.assertEqual(result["conflicts"], ["a.txt"])
            with open(original, encoding="utf-8") as f:
                self.assertEqual(f.read(), "base\n")
            artifact = os.path.join(workspace, ".gsd", "conflicts", "a.txt.conflict")
            with open(artifact, encoding="utf-8") as f:
                conflict = f.read()
            self.assertIn("<<<<<<<", conflict)
            self.assertIn("agents: A, B", conflict)


if __name__ == "__main__":
    unittest.main()
