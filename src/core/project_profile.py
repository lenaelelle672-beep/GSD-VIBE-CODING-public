import json
import os
from dataclasses import dataclass, field
from typing import List, Optional


@dataclass
class ProjectProfile:
    """统一项目画像，避免各 Agent 各自猜测工作区结构。"""

    workspace_path: str
    backend_root: Optional[str] = None
    backend_language: str = "unknown"
    frontend_root: Optional[str] = None
    frontend_language: str = "unknown"
    test_framework: str = "pytest"
    source_roots: List[str] = field(default_factory=list)

    @classmethod
    def detect(cls, workspace_path: str) -> "ProjectProfile":
        backend_root = None
        backend_language = "unknown"
        frontend_root = None
        frontend_language = "unknown"
        test_framework = "pytest"
        source_roots: List[str] = []

        if os.path.exists(os.path.join(workspace_path, "backend", "pom.xml")):
            backend_root = "backend"
            backend_language = "java"
            test_framework = "mvn"
        elif os.path.exists(os.path.join(workspace_path, "pom.xml")):
            backend_root = "."
            backend_language = "java"
            test_framework = "mvn"
        elif os.path.exists(os.path.join(workspace_path, "backend", "build.gradle")):
            backend_root = "backend"
            backend_language = "java"
            test_framework = "mvn"
        elif os.path.exists(os.path.join(workspace_path, "build.gradle")):
            backend_root = "."
            backend_language = "java"
            test_framework = "mvn"
        elif os.path.exists(os.path.join(workspace_path, "backend", "src", "main", "java")):
            backend_root = "backend"
            backend_language = "java"
            test_framework = "mvn"
        elif os.path.exists(os.path.join(workspace_path, "src", "main", "java")):
            backend_root = "."
            backend_language = "java"
            test_framework = "mvn"

        frontend_candidate = None
        if os.path.exists(os.path.join(workspace_path, "frontend", "package.json")):
            frontend_candidate = "frontend"
        elif os.path.exists(os.path.join(workspace_path, "package.json")):
            frontend_candidate = "."

        if frontend_candidate is not None:
            frontend_root = frontend_candidate
            frontend_language = cls._detect_frontend_language(
                os.path.join(workspace_path, frontend_candidate, "package.json")
                if frontend_candidate != "."
                else os.path.join(workspace_path, "package.json")
            )
            if test_framework == "pytest":
                test_framework = "npm"

        if backend_language == "java":
            prefix = "" if backend_root in (None, ".") else backend_root + "/"
            source_roots.extend([
                f"{prefix}src/main/java",
                f"{prefix}src/test/java",
                f"{prefix}src/main/resources",
            ])

        if frontend_root is not None:
            prefix = "" if frontend_root == "." else frontend_root + "/"
            source_roots.append(f"{prefix}src")

        return cls(
            workspace_path=workspace_path,
            backend_root=backend_root,
            backend_language=backend_language,
            frontend_root=frontend_root,
            frontend_language=frontend_language,
            test_framework=test_framework,
            source_roots=source_roots,
        )

    @staticmethod
    def _detect_frontend_language(package_path: str) -> str:
        try:
            with open(package_path, "r", encoding="utf-8") as f:
                pkg = json.load(f)
        except Exception:
            return "javascript"

        deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
        if "vue" in deps or "nuxt" in deps:
            return "vue"
        if "react" in deps or "next" in deps:
            return "react"
        if "typescript" in deps or "@types/node" in deps:
            return "typescript"
        return "javascript"

    def as_language_dict(self) -> dict:
        return {
            "backend": self.backend_language,
            "frontend": self.frontend_language,
        }

    def normalize_path(self, rel_path: str) -> str:
        if not rel_path:
            return rel_path

        path = rel_path.replace("\\", "/")
        while path.startswith("./"):
            path = path[2:]
        if path.startswith("../"):
            return path

        full_path = os.path.join(self.workspace_path, path)
        if os.path.exists(full_path):
            return path

        if self.backend_root and self.backend_root != "." and not path.startswith(f"{self.backend_root}/"):
            backend_candidate = f"{self.backend_root}/{path}"
            if os.path.exists(os.path.join(self.workspace_path, backend_candidate)):
                return backend_candidate
            if self.backend_language == "java" and (
                path.startswith("src/") or path.endswith(".java") or path.endswith(".xml")
            ):
                return backend_candidate

        if self.frontend_root and self.frontend_root != "." and not path.startswith(f"{self.frontend_root}/"):
            frontend_candidate = f"{self.frontend_root}/{path}"
            if os.path.exists(os.path.join(self.workspace_path, frontend_candidate)):
                return frontend_candidate

        return path

    def build_path_rules(self) -> str:
        rules = []
        if self.backend_language == "java":
            if self.backend_root and self.backend_root != ".":
                rules.append(
                    f"- Java 后端文件必须使用以 `{self.backend_root}/` 开头的仓库相对路径；"
                    f"禁止把 `{self.backend_root}/src/...` 误写成根目录下的 `src/...`。"
                )
            rules.append("- 现有 Java 文件优先做定点修改，不要整文件盲写覆盖。")
        if self.frontend_root and self.frontend_root != ".":
            rules.append(
                f"- 前端文件应优先放在 `{self.frontend_root}/` 下，避免误写到仓库根目录。"
            )
        return "\n".join(rules)
