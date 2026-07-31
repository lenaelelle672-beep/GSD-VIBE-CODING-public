import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from agents.localizer import GsdLocalizer


def write_file(path: str, content: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


class TestGsdLocalizer(unittest.TestCase):
    def test_scan_workspace_files_excludes_generated_noise(self):
        with tempfile.TemporaryDirectory() as workspace:
            write_file(os.path.join(workspace, "package.json"), '{"dependencies":{"react":"latest"}}')
            write_file(os.path.join(workspace, "src", "App.tsx"), "export function App() { return null }\n")
            write_file(os.path.join(workspace, "vite.config.ts"), "export default {}\n")
            write_file(os.path.join(workspace, "coverage", "lcov-report", "App.tsx"), "generated\n")
            write_file(os.path.join(workspace, ".gsd", "generated_specs", "task.ts"), "generated\n")
            write_file(os.path.join(workspace, "node_modules", "pkg", "index.js"), "generated\n")

            inventory = GsdLocalizer(workspace).scan_workspace_files()
            paths = {item["path"].replace(os.sep, "/") for item in inventory}

            self.assertEqual(paths, {"src/App.tsx", "vite.config.ts"})

    def test_scan_workspace_files_keeps_backend_and_frontend_source_roots(self):
        with tempfile.TemporaryDirectory() as workspace:
            write_file(os.path.join(workspace, "backend", "pom.xml"), "<project />\n")
            write_file(os.path.join(workspace, "backend", "src", "main", "java", "App.java"), "class App {}\n")
            write_file(os.path.join(workspace, "frontend", "package.json"), '{"dependencies":{"react":"latest"}}')
            write_file(os.path.join(workspace, "frontend", "src", "App.tsx"), "export function App() { return null }\n")
            write_file(os.path.join(workspace, "scripts", "tool.py"), "print('noise')\n")
            write_file(os.path.join(workspace, "frontend", "coverage", "App.tsx"), "generated\n")

            inventory = GsdLocalizer(workspace).scan_workspace_files()
            paths = {item["path"].replace(os.sep, "/") for item in inventory}

            self.assertEqual(paths, {"backend/src/main/java/App.java", "frontend/src/App.tsx"})


if __name__ == "__main__":
    unittest.main()
