import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from agents.freecode_executor import FreecodeExecutor
from core.mutation_contract import MutationContract
from core.project_profile import ProjectProfile


class TestMutationContract(unittest.TestCase):

    def test_backend_alias_is_normalized(self):
        with tempfile.TemporaryDirectory() as workspace:
            os.makedirs(os.path.join(workspace, "backend", "src", "main", "java"), exist_ok=True)
            profile = ProjectProfile.detect(workspace)
            contract = MutationContract.build(
                spec_text="修改 CustomerRecord 实体",
                target_files=["src/main/java/org/demo/entity/CustomerRecord.java"],
                project_profile=profile,
            )
            self.assertIn("backend/src/main/java/org/demo/entity/CustomerRecord.java", contract.allowed_write_paths)
            self.assertEqual(
                contract.path_aliases.get("src/main/java/org/demo/entity/CustomerRecord.java"),
                "backend/src/main/java/org/demo/entity/CustomerRecord.java",
            )

    def test_high_risk_file_blocked_without_explicit_request(self):
        with tempfile.TemporaryDirectory() as workspace:
            profile = ProjectProfile.detect(workspace)
            contract = MutationContract.build(
                spec_text="修复业务模块接口",
                target_files=["backend/src/main/resources/application.yml"],
                project_profile=profile,
            )
            self.assertFalse(contract.allowed_write_paths)
            self.assertIn("backend/src/main/resources/application.yml", contract.blocked_paths)

    def test_high_risk_file_allowed_if_explicitly_requested(self):
        with tempfile.TemporaryDirectory() as workspace:
            profile = ProjectProfile.detect(workspace)
            contract = MutationContract.build(
                spec_text="请修改 backend/src/main/resources/application.yml 中的数据库配置",
                target_files=["backend/src/main/resources/application.yml"],
                project_profile=profile,
            )
            self.assertIn("backend/src/main/resources/application.yml", contract.allowed_write_paths)


class TestFreecodeWriteScope(unittest.TestCase):

    def make_executor(self, workspace: str) -> FreecodeExecutor:
        client = MagicMock()
        client.set_role = MagicMock()
        return FreecodeExecutor(workspace=workspace, llm_client=client)

    def test_alias_path_resolves_to_canonical_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            canonical = os.path.join(tmp, "backend", "src", "main", "java", "App.java")
            os.makedirs(os.path.dirname(canonical), exist_ok=True)
            ex = self.make_executor(tmp)
            ex._allowed_write_paths = {"backend/src/main/java/App.java"}
            ex._path_aliases = {"src/main/java/App.java": "backend/src/main/java/App.java"}

            result = ex._tool_write_file("src/main/java/App.java", "public class App {}\n")

            self.assertIn("wrote backend/src/main/java/App.java", result)
            self.assertTrue(os.path.exists(canonical))

    def test_write_outside_contract_is_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            ex = self.make_executor(tmp)
            ex._allowed_write_paths = {"backend/src/main/java/App.java"}

            result = ex._tool_write_file("backend/src/main/java/Other.java", "public class Other {}\n")

            self.assertIn("write blocked", result)

    def test_parent_directory_escape_is_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            ex = self.make_executor(tmp)

            result = ex._tool_write_file("../outside.py", "print('x')\n")

            self.assertIn("escapes workspace", result)

    def test_windows_drive_escape_is_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            ex = self.make_executor(tmp)

            result = ex._tool_write_file("C:\\tmp\\outside.py", "print('x')\n")

            self.assertIn("escapes workspace", result)


if __name__ == "__main__":
    unittest.main()
