import logging
import queue
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from core.plan_state import PlanStateStore
from wal.wal_writer import WALWriter
from audit.trace import get_trace_id, record_audit_event


@dataclass
class TaskStatusEvent:
    kind: str
    task_id: str
    iteration: int
    step_id: str
    status: str = ""
    artifact: Optional[str] = None
    reason: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)
    trace_id: str = ""


class TaskStatusReporter:
    """独立后台状态线程：消费任务状态事件并持久化到 PlanState + WAL。"""

    def __init__(self, plan_state_store: PlanStateStore, wal_writer: WALWriter):
        self.plan_state_store = plan_state_store
        self.wal_writer = wal_writer
        self.logger = logging.getLogger("TaskStatusReporter")
        self._queue: "queue.Queue[Optional[TaskStatusEvent]]" = queue.Queue()
        self._thread: Optional[threading.Thread] = None
        self._closed = False

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._closed = False
        self._thread = threading.Thread(target=self._run, name="gsd-task-status-reporter", daemon=False)
        self._thread.start()

    def stop(self, timeout: float = 5.0):
        if not self._thread:
            return
        self._queue.put(None)
        self._thread.join(timeout=timeout)
        self._closed = True

    def flush(self):
        self._queue.join()

    def step_started(self, task_id: str, iteration: int, step_id: str):
        self._put(TaskStatusEvent("started", task_id, iteration, step_id))

    def step_done(self, task_id: str, iteration: int, step_id: str, artifact: str = "", extra: Optional[Dict[str, Any]] = None):
        self._put(TaskStatusEvent("done", task_id, iteration, step_id, status="done", artifact=artifact or None, extra=extra or {}))

    def step_failed(self, task_id: str, iteration: int, step_id: str, reason: str = "", extra: Optional[Dict[str, Any]] = None):
        self._put(TaskStatusEvent("failed", task_id, iteration, step_id, status="failed", reason=reason, extra=extra or {}))

    def mark_step(
        self,
        task_id: str,
        iteration: int,
        step_id: str,
        status: str,
        artifact: str = "",
        reason: str = "",
        extra: Optional[Dict[str, Any]] = None,
    ):
        self._put(TaskStatusEvent("mark", task_id, iteration, step_id, status=status, artifact=artifact or None, reason=reason, extra=extra or {}))

    def _put(self, event: TaskStatusEvent):
        if not event.trace_id:
            event.trace_id = get_trace_id()
        if self._closed:
            self._handle_event(event)
            return
        self._queue.put(event)

    def _run(self):
        while True:
            event = self._queue.get()
            try:
                if event is None:
                    return
                self._handle_event(event)
            except Exception as exc:
                self.logger.warning(f"状态事件写入失败: {exc}")
            finally:
                self._queue.task_done()

    def _handle_event(self, event: TaskStatusEvent):
        if event.kind == "started":
            extra = dict(event.extra or {})
            if event.trace_id:
                extra["trace_id"] = event.trace_id
            self.plan_state_store.mark_step(event.task_id, event.iteration, event.step_id, "running", extra=extra)
            self.wal_writer.write_step_started(event.task_id, event.iteration, event.step_id, trace_id=event.trace_id)
            record_audit_event("gate", {"step_id": event.step_id, "status": "running"})
            return

        if event.kind == "done":
            self.plan_state_store.mark_step(
                event.task_id, event.iteration, event.step_id, "done",
                artifact=event.artifact, extra={**event.extra, **({"trace_id": event.trace_id} if event.trace_id else {})},
            )
            self.wal_writer.write_step_done(event.task_id, event.iteration, event.step_id, artifact=event.artifact or "", trace_id=event.trace_id)
            record_audit_event("gate", {"step_id": event.step_id, "status": "done", "artifact": event.artifact})
            return

        if event.kind == "failed":
            self.plan_state_store.mark_step(
                event.task_id, event.iteration, event.step_id, "failed",
                reason=event.reason, extra={**event.extra, **({"trace_id": event.trace_id} if event.trace_id else {})},
            )
            self.wal_writer.write_step_failed(event.task_id, event.iteration, event.step_id, reason=event.reason, trace_id=event.trace_id)
            record_audit_event("gate", {"step_id": event.step_id, "status": "failed", "reason": event.reason})
            return

        self.plan_state_store.mark_step(
            event.task_id, event.iteration, event.step_id, event.status,
            artifact=event.artifact, reason=event.reason,
            extra={**event.extra, **({"trace_id": event.trace_id} if event.trace_id else {})},
        )
