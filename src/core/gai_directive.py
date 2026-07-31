import os
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List

from audit.trace import get_trace_id, new_trace_id, reset_audit_context, start_audit_context
from core.mutation_contract import MutationContract
from core.project_profile import ProjectProfile


@dataclass
class GaiDirective:
    raw: str
    directive: str
    triage_level: str
    target_files: List[str] = field(default_factory=list)
    acceptance_checks: List[str] = field(default_factory=list)
    evidence_to_collect: List[str] = field(default_factory=list)
    open_risks: List[str] = field(default_factory=list)

    def render_workcard(self) -> str:
        files = ", ".join(self.target_files) if self.target_files else "none detected"
        checks = "\n".join(f"- {c}" for c in self.acceptance_checks)
        evidence = "\n".join(f"- {e}" for e in self.evidence_to_collect)
        risks = "\n".join(f"- {r}" for r in self.open_risks)
        return (
            "[GAI WORKCARD]\n"
            f"Directive: {self.directive}\n"
            "Owner: FreecodeExecutor\n"
            f"Phase: {self.triage_level}\n"
            f"Target files: {files}\n"
            "Acceptance checks:\n"
            f"{checks or '- Complete directive without violating MutationContract'}\n"
            "Evidence to collect:\n"
            f"{evidence or '- Changed files and executor summary'}\n"
            "Open risks:\n"
            f"{risks or '- None identified'}"
        )


@dataclass
class GaiAuditReport:
    current_truth: List[str] = field(default_factory=list)
    constraints: List[str] = field(default_factory=list)
    risks: List[str] = field(default_factory=list)
    target_summaries: Dict[str, str] = field(default_factory=dict)

    def render(self) -> str:
        truth = "\n".join(f"- {item}" for item in self.current_truth) or "- No facts collected"
        constraints = "\n".join(f"- {item}" for item in self.constraints) or "- None"
        risks = "\n".join(f"- {item}" for item in self.risks) or "- None"
        targets = "\n".join(f"- {path}: {summary}" for path, summary in self.target_summaries.items()) or "- None"
        return (
            "[GAI AUDIT]\n"
            "Current truth:\n"
            f"{truth}\n"
            "Constraints:\n"
            f"{constraints}\n"
            "Target summaries:\n"
            f"{targets}\n"
            "Risks:\n"
            f"{risks}"
        )


@dataclass
class GaiOption:
    name: str
    tradeoff: str
    selected: bool = False


@dataclass
class GaiCloseout:
    status: str
    changed_files: List[str] = field(default_factory=list)
    turns_used: int = 0
    summary: str = ""
    acceptance_status: str = "unknown"
    residual_risks: List[str] = field(default_factory=list)
    closeout_complete: bool = True
    closeout_missing_fields: List[str] = field(default_factory=list)


class GaiDirectiveRunner:
    """Lightweight /gai workflow wrapper; all code execution stays in FreecodeExecutor."""

    _TRIGGER_RE = re.compile(r'^\s*(?:/gai\b|run\s+gai\b|gai\b)[:\s-]*', re.IGNORECASE)
    _FILE_RE = re.compile(
        r'([\w./-]+\.(?:py|java|ts|tsx|js|jsx|go|rs|kt|vue|cs|cpp|c|h|rb|php|swift|scala|yml|yaml|json|toml|md|txt|sh|xml|html|css|properties|gradle))',
        re.IGNORECASE,
    )

    _HIGH_RISK_TERMS = {
        "delete", "remove", "migration", "database", "auth", "security", "secret",
        "config", "credential", "删除", "迁移", "数据库", "认证", "安全", "配置", "凭据",
    }
    _WRITE_INTENT_TERMS = {
        "fix", "implement", "add", "change", "modify", "update", "refactor",
        "修复", "实现", "新增", "修改", "改造", "重构",
    }

    def __init__(
        self,
        workspace_path: str,
        executor,
        project_profile: ProjectProfile | None = None,
        task_id: str = "main",
        iteration: int = 0,
        plan_state_store=None,
        wal_writer=None,
    ):
        self.workspace_path = workspace_path
        self.executor = executor
        self.project_profile = project_profile or ProjectProfile.detect(workspace_path)
        self.task_id = task_id
        self.iteration = iteration
        self.plan_state_store = plan_state_store
        self.wal_writer = wal_writer

    @classmethod
    def is_gai_directive(cls, prompt: str) -> bool:
        return bool(cls._TRIGGER_RE.match(prompt or ""))

    @classmethod
    def strip_trigger(cls, prompt: str) -> str:
        return cls._TRIGGER_RE.sub("", prompt or "", count=1).strip()

    def build_directive(self, prompt: str) -> GaiDirective:
        directive = self.strip_trigger(prompt)
        target_files = self._extract_target_files(directive)
        triage_level = self._triage(directive, target_files)
        risks = []
        if not target_files:
            risks.append("No explicit target files; write access is disabled until scope is known")
        return GaiDirective(
            raw=prompt,
            directive=directive,
            triage_level=triage_level,
            target_files=target_files,
            acceptance_checks=self._acceptance_checks(directive),
            evidence_to_collect=["FreecodeExecutor result", "Changed files", "Local checks if available"],
            open_risks=risks,
        )

    async def run(self, prompt: str, max_turns: int = 20) -> Dict[str, Any]:
        trace_id = get_trace_id() or new_trace_id("gai")
        start_audit_context(trace_id, task_id=self.task_id)
        directive = self.build_directive(prompt)
        self._mark_phase("gai:triage", "done", extra={"triage_level": directive.triage_level})

        audit = self._audit(directive)
        self._mark_phase("gai:audit", "done", extra={"risks": audit.risks[:5]})

        options = self._debate_lite(directive, audit)
        if options:
            self._mark_phase(
                "gai:debate",
                "done",
                extra={"selected": self._selected_option(options).name},
            )

        confirm_reason = self._confirmation_reason(directive, audit)
        if confirm_reason:
            self._mark_phase("gai:confirm", "blocked", reason=confirm_reason)
            reset_audit_context()
            return {
                "status": "needs_confirmation",
                "mode": "gai",
                "trace_id": trace_id,
                "directive": directive.directive,
                "triage_level": directive.triage_level,
                "workcard": directive.render_workcard(),
                "audit": asdict(audit),
                "options": [asdict(option) for option in options],
                "chosen_approach": self._selected_option(options).name if options else "audit-only",
                "confirm_reason": confirm_reason,
            }

        mutation_contract = MutationContract.build(
            spec_text=directive.directive,
            target_files=directive.target_files,
            project_profile=self.project_profile,
            localization_report="\n".join(directive.target_files),
        )
        contract_artifact = ""
        if self.plan_state_store is not None:
            try:
                contract_artifact = self.plan_state_store.save_contract_snapshot(self.task_id, self.iteration, mutation_contract)
            except Exception:
                contract_artifact = ""
        if self.wal_writer is not None:
            try:
                self.wal_writer.write_contract_snapshot(
                    self.task_id,
                    self.iteration,
                    mutation_contract.contract_id,
                    artifact=contract_artifact,
                    trace_id=trace_id,
                )
            except Exception:
                pass
        context = self._build_execution_context(directive, audit, options, mutation_contract)
        context["trace_id"] = trace_id

        self._mark_phase("gai:execute", "running")
        result = await self.executor.run(context, max_turns=max_turns)
        self._mark_phase(
            "gai:execute",
            "done" if result.get("success") else "failed",
            reason=(result.get("summary", "") or "")[:300],
            extra={"changed_files": result.get("changed_files", [])},
        )

        closeout = self._closeout(directive, audit, options, result)
        self._mark_phase("gai:closeout", "done", extra=asdict(closeout))
        payload = {
            "status": closeout.status,
            "mode": "gai",
            "trace_id": trace_id,
            "directive": directive.directive,
            "triage_level": directive.triage_level,
            "workcard": directive.render_workcard(),
            "audit": asdict(audit),
            "options": [asdict(option) for option in options],
            "chosen_approach": self._selected_option(options).name if options else "audit-only",
            "closeout": asdict(closeout),
            "executor_result": result,
        }
        reset_audit_context()
        return payload

    def _build_execution_context(
        self,
        directive: GaiDirective,
        audit: GaiAuditReport,
        options: List[GaiOption],
        mutation_contract: MutationContract,
    ) -> Dict[str, Any]:
        allowed_write_paths = mutation_contract.allowed_write_paths
        if not allowed_write_paths:
            allowed_write_paths = [".gsd/__gai_no_write_scope__"]

        selected = self._selected_option(options).name if options else "audit-only"
        return {
            "spec": directive.directive,
            "localization": f"{directive.render_workcard()}\n\n{audit.render()}",
            "assignment": (
                "Run the GAI directive workflow: audit first, make the smallest safe change, "
                "collect evidence, and close out. If no real target file is in allowed_write_paths, "
                "do not write code; use read/search tools and finish with findings. "
                "Do not invent files, frameworks, or routes. Base every concrete claim on tool output "
                "or the GAI audit snapshot; say unknown if evidence is missing."
            ),
            "role_name": "implementer",
            "executor_workflow": "gai-native",
            "freecode_gai": True,
            "team_mode": "force_solo",
            "team_mode_reason": "GAI directive runner keeps one controlled FreecodeExecutor session",
            "allowed_write_paths": allowed_write_paths,
            "required_reading_paths": mutation_contract.required_read_paths,
            "path_aliases": mutation_contract.path_aliases,
            "contract_id": mutation_contract.contract_id,
            "mutation_contract": mutation_contract.render_for_prompt(),
            "project_rules": self.project_profile.build_path_rules(),
            "gai_workcard": directive.render_workcard(),
            "gai_audit": audit.render(),
            "gai_options": [asdict(option) for option in options],
            "gai_chosen_approach": selected,
        }

    def _audit(self, directive: GaiDirective) -> GaiAuditReport:
        report = GaiAuditReport()
        if not directive.target_files:
            report.current_truth.append("No explicit target files were detected in the directive")
            report.current_truth.append("Workspace top-level snapshot captured for grounding")
            report.constraints.append("Real file writes are disabled until a MutationContract scope is known")
            report.risks.append("Execution may only inspect or report without writing project files")
            report.target_summaries["workspace"] = self._workspace_snapshot()
            return report

        for rel_path in directive.target_files:
            full_path = os.path.abspath(os.path.join(self.workspace_path, rel_path))
            workspace_abs = os.path.abspath(self.workspace_path)
            try:
                common = os.path.commonpath([workspace_abs, full_path])
            except ValueError:
                common = ""
            if common != workspace_abs:
                report.risks.append(f"Target escapes workspace: {rel_path}")
                continue
            if os.path.exists(full_path):
                try:
                    size = os.path.getsize(full_path)
                    with open(full_path, "r", encoding="utf-8", errors="ignore") as f:
                        line_count = sum(1 for _ in f)
                    report.target_summaries[rel_path] = f"exists; {line_count} lines; {size} bytes"
                    report.current_truth.append(f"Target exists: {rel_path}")
                except OSError as exc:
                    report.target_summaries[rel_path] = f"exists but could not be inspected: {exc}"
            else:
                report.target_summaries[rel_path] = "missing; would be a new file if allowed"
                report.current_truth.append(f"Target does not exist yet: {rel_path}")

        report.constraints.append("All writes must pass MutationContract and FreecodeExecutor scope checks")
        if self._has_high_risk_signal(directive.directive):
            report.risks.append("Directive contains high-risk terms requiring confirmation")
        return report

    def _debate_lite(self, directive: GaiDirective, audit: GaiAuditReport) -> List[GaiOption]:
        if directive.triage_level == "light":
            return []
        selected_name = "Minimal scoped edit"
        text = directive.directive.lower()
        if any(term in text for term in ["test", "测试", "tdd"]):
            selected_name = "Test-first change"
        elif any(term in text for term in ["orchestrator", "executor", "control", "控制面", "执行器"]):
            selected_name = "Control-plane first"
        options = [
            GaiOption("Minimal scoped edit", "Smallest change, lowest regression surface"),
            GaiOption("Test-first change", "Better evidence, but may add test maintenance cost"),
            GaiOption("Control-plane first", "Improves workflow boundary, but touches orchestration code"),
        ]
        for option in options:
            option.selected = option.name == selected_name
        return options

    def _confirmation_reason(self, directive: GaiDirective, audit: GaiAuditReport) -> str:
        text = directive.directive.lower()
        has_write_intent = any(term in text for term in self._WRITE_INTENT_TERMS)
        if not directive.target_files and has_write_intent:
            return "No target files were detected for a write-like directive"
        if directive.triage_level == "strategic":
            return "Strategic GAI directive requires explicit confirmation before execution"
        if len(directive.target_files) >= 6:
            return "Directive targets too many files for automatic GAI execution"
        if self._has_high_risk_signal(directive.directive):
            return "High-risk directive terms detected"
        if any("escapes workspace" in risk for risk in audit.risks):
            return "One or more target files escape the workspace"
        return ""

    def _closeout(
        self,
        directive: GaiDirective,
        audit: GaiAuditReport,
        options: List[GaiOption],
        result: Dict[str, Any],
    ) -> GaiCloseout:
        success = bool(result.get("success"))
        if result.get("gai_native"):
            closeout_complete = bool(result.get("closeout_complete"))
            closeout_missing_fields = list(result.get("closeout_missing_fields", []) or [])
        else:
            closeout_complete = True
            closeout_missing_fields = []
        accepted = success and closeout_complete
        residual_risks = list(audit.risks) + list(directive.open_risks)
        return GaiCloseout(
            status="success" if accepted else "failed",
            changed_files=list(result.get("changed_files", []) or []),
            turns_used=int(result.get("turns_used", 0) or 0),
            summary=result.get("summary", ""),
            acceptance_status="met" if accepted else "not_met",
            residual_risks=residual_risks,
            closeout_complete=closeout_complete,
            closeout_missing_fields=closeout_missing_fields,
        )

    @staticmethod
    def _selected_option(options: List[GaiOption]) -> GaiOption:
        for option in options:
            if option.selected:
                return option
        return options[0] if options else GaiOption("audit-only", "No debate needed for light directive", True)

    def _mark_phase(self, phase: str, status: str, reason: str = "", extra: Dict[str, Any] | None = None):
        if self.plan_state_store is not None:
            try:
                self.plan_state_store.mark_step(
                    self.task_id,
                    self.iteration,
                    phase,
                    status,
                    reason=reason,
                    extra=extra,
                )
            except Exception:
                pass
        if self.wal_writer is not None:
            try:
                if status == "running":
                    self.wal_writer.write_step_started(self.task_id, self.iteration, phase)
                elif status in {"done", "blocked"}:
                    self.wal_writer.write_step_done(self.task_id, self.iteration, phase)
                elif status == "failed":
                    self.wal_writer.write_step_failed(self.task_id, self.iteration, phase, reason)
            except Exception:
                pass

    def _has_high_risk_signal(self, text: str) -> bool:
        lowered = (text or "").lower()
        return any(term in lowered for term in self._HIGH_RISK_TERMS)

    def _workspace_snapshot(self) -> str:
        try:
            entries = []
            for name in sorted(os.listdir(self.workspace_path)):
                if name in {".git", ".venv", "__pycache__", ".pytest_cache"}:
                    continue
                full = os.path.join(self.workspace_path, name)
                suffix = "/" if os.path.isdir(full) else ""
                entries.append(f"{name}{suffix}")
                if len(entries) >= 25:
                    break
            return "top-level entries: " + (", ".join(entries) if entries else "none")
        except OSError as exc:
            return f"workspace snapshot unavailable: {exc}"

    def _extract_target_files(self, text: str) -> List[str]:
        seen = set()
        out = []
        for match in self._FILE_RE.findall(text or ""):
            normalized = self.project_profile.normalize_path(match)
            if normalized and normalized not in seen:
                seen.add(normalized)
                out.append(normalized)
        return out

    @staticmethod
    def _triage(directive: str, target_files: List[str]) -> str:
        text = (directive or "").lower()
        if any(k in text for k in ["architecture", "redesign", "迁移", "重构", "strategic"]):
            return "strategic"
        if len(target_files) >= 4 or any(k in text for k in ["integrate", "swarm", "multi", "跨模块"]):
            return "heavy"
        if len(target_files) >= 2 or any(k in text for k in ["feature", "fix", "add", "test", "tdd", "实现", "修复", "新增", "测试"]):
            return "medium"
        return "light"

    @staticmethod
    def _acceptance_checks(directive: str) -> List[str]:
        checks = ["Directive is addressed", "MutationContract is respected"]
        text = (directive or "").lower()
        if any(k in text for k in ["test", "测试", "tdd"]):
            checks.append("Relevant tests or test guidance are included")
        if any(k in text for k in ["compile", "mvn", "build", "编译"]):
            checks.append("Compile/build check is considered")
        return checks
