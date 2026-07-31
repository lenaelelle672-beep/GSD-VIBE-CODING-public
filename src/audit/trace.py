"""Task-local trace and audit context helpers."""

from __future__ import annotations

import contextvars
import time
import uuid
from typing import Any, Dict, List


_trace_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("gsd_trace_id", default="")
_audit_context_var: contextvars.ContextVar[Dict[str, Any]] = contextvars.ContextVar("gsd_audit_context", default={})


def new_trace_id(prefix: str = "trace") -> str:
    safe_prefix = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in prefix).strip("-") or "trace"
    return f"{safe_prefix}-{uuid.uuid4().hex[:12]}"


def get_trace_id() -> str:
    return _trace_id_var.get() or ""


def set_trace_id(trace_id: str) -> contextvars.Token:
    return _trace_id_var.set(trace_id or new_trace_id())


def reset_trace_id(token: contextvars.Token | None = None) -> None:
    if token is not None:
        try:
            _trace_id_var.reset(token)
            return
        except Exception:
            pass
    _trace_id_var.set("")


def start_audit_context(trace_id: str = "", task_id: str = "", contract_id: str = "") -> Dict[str, Any]:
    trace = trace_id or get_trace_id() or new_trace_id()
    set_trace_id(trace)
    context = {
        "trace_id": trace,
        "task_id": task_id,
        "contract_id": contract_id,
        "started_at": time.time(),
        "events": [],
        "reads": [],
        "writes": [],
        "commands": [],
        "gates": [],
    }
    _audit_context_var.set(context)
    return context


def get_audit_context() -> Dict[str, Any]:
    context = _audit_context_var.get()
    return dict(context) if isinstance(context, dict) else {}


def record_audit_event(kind: str, detail: Dict[str, Any] | None = None) -> None:
    context = _audit_context_var.get()
    if not isinstance(context, dict) or not context:
        return
    detail = detail or {}
    event = {"kind": kind, "detail": detail, "ts": time.time(), "trace_id": context.get("trace_id", "")}
    events: List[Dict[str, Any]] = context.setdefault("events", [])
    events.append(event)
    if kind == "read":
        context.setdefault("reads", []).append(detail)
    elif kind == "write":
        context.setdefault("writes", []).append(detail)
    elif kind == "command":
        context.setdefault("commands", []).append(detail)
    elif kind == "gate":
        context.setdefault("gates", []).append(detail)
    _audit_context_var.set(context)


def reset_audit_context(clear_trace: bool = True) -> None:
    _audit_context_var.set({})
    if clear_trace:
        reset_trace_id()
