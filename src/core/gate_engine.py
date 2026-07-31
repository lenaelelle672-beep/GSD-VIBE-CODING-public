import os
import subprocess
from dataclasses import dataclass, field
from typing import Dict


@dataclass
class WorkspaceGate:
    """工作区入口 gate 的判定结果。"""

    dirty: bool
    reason: str
    signals: Dict[str, object] = field(default_factory=dict)


class GateEngine:
    """控制平面 gate：负责执行前的工作区安全判定。"""

    def inspect_workspace(self, workspace_path: str, respect_worker_mode: bool = True) -> WorkspaceGate:
        if respect_worker_mode and os.environ.get("GSD_WORKER_MODE"):
            return WorkspaceGate(
                dirty=False,
                reason="GSD_WORKER_MODE 已启用，跳过主进程工作区 dirty gate",
                signals={"worker_mode": True, "status_lines": 0},
            )

        try:
            status_result = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=workspace_path,
                capture_output=True,
                text=True,
                timeout=5,
            )
            lines = [line for line in status_result.stdout.splitlines() if line.strip()]
            if lines:
                return WorkspaceGate(
                    dirty=True,
                    reason="工作区存在未隔离改动",
                    signals={"worker_mode": False, "status_lines": len(lines)},
                )
            return WorkspaceGate(
                dirty=False,
                reason="工作区干净",
                signals={"worker_mode": False, "status_lines": 0},
            )
        except Exception as exc:
            return WorkspaceGate(
                dirty=False,
                reason=f"工作区 dirty gate 检查失败，按干净处理: {exc}",
                signals={"worker_mode": False, "status_lines": 0, "gate_error": type(exc).__name__},
            )
