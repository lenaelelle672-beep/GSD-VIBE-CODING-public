from dataclasses import dataclass, field
from typing import Dict, List

from core.mutation_contract import MutationContract
from core.project_profile import ProjectProfile


@dataclass
class ExecutionPolicy:
    """控制平面给执行平面的显式并发策略。"""

    mode: str  # force_solo | auto | force_team
    reason: str
    signals: Dict[str, object] = field(default_factory=dict)


class ExecutionPolicyEngine:
    """决定任务走单核还是 Freecode Team Mode。"""

    _FOUNDATIONAL_MARKERS = (
        "/dto/", "/entity/", "/config/", "/common/",
    )
    _RISK_BASENAMES = {
        "application.yml", "application.yaml", "application.properties", "pom.xml",
        ".env", ".env.local", "package-lock.json", "pnpm-lock.yaml", "yarn.lock",
    }

    def decide(
        self,
        mutation_contract: MutationContract,
        project_profile: ProjectProfile,
        workspace_dirty: bool = False,
    ) -> ExecutionPolicy:
        paths = mutation_contract.allowed_write_paths
        file_count = len(paths)
        foundational = [p for p in paths if self._is_foundational_file(p)]
        risk_files = [p for p in paths if self._is_risk_file(p)]
        test_files = [p for p in paths if self._is_test_file(p)]
        groups = self._count_parallel_groups(paths, project_profile)

        signals = {
            "file_count": file_count,
            "foundational_count": len(foundational),
            "risk_count": len(risk_files),
            "test_count": len(test_files),
            "parallel_groups": groups,
            "workspace_dirty": workspace_dirty,
        }

        if workspace_dirty:
            return ExecutionPolicy(
                mode="force_solo",
                reason="工作区已存在未隔离改动，强制单核以降低误伤风险",
                signals=signals,
            )

        if mutation_contract.blocked_paths or risk_files:
            return ExecutionPolicy(
                mode="force_solo",
                reason="本轮涉及高风险配置或策略受限文件，强制单核执行",
                signals=signals,
            )

        if foundational:
            return ExecutionPolicy(
                mode="force_solo",
                reason="本轮包含 DTO/Entity/Service 等基础共享文件，优先单核收敛",
                signals=signals,
            )

        if file_count <= 2:
            return ExecutionPolicy(
                mode="force_solo",
                reason="目标文件过少，蜂群拆分收益低于协调成本",
                signals=signals,
            )

        if file_count >= 6 and groups >= 3 and test_files:
            return ExecutionPolicy(
                mode="force_team",
                reason="文件数量多且边界清晰，适合直接启用 Freecode Team Mode",
                signals=signals,
            )

        if file_count >= 4 and groups >= 2:
            return ExecutionPolicy(
                mode="auto",
                reason="存在可并行子域，允许 FreecodeExecutor 依据复杂度自动升级团队模式",
                signals=signals,
            )

        return ExecutionPolicy(
            mode="force_solo",
            reason="暂未满足稳定并发条件，默认单核执行",
            signals=signals,
        )

    def _is_foundational_file(self, path: str) -> bool:
        lowered = f"/{path.lower().lstrip('/')}"
        if any(marker in lowered for marker in self._FOUNDATIONAL_MARKERS):
            return True
        return "/service/" in lowered and "/service/impl/" not in lowered

    def _is_risk_file(self, path: str) -> bool:
        return path.lower().split("/")[-1] in self._RISK_BASENAMES

    def _is_test_file(self, path: str) -> bool:
        lowered = path.lower()
        return "/test/" in lowered or lowered.endswith("test.java") or "/tests/" in lowered

    def _count_parallel_groups(self, paths: List[str], project_profile: ProjectProfile) -> int:
        groups = set()
        for path in paths:
            normalized = path.replace("\\", "/").lower()
            if project_profile.backend_root and normalized.startswith(f"{project_profile.backend_root.lower()}/"):
                normalized = normalized[len(project_profile.backend_root) + 1:]
            if project_profile.frontend_root and normalized.startswith(f"{project_profile.frontend_root.lower()}/"):
                normalized = normalized[len(project_profile.frontend_root) + 1:]

            if "/controller/" in normalized:
                groups.add("controller")
            elif "/service/impl/" in normalized:
                groups.add("service_impl")
            elif "/service/" in normalized:
                groups.add("service")
            elif "/mapper/" in normalized:
                groups.add("mapper")
            elif "/test/" in normalized or "/tests/" in normalized:
                groups.add("test")
            else:
                groups.add(normalized.split("/")[0] if "/" in normalized else normalized)
        return len(groups)
