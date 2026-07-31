"""Deterministic E2E skeleton for the Python GSD core.

This module intentionally avoids network, LLMs, and real project mutation.  It
provides a tiny directive -> spec/plan -> execute -> artifact/report -> result
path that tests can run inside a temporary workspace.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional


@dataclass(frozen=True)
class E2ESkeletonPlan:
    """Minimal deterministic plan produced from a directive."""

    directive: str
    spec: str
    target_path: str = "sandbox_output.txt"
    content: str = "GSD E2E skeleton executed.\n"


@dataclass(frozen=True)
class E2ESkeletonArtifacts:
    """Files written by the skeleton path."""

    artifact_dir: str
    spec_path: str
    report_path: str
    target_path: str


@dataclass(frozen=True)
class E2ESkeletonResult:
    """Final success/failure result for the skeleton path."""

    success: bool
    directive: str
    plan: E2ESkeletonPlan
    artifacts: E2ESkeletonArtifacts
    message: str = ""


class E2ESkeletonRunner:
    """Safe, deterministic runner for a minimal GSD E2E flow."""

    def __init__(self, workspace_path: str, artifact_dir: Optional[str] = None):
        self.workspace_path = Path(workspace_path).resolve()
        self.artifact_dir = (
            Path(artifact_dir).resolve()
            if artifact_dir
            else self.workspace_path / ".gsd" / "e2e_skeleton"
        )
        self._ensure_inside_workspace(self.artifact_dir)

    def run(self, directive: str) -> E2ESkeletonResult:
        plan = self._plan(directive)
        self.artifact_dir.mkdir(parents=True, exist_ok=True)

        spec_path = self.artifact_dir / "spec.md"
        spec_path.write_text(plan.spec, encoding="utf-8")

        target_path = self._execute(plan)
        report_path = self._write_report(plan, spec_path, target_path)

        artifacts = E2ESkeletonArtifacts(
            artifact_dir=str(self.artifact_dir),
            spec_path=str(spec_path),
            report_path=str(report_path),
            target_path=str(target_path),
        )
        return E2ESkeletonResult(
            success=True,
            directive=directive,
            plan=plan,
            artifacts=artifacts,
            message="E2E skeleton completed successfully.",
        )

    def _plan(self, directive: str) -> E2ESkeletonPlan:
        clean_directive = (directive or "").strip()
        spec = "\n".join(
            [
                "# GSD E2E Skeleton Spec",
                "",
                f"Directive: {clean_directive}",
                "",
                "Plan:",
                "1. Write this deterministic spec artifact.",
                "2. Execute the explicitly targeted sandbox file mutation.",
                "3. Write a JSON report and return success.",
                "",
            ]
        )
        return E2ESkeletonPlan(directive=clean_directive, spec=spec)

    def _execute(self, plan: E2ESkeletonPlan) -> Path:
        if not plan.target_path:
            raise ValueError("E2E skeleton plan has no explicit target_path")
        target_path = (self.workspace_path / plan.target_path).resolve()
        self._ensure_inside_workspace(target_path)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_text(plan.content, encoding="utf-8")
        return target_path

    def _write_report(self, plan: E2ESkeletonPlan, spec_path: Path, target_path: Path) -> Path:
        report_path = self.artifact_dir / "report.json"
        report = {
            "success": True,
            "directive": plan.directive,
            "plan": asdict(plan),
            "artifacts": {
                "spec_path": str(spec_path),
                "target_path": str(target_path),
            },
        }
        report_path.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
        return report_path

    def _ensure_inside_workspace(self, path: Path) -> None:
        common_path = os.path.commonpath([str(self.workspace_path), str(path)])
        if common_path != str(self.workspace_path):
            raise ValueError(f"Refusing to write outside workspace: {path}")


def run_e2e_skeleton(
    directive: str,
    workspace_path: str,
    artifact_dir: Optional[str] = None,
) -> E2ESkeletonResult:
    """Run the deterministic E2E skeleton in a provided sandbox workspace."""

    return E2ESkeletonRunner(workspace_path=workspace_path, artifact_dir=artifact_dir).run(directive)
