"""
WAL Reader — [B-1]

从 wal.jsonl 读取最后一个有效 checkpoint，
判断任务是否已完成（有 task_done 条目）或需要从某个 iteration 恢复。
"""

import json
import os
from typing import List, Optional


class WALReader:
    """从 WAL 日志中重建恢复状态。"""

    WAL_FILE = ".gsd/wal.jsonl"

    def __init__(self, workspace: str):
        self._wal_path = os.path.join(workspace, self.WAL_FILE)

    def get_resume_state(self) -> Optional[dict]:
        """
        返回需要恢复的状态，格式与 P0-1 state.json 兼容：
          {"iteration": int, "prompt": str, "task_id": str}
        如果 WAL 不存在，或最后一条是 task_done，则返回 None（不需要恢复）。
        """
        if not os.path.exists(self._wal_path):
            return None

        entries = []
        try:
            with open(self._wal_path, "r", encoding="utf-8") as f:
                for line in f:
                    try:
                        entries.append(json.loads(line.strip()))
                    except Exception:
                        pass
        except Exception:
            return None

        if not entries:
            return None

        # 若最后一条是 task_done，说明任务正常结束，不需要恢复
        last = entries[-1]
        if last.get("type") == "task_done":
            return None

        # 找最后一条 checkpoint（最新未完成 epoch）
        last_checkpoint = None
        completed_iterations = set()
        for e in entries:
            if e.get("type") == "epoch_done":
                completed_iterations.add(e.get("iteration"))
            elif e.get("type") == "checkpoint":
                last_checkpoint = e

        if last_checkpoint is None:
            return None

        # 如果最后一个 checkpoint 的 iteration 已经有 epoch_done，
        # 则从下一个 iteration 恢复
        it = last_checkpoint.get("iteration", 0)
        if it in completed_iterations:
            it += 1

        return {
            "iteration": it,
            "prompt": last_checkpoint.get("prompt", ""),
            "task_id": last_checkpoint.get("task_id", ""),
        }

    def read_entries(self) -> List[dict]:
        if not os.path.exists(self._wal_path):
            return []
        entries = []
        try:
            with open(self._wal_path, "r", encoding="utf-8") as f:
                for line in f:
                    try:
                        entries.append(json.loads(line.strip()))
                    except Exception:
                        pass
        except Exception:
            return []
        return entries

    def get_artifact_events(self, trace_id: str = "") -> List[dict]:
        events = [entry for entry in self.read_entries() if entry.get("type") == "artifact_event"]
        if trace_id:
            events = [entry for entry in events if entry.get("trace_id") == trace_id]
        return events

    def is_task_completed(self) -> bool:
        """检查 WAL 中是否有 task_done 条目。"""
        entries = self.read_entries()
        return bool(entries and entries[-1].get("type") == "task_done")
