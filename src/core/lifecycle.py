"""Engine lifecycle seam shared by API, orchestrator, and autopilot probes."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Dict, List


VALID_ENGINE_STATES = {"STANDBY", "RUNNING", "PAUSED", "RECOVERING", "ERROR", "STOPPING"}


@dataclass
class EngineLifecycle:
    status: str = "STANDBY"
    active_tasks: int = 0
    last_error: str = ""
    reason: str = ""
    recovery_reason: str = ""
    trace_id: str = ""
    task_id: str = ""
    updated_at: float = field(default_factory=time.time)
    events: List[Dict[str, Any]] = field(default_factory=list)

    def transition(
        self,
        status: str,
        active_tasks: int | None = None,
        last_error: str = "",
        reason: str = "",
        recovery_reason: str = "",
        trace_id: str = "",
        task_id: str = "",
    ) -> Dict[str, Any]:
        normalized = (status or "STANDBY").upper()
        if normalized not in VALID_ENGINE_STATES:
            normalized = "ERROR"
            last_error = last_error or f"invalid lifecycle status: {status}"
        self.status = normalized
        if active_tasks is not None:
            self.active_tasks = max(int(active_tasks), 0)
        self.last_error = last_error
        self.reason = reason
        self.recovery_reason = recovery_reason
        self.trace_id = trace_id or self.trace_id
        self.task_id = task_id or self.task_id
        self.updated_at = time.time()
        event = {
            "status": self.status,
            "active_tasks": self.active_tasks,
            "last_error": self.last_error,
            "reason": self.reason,
            "recovery_reason": self.recovery_reason,
            "trace_id": self.trace_id,
            "task_id": self.task_id,
            "ts": self.updated_at,
        }
        self.events.append(event)
        self.events = self.events[-50:]
        return event

    def snapshot(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "active_tasks": self.active_tasks,
            "last_error": self.last_error,
            "reason": self.reason,
            "recovery_reason": self.recovery_reason,
            "trace_id": self.trace_id,
            "task_id": self.task_id,
            "updated_at": self.updated_at,
            "events": list(self.events[-10:]),
        }
