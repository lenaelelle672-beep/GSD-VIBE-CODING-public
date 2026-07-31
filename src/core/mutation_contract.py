import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Dict, List

from core.project_profile import ProjectProfile


@dataclass
class MutationContract:
    """前置变更契约：统一 Builder 本轮允许写入的边界。"""

    allowed_write_paths: List[str] = field(default_factory=list)
    required_read_paths: List[str] = field(default_factory=list)
    blocked_paths: Dict[str, str] = field(default_factory=dict)
    path_aliases: Dict[str, str] = field(default_factory=dict)
    contract_id: str = ""
    version: int = 1
    created_at: float = field(default_factory=time.time)
    closeout_required_fields: List[str] = field(default_factory=lambda: [
        "evidence", "changed_files", "tests", "residual_risks", "scope_blockers",
    ])

    def __post_init__(self):
        if not self.contract_id:
            self.contract_id = f"contract-{uuid.uuid4().hex[:12]}"

    @classmethod
    def build(
        cls,
        spec_text: str,
        target_files: List[str],
        project_profile: ProjectProfile,
        localization_report: str = "",
    ) -> "MutationContract":
        allowed: List[str] = []
        required_reads: List[str] = []
        blocked: Dict[str, str] = {}
        aliases: Dict[str, str] = {}

        spec_lower = (spec_text or "").lower()
        localization_lower = (localization_report or "").lower()

        for raw_path in target_files:
            canonical = project_profile.normalize_path(raw_path)
            if not canonical or canonical == "核心业务流入口":
                continue

            if cls._is_high_risk(canonical) and not cls._is_explicitly_requested(canonical, spec_lower, localization_lower):
                blocked[canonical] = "高风险配置/基础设施文件，未在 spec 中明确声明，禁止本轮自动改写"
                continue

            if canonical not in allowed:
                allowed.append(canonical)

            full_path = os.path.join(project_profile.workspace_path, canonical)
            if os.path.exists(full_path):
                required_reads.append(canonical)

            for alias in cls._build_aliases(canonical, project_profile):
                aliases[alias] = canonical

        return cls(
            allowed_write_paths=allowed,
            required_read_paths=required_reads,
            blocked_paths=blocked,
            path_aliases=aliases,
        )

    @staticmethod
    def _is_high_risk(path: str) -> bool:
        lowered = path.lower()
        basename = os.path.basename(lowered)
        high_risk_names = {
            "application.yml",
            "application.yaml",
            "application.properties",
            "pom.xml",
            ".env",
            ".env.local",
            "package-lock.json",
            "pnpm-lock.yaml",
            "yarn.lock",
        }
        return basename in high_risk_names

    @staticmethod
    def _is_explicitly_requested(path: str, spec_lower: str, localization_lower: str) -> bool:
        lowered = path.lower()
        basename = os.path.basename(lowered)
        return lowered in spec_lower or basename in spec_lower or lowered in localization_lower or basename in localization_lower

    @staticmethod
    def _build_aliases(canonical: str, project_profile: ProjectProfile) -> List[str]:
        aliases = []
        if project_profile.backend_root and project_profile.backend_root != ".":
            prefix = f"{project_profile.backend_root}/"
            if canonical.startswith(prefix):
                aliases.append(canonical[len(prefix):])
        if project_profile.frontend_root and project_profile.frontend_root != ".":
            prefix = f"{project_profile.frontend_root}/"
            if canonical.startswith(prefix):
                aliases.append(canonical[len(prefix):])
        return aliases

    def has_writable_targets(self) -> bool:
        return bool(self.allowed_write_paths)

    def to_snapshot(self) -> Dict[str, object]:
        return {
            "contract_id": self.contract_id,
            "version": self.version,
            "created_at": self.created_at,
            "allowed_write_paths": list(self.allowed_write_paths),
            "required_read_paths": list(self.required_read_paths),
            "blocked_paths": dict(self.blocked_paths),
            "path_aliases": dict(self.path_aliases),
            "closeout_required_fields": list(self.closeout_required_fields),
        }

    def render_for_prompt(self) -> str:
        lines = [f"[Mutation Contract] id={self.contract_id} version={self.version}"]
        if self.allowed_write_paths:
            lines.append("允许写入文件:")
            lines.extend(f"- {p}" for p in self.allowed_write_paths)
        if self.required_read_paths:
            lines.append("修改前必须先 read_file 的已有文件:")
            lines.extend(f"- {p}" for p in self.required_read_paths)
        if self.blocked_paths:
            lines.append("禁止自动改写文件:")
            lines.extend(f"- {p}: {reason}" for p, reason in self.blocked_paths.items())
        if self.path_aliases:
            lines.append("路径别名（如果模型输出左侧路径，系统会归一到右侧）:")
            lines.extend(f"- {src} -> {dst}" for src, dst in self.path_aliases.items())
        return "\n".join(lines)
