"""
WAL (Write-Ahead Log) Writer — [B-1]

追加写入、原子操作、可重放的崩溃恢复日志。
与 P0-1 的 state.json 不同，WAL 是 append-only JSONL，每条操作都有序号，
崩溃后可重放到最后一次成功 checkpoint，不丢失任何已完成 epoch 的进度。

格式（每行一条 JSONL）：
  {"seq":1,"ts":1234567890.1,"type":"checkpoint","task_id":"...","iteration":0,...}
  {"seq":2,"ts":1234567890.2,"type":"epoch_done", "task_id":"...","iteration":0,"score":85}
  {"seq":3,"ts":1234567890.3,"type":"task_done",  "task_id":"...","status":"success"}
"""

import json
import os
import threading
import time


class WALWriter:
    """追加写入 WAL 日志。每条 entry 原子写入，崩溃时不产生半写数据。"""

    WAL_DIR = ".gsd"
    WAL_FILE = ".gsd/wal.jsonl"

    def __init__(self, workspace: str):
        self.workspace = workspace
        self._wal_path = os.path.join(workspace, self.WAL_FILE)
        os.makedirs(os.path.join(workspace, self.WAL_DIR), exist_ok=True)
        self._seq = self._read_max_seq() + 1
        self._lock = threading.Lock()

    def _read_max_seq(self) -> int:
        """启动时读取当前最大序号，续接写入。"""
        if not os.path.exists(self._wal_path):
            return 0
        max_seq = 0
        try:
            with open(self._wal_path, "r", encoding="utf-8") as f:
                for line in f:
                    try:
                        entry = json.loads(line)
                        max_seq = max(max_seq, entry.get("seq", 0))
                    except Exception:
                        pass
        except Exception:
            pass
        return max_seq

    def _append(self, entry: dict):
        """追加写入并 fsync，保证崩溃安全。"""
        with self._lock:
            if not entry.get("trace_id"):
                try:
                    from audit.trace import get_trace_id
                    trace_id = get_trace_id()
                    if trace_id:
                        entry["trace_id"] = trace_id
                except Exception:
                    pass
            entry["seq"] = self._seq
            entry["ts"] = time.time()
            line = json.dumps(entry, ensure_ascii=False) + "\n"
            try:
                with open(self._wal_path, "a", encoding="utf-8") as f:
                    f.write(line)
                    f.flush()
                    os.fsync(f.fileno())
                self._seq += 1
            except Exception:
                pass  # 写入失败不阻断主流程

    def write_checkpoint(self, task_id: str, iteration: int, prompt: str, spec_path: str):
        """记录 epoch 开始断点（每次进入 for 循环时调用）。"""
        self._append({
            "type": "checkpoint",
            "task_id": task_id,
            "iteration": iteration,
            "prompt": prompt[:200],
            "spec_path": spec_path,
        })

    def write_epoch_done(self, task_id: str, iteration: int, score: int):
        """记录某个 epoch 完成（Builder + Evaluator 都通过时调用）。"""
        self._append({
            "type": "epoch_done",
            "task_id": task_id,
            "iteration": iteration,
            "score": score,
        })

    def write_step_started(self, task_id: str, iteration: int, step_id: str, trace_id: str = ""):
        """记录小计划步骤开始。"""
        self._append({
            "type": "step_started",
            "task_id": task_id,
            "iteration": iteration,
            "step_id": step_id,
            "trace_id": trace_id,
        })

    def write_step_done(self, task_id: str, iteration: int, step_id: str, artifact: str = "", trace_id: str = ""):
        """记录小计划步骤完成。"""
        self._append({
            "type": "step_done",
            "task_id": task_id,
            "iteration": iteration,
            "step_id": step_id,
            "artifact": artifact,
            "trace_id": trace_id,
        })

    def write_step_failed(self, task_id: str, iteration: int, step_id: str, reason: str = "", trace_id: str = ""):
        """记录小计划步骤失败。"""
        self._append({
            "type": "step_failed",
            "task_id": task_id,
            "iteration": iteration,
            "step_id": step_id,
            "reason": reason[:500],
            "trace_id": trace_id,
        })

    def write_contract_snapshot(self, task_id: str, iteration: int, contract_id: str, artifact: str = "", trace_id: str = ""):
        self._append({
            "type": "contract_snapshot",
            "task_id": task_id,
            "iteration": iteration,
            "contract_id": contract_id,
            "artifact": artifact,
            "trace_id": trace_id,
        })

    def write_gate_snapshot(self, task_id: str, iteration: int, gate_id: str, status: str, artifact: str = "", trace_id: str = ""):
        self._append({
            "type": "gate_snapshot",
            "task_id": task_id,
            "iteration": iteration,
            "gate_id": gate_id,
            "status": status,
            "artifact": artifact,
            "trace_id": trace_id,
        })

    def write_artifact_event(self, task_id: str, iteration: int, artifact_type: str, path: str, trace_id: str = "", extra: dict | None = None):
        entry = {
            "type": "artifact_event",
            "task_id": task_id,
            "iteration": iteration,
            "artifact_type": artifact_type,
            "path": path,
            "trace_id": trace_id,
        }
        if extra:
            entry["extra"] = extra
        self._append(entry)

    def write_lifecycle_event(self, task_id: str, status: str, reason: str = "", trace_id: str = "", extra: dict | None = None):
        entry = {
            "type": "lifecycle_event",
            "task_id": task_id,
            "status": status,
            "reason": reason[:500],
            "trace_id": trace_id,
        }
        if extra:
            entry["extra"] = extra
        self._append(entry)

    def write_task_done(self, task_id: str, status: str):
        """记录整个任务结束（成功或失败），供恢复时判断是否需要重放。"""
        self._append({
            "type": "task_done",
            "task_id": task_id,
            "status": status,
        })

    def truncate(self):
        """任务完成后精简 WAL：只保留最后一条 task_done，减少下次启动读取量。"""
        try:
            last_entry = None
            with open(self._wal_path, "r", encoding="utf-8") as f:
                for line in f:
                    try:
                        last_entry = json.loads(line)
                    except Exception:
                        pass
            if last_entry:
                with open(self._wal_path, "w", encoding="utf-8") as f:
                    f.write(json.dumps(last_entry, ensure_ascii=False) + "\n")
        except Exception:
            pass
