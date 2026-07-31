import json
import os
import sys
import tempfile
import unittest


ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "src"))

from core.e2e_skeleton import run_e2e_skeleton


class E2ESkeletonTest(unittest.TestCase):
    def test_runs_directive_to_success_result_in_sandbox(self):
        with tempfile.TemporaryDirectory() as workspace:
            result = run_e2e_skeleton("实现第一版的完整链路骨架", workspace)

            self.assertTrue(result.success)
            self.assertTrue(result.artifacts.spec_path.endswith(".gsd/e2e_skeleton/spec.md"))
            self.assertTrue(os.path.exists(result.artifacts.spec_path))
            self.assertTrue(os.path.exists(result.artifacts.report_path))
            self.assertTrue(os.path.exists(result.artifacts.target_path))

            with open(result.artifacts.spec_path, encoding="utf-8") as spec_file:
                self.assertIn("GSD E2E Skeleton Spec", spec_file.read())

            with open(result.artifacts.report_path, encoding="utf-8") as report_file:
                report = json.load(report_file)
            self.assertTrue(report["success"])
            self.assertEqual(report["plan"]["target_path"], "sandbox_output.txt")

            sandbox_root = os.path.realpath(workspace)
            target_path = os.path.realpath(result.artifacts.target_path)
            self.assertEqual(os.path.commonpath([sandbox_root, target_path]), sandbox_root)

    def test_rejects_artifact_directory_outside_workspace(self):
        with tempfile.TemporaryDirectory() as workspace:
            outside_dir = tempfile.mkdtemp()
            self.addCleanup(lambda: os.path.isdir(outside_dir) and os.rmdir(outside_dir))

            with self.assertRaises(ValueError):
                run_e2e_skeleton(
                    "实现第一版的完整链路骨架",
                    workspace,
                    artifact_dir=outside_dir,
                )


if __name__ == "__main__":
    unittest.main()
