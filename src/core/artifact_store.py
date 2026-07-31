"""Small append-only artifact registry for task execution evidence."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from typing import Any, Dict, List, Optional


_SECRET_RE = re.compile(r"(?i)(api[_-]?key|token|secret|password|authorization)(\s*[=:]\s*)([^\s]+)")


class ArtifactStore:
    def __init__(self, workspace: str, trace_id: str = ""):
        self.workspace = workspace
        self.trace_id = self._safe_name(trace_id or f"trace-{uuid.uuid4().hex[:12]}")
        self.base_dir = os.path.join(workspace, ".gsd", "artifacts", self.trace_id)
        self.exec_dir = os.path.join(workspace, ".gsd", "exec", self.trace_id)
        self.manifest_path = os.path.join(self.base_dir, "manifest.jsonl")
        os.makedirs(self.base_dir, exist_ok=True)
        os.makedirs(self.exec_dir, exist_ok=True)

    @staticmethod
    def _safe_name(value: str) -> str:
        return re.sub(r"[^A-Za-z0-9_.-]+", "-", value or "artifact").strip("-") or "artifact"

    @staticmethod
    def _digest(content: Optional[str]) -> str:
        if content is None:
            return ""
        return hashlib.sha256(content.encode("utf-8", errors="ignore")).hexdigest()

    @staticmethod
    def redact(text: str) -> str:
        return _SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", text or "")

    def _append_manifest(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        entry.setdefault("trace_id", self.trace_id)
        entry.setdefault("ts", time.time())
        os.makedirs(os.path.dirname(self.manifest_path), exist_ok=True)
        with open(self.manifest_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry

    def record_file_change(
        self,
        path: str,
        action: str,
        before: Optional[str],
        after: Optional[str],
        contract_id: str = "",
        task_id: str = "",
        iteration: int = 0,
    ) -> Dict[str, Any]:
        return self._append_manifest({
            "type": "file_change",
            "path": path,
            "action": action,
            "before_sha256": self._digest(before),
            "after_sha256": self._digest(after),
            "bytes": len((after or "").encode("utf-8", errors="ignore")),
            "contract_id": contract_id,
            "task_id": task_id,
            "iteration": iteration,
        })

    def record_exec(
        self,
        command: str,
        returncode: int,
        stdout: str,
        stderr: str,
        duration: float,
        cwd: str = "",
        action_id: str = "",
        task_id: str = "",
        iteration: int = 0,
    ) -> Dict[str, Any]:
        action = self._safe_name(action_id or f"cmd-{uuid.uuid4().hex[:8]}")
        stdout_rel = os.path.join(".gsd", "exec", self.trace_id, f"{action}.stdout.log")
        stderr_rel = os.path.join(".gsd", "exec", self.trace_id, f"{action}.stderr.log")
        meta_rel = os.path.join(".gsd", "exec", self.trace_id, f"{action}.metadata.json")
        stdout_abs = os.path.join(self.workspace, stdout_rel)
        stderr_abs = os.path.join(self.workspace, stderr_rel)
        meta_abs = os.path.join(self.workspace, meta_rel)
        os.makedirs(os.path.dirname(stdout_abs), exist_ok=True)
        redacted_stdout = self.redact(stdout or "")
        redacted_stderr = self.redact(stderr or "")
        with open(stdout_abs, "w", encoding="utf-8") as f:
            f.write(redacted_stdout)
        with open(stderr_abs, "w", encoding="utf-8") as f:
            f.write(redacted_stderr)
        redacted_command = self.redact(command or "")
        metadata = {
            "type": "exec_output",
            "command": redacted_command,
            "returncode": returncode,
            "duration": duration,
            "cwd": cwd,
            "stdout_path": stdout_rel,
            "stderr_path": stderr_rel,
            "metadata_path": meta_rel,
            "stdout_sha256": self._digest(redacted_stdout),
            "stderr_sha256": self._digest(redacted_stderr),
            "task_id": task_id,
            "iteration": iteration,
        }
        with open(meta_abs, "w", encoding="utf-8") as f:
            json.dump({**metadata, "trace_id": self.trace_id, "ts": time.time()}, f, ensure_ascii=False, indent=2)
        return self._append_manifest(metadata)

    def load_manifest(self) -> List[Dict[str, Any]]:
        if not os.path.exists(self.manifest_path):
            return []
        entries: List[Dict[str, Any]] = []
        with open(self.manifest_path, encoding="utf-8") as f:
            for line in f:
                try:
                    entries.append(json.loads(line))
                except Exception:
                    pass
        return entries

    def rebuild_changed_files(self) -> List[str]:
        changed = []
        for entry in self.load_manifest():
            if entry.get("type") == "file_change" and entry.get("path") not in changed:
                changed.append(entry.get("path"))
        return changed
