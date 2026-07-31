import json
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from core.execution_policy import ExecutionPolicy, ExecutionPolicyEngine
from core.gate_engine import GateEngine, WorkspaceGate
from core.mutation_contract import MutationContract
from core.project_profile import ProjectProfile


@dataclass
class BuilderPlan:
    """Builder 阶段执行前的控制平面产物。"""

    ok: bool
    spec: str
    safe_context: str = ""
    graph_view: str = ""
    workspace_tree: str = ""
    mutation_contract: Optional[MutationContract] = None
    execution_policy: Optional[ExecutionPolicy] = None
    workspace_gate: Optional[WorkspaceGate] = None
    file_contents: Dict[str, str] = field(default_factory=dict)
    target_files: List[str] = field(default_factory=list)
    error: str = ""


class BuilderPlanRunner:
    """Builder 控制平面：定位目标、生成变更契约、决定执行策略。"""

    def __init__(
        self,
        workspace_path: str,
        project_profile: ProjectProfile,
        execution_policy_engine: Optional[ExecutionPolicyEngine] = None,
        gate_engine: Optional[GateEngine] = None,
        logger: Optional[logging.Logger] = None,
    ):
        self.workspace_path = workspace_path
        self.project_profile = project_profile
        self.execution_policy_engine = execution_policy_engine or ExecutionPolicyEngine()
        self.gate_engine = gate_engine or GateEngine()
        self.logger = logger or logging.getLogger("GSD-BuilderPlanRunner")

    async def prepare(
        self,
        spec: str,
        extra_context: str,
        llm_client,
        context_optimizer,
        graph_view: str = "",
    ) -> BuilderPlan:
        if hasattr(llm_client, "set_role"):
            llm_client.set_role("context_optimizer")
        safe_context = await context_optimizer.optimize_context_if_needed(
            llm_client,
            extra_context or "No extra context.",
            graph_info=graph_view,
        )
        if hasattr(llm_client, "set_role"):
            llm_client.set_role("builder")

        workspace_tree = self.list_workspace_files()
        target_files = await self._extract_target_files_with_llm(llm_client, spec, workspace_tree)
        target_files = self.normalize_target_files(target_files)
        if not target_files:
            target_files = self.extract_file_candidates_from_text(safe_context)
        if not target_files:
            target_files = self.extract_file_candidates_from_text(spec)
        if not target_files:
            return BuilderPlan(ok=False, spec=spec, safe_context=safe_context, graph_view=graph_view,
                               workspace_tree=workspace_tree, error="Builder 未能锁定目标文件")

        mutation_contract = MutationContract.build(
            spec_text=spec,
            target_files=target_files,
            project_profile=self.project_profile,
            localization_report=safe_context,
        )
        if not mutation_contract.has_writable_targets():
            return BuilderPlan(
                ok=False,
                spec=spec,
                safe_context=safe_context,
                graph_view=graph_view,
                workspace_tree=workspace_tree,
                mutation_contract=mutation_contract,
                target_files=target_files,
                error=mutation_contract.render_for_prompt(),
            )

        workspace_gate = self.gate_engine.inspect_workspace(self.workspace_path)
        execution_policy = self.execution_policy_engine.decide(
            mutation_contract=mutation_contract,
            project_profile=self.project_profile,
            workspace_dirty=workspace_gate.dirty,
        )
        file_contents = self.load_file_contents(
            mutation_contract.required_read_paths or mutation_contract.allowed_write_paths
        )

        return BuilderPlan(
            ok=True,
            spec=spec,
            safe_context=safe_context,
            graph_view=graph_view,
            workspace_tree=workspace_tree,
            mutation_contract=mutation_contract,
            execution_policy=execution_policy,
            workspace_gate=workspace_gate,
            file_contents=file_contents,
            target_files=target_files,
        )

    async def _extract_target_files_with_llm(self, llm_client, spec: str, workspace_tree: str) -> List[str]:
        plan_prompt = (
            "系统指令: 请提取 SPEC 中涉及到必须要修改/新增的相对文件路径，并触发相关工具进行提交。\n\n"
            f"SPEC:\n{spec}\n\nWORKSPACE MAP:\n{workspace_tree}"
        )
        tools = [{
            "type": "function",
            "function": {
                "name": "submit_target_files",
                "description": "提交将受项目代码改动影响的文件清单。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "files": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "受影响且需排队的源码路径",
                        }
                    },
                    "required": ["files"],
                },
            },
        }]
        try:
            plan_res = await llm_client.generate(
                prompt=plan_prompt,
                enable_reasoning=False,
                tools=tools,
                tool_choice={"type": "function", "function": {"name": "submit_target_files"}},
            )
            if not plan_res:
                return []
            target_data = json.loads(plan_res)
            return target_data.get("files", [])
        except (json.JSONDecodeError, TypeError) as exc:
            self.logger.warning(f"⚠️ 工具提取器反序列化崩塌回退！: {exc}")
            return []

    def normalize_builder_path(self, file_path: str, fallback: str = "") -> str:
        candidate = file_path or fallback
        if not candidate or candidate == "核心业务流入口":
            return candidate
        normalized = self.project_profile.normalize_path(candidate)
        if normalized != candidate:
            self.logger.info(f"📍 [路径归一] {candidate} -> {normalized}")
        return normalized

    def normalize_target_files(self, target_files: List[str]) -> List[str]:
        normalized = []
        seen = set()
        for item in target_files:
            path = self.normalize_builder_path(item)
            if not path or path in seen:
                continue
            seen.add(path)
            normalized.append(path)
        return normalized

    def extract_file_candidates_from_text(self, text: str, limit: int = 12) -> List[str]:
        if not text:
            return []
        pattern = r'([\w./-]+\.(?:java|xml|yml|yaml|properties|py|ts|tsx|js|jsx|json|md|go|rs))'
        raw = re.findall(pattern, text)
        return self.normalize_target_files(raw)[:limit]

    def get_test_command(self) -> str:
        if self.project_profile.backend_language == "java":
            if self.project_profile.backend_root and self.project_profile.backend_root != ".":
                return f"cd {self.project_profile.backend_root} && mvn test -q -DskipTests=false 2>&1 | tail -30"
            return "mvn test -q -DskipTests=false 2>&1 | tail -30"
        if self.project_profile.frontend_language in {"react", "vue", "typescript", "javascript"}:
            if self.project_profile.frontend_root and self.project_profile.frontend_root != ".":
                return f"cd {self.project_profile.frontend_root} && npm test -- --watchAll=false 2>&1 | tail -30"
            return "npm test -- --watchAll=false 2>&1 | tail -30"
        return "python3.11 -m pytest tests/ -v 2>&1 | tail -30"

    def load_file_contents(self, paths: List[str], limit: int = 8) -> Dict[str, str]:
        loaded = {}
        for rel_path in paths[:limit]:
            full_path = os.path.join(self.workspace_path, rel_path)
            if not os.path.isfile(full_path):
                continue
            try:
                with open(full_path, "r", encoding="utf-8", errors="ignore") as f:
                    loaded[rel_path] = f.read()
            except Exception:
                continue
        return loaded

    def list_workspace_files(self) -> str:
        files = []
        skipped_dirs = {"__pycache__", ".git", ".venv", "node_modules", ".lancedb", "graphify-out"}
        for root, dirs, filenames in os.walk(self.workspace_path):
            dirs[:] = [d for d in dirs if d not in skipped_dirs]
            for filename in filenames:
                if filename.endswith((".py", ".js", ".html", ".css", ".java", ".go", ".rs", ".ts")):
                    rel = os.path.relpath(os.path.join(root, filename), self.workspace_path)
                    files.append(rel)
        return "\n".join(files) if files else "(empty workspace)"
