import json
import os
import time
from dataclasses import asdict, is_dataclass
from typing import Any, Dict, Optional


class PlanStateStore:
    """小计划状态与 artifact 落盘。"""

    def __init__(self, workspace_path: str):
        self.workspace_path = workspace_path
        self.base_dir = os.path.join(workspace_path, ".gsd", "plans")

    def mark_step(
        self,
        task_id: str,
        iteration: int,
        step_id: str,
        status: str,
        artifact: Optional[str] = None,
        reason: str = "",
        extra: Optional[Dict[str, Any]] = None,
    ) -> str:
        state = self._load(task_id, iteration)
        steps = state.setdefault("steps", [])
        record = {
            "id": step_id,
            "status": status,
            "artifact": artifact,
            "reason": reason,
            "ts": time.time(),
        }
        if extra:
            record["extra"] = extra

        for idx, step in enumerate(steps):
            if step.get("id") == step_id:
                steps[idx] = record
                break
        else:
            steps.append(record)

        return self._save(task_id, iteration, state)

    def save_builder_plan(self, task_id: str, iteration: int, plan: Any) -> str:
        artifact_rel = os.path.join(".gsd", "plans", task_id, f"iteration-{iteration}-builder-plan.json")
        artifact_abs = os.path.join(self.workspace_path, artifact_rel)
        os.makedirs(os.path.dirname(artifact_abs), exist_ok=True)
        payload = self._serialize_builder_plan(plan)
        with open(artifact_abs, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        self.mark_step(task_id, iteration, "builder_plan", "done", artifact=artifact_rel)
        return artifact_rel

    def save_contract_snapshot(self, task_id: str, iteration: int, contract: Any) -> str:
        artifact_rel = os.path.join(".gsd", "plans", task_id, f"iteration-{iteration}-contract.json")
        artifact_abs = os.path.join(self.workspace_path, artifact_rel)
        os.makedirs(os.path.dirname(artifact_abs), exist_ok=True)
        payload = contract.to_snapshot() if hasattr(contract, "to_snapshot") else self._to_plain(contract)
        with open(artifact_abs, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        self.mark_step(
            task_id,
            iteration,
            "contract_snapshot",
            "done",
            artifact=artifact_rel,
            extra={"contract_id": payload.get("contract_id", "") if isinstance(payload, dict) else ""},
        )
        return artifact_rel

    def save_gate_snapshot(self, task_id: str, iteration: int, gate_id: str, status: str, evidence: Optional[Dict[str, Any]] = None) -> str:
        state = self._load(task_id, iteration)
        gates = state.setdefault("gates", [])
        record = {
            "id": gate_id,
            "status": status,
            "evidence": evidence or {},
            "ts": time.time(),
        }
        for idx, gate in enumerate(gates):
            if gate.get("id") == gate_id:
                gates[idx] = record
                break
        else:
            gates.append(record)
        return self._save(task_id, iteration, state)

    def _state_path(self, task_id: str, iteration: int) -> str:
        return os.path.join(self.base_dir, task_id, f"iteration-{iteration}-state.json")

    def _load(self, task_id: str, iteration: int) -> Dict[str, Any]:
        path = self._state_path(task_id, iteration)
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {"task_id": task_id, "iteration": iteration, "steps": [], "gates": []}

    def _save(self, task_id: str, iteration: int, state: Dict[str, Any]) -> str:
        path = self._state_path(task_id, iteration)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        return os.path.relpath(path, self.workspace_path)

    def _serialize_builder_plan(self, plan: Any) -> Dict[str, Any]:
        mutation_contract = getattr(plan, "mutation_contract", None)
        execution_policy = getattr(plan, "execution_policy", None)
        workspace_gate = getattr(plan, "workspace_gate", None)
        return {
            "ok": getattr(plan, "ok", False),
            "target_files": getattr(plan, "target_files", []),
            "safe_context_chars": len(getattr(plan, "safe_context", "") or ""),
            "graph_view_chars": len(getattr(plan, "graph_view", "") or ""),
            "workspace_tree_chars": len(getattr(plan, "workspace_tree", "") or ""),
            "file_contents": sorted((getattr(plan, "file_contents", {}) or {}).keys()),
            "mutation_contract": self._to_plain(mutation_contract),
            "execution_policy": self._to_plain(execution_policy),
            "workspace_gate": self._to_plain(workspace_gate),
            "error": getattr(plan, "error", ""),
        }

    def _to_plain(self, value: Any) -> Any:
        if value is None:
            return None
        if is_dataclass(value):
            return asdict(value)
        if hasattr(value, "__dict__"):
            return dict(value.__dict__)
        return value
