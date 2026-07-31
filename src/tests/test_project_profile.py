import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core.project_profile import ProjectProfile


def write_file(path: str, content: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


class TestProjectProfile(unittest.TestCase):
    def test_detect_dual_stack_source_roots(self):
        with tempfile.TemporaryDirectory() as workspace:
            write_file(os.path.join(workspace, "backend", "pom.xml"), "<project />\n")
            write_file(os.path.join(workspace, "frontend", "package.json"), '{"dependencies":{"react":"latest"}}')

            profile = ProjectProfile.detect(workspace)

            self.assertEqual(profile.backend_root, "backend")
            self.assertEqual(profile.frontend_root, "frontend")
            self.assertIn("backend/src/main/java", profile.source_roots)
            self.assertIn("backend/src/test/java", profile.source_roots)
            self.assertIn("backend/src/main/resources", profile.source_roots)
            self.assertIn("frontend/src", profile.source_roots)


if __name__ == "__main__":
    unittest.main()
