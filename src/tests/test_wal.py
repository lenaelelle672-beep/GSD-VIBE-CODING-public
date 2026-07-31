"""
Unit tests for WAL Writer + WAL Reader — [B-1]

Coverage:
  WALWriter:
    1. 写入后文件存在，字段完整
    2. seq 自增
    3. 重启后续接 seq
    4. prompt 超过 200 字符自动截断
    5. epoch_done / task_done 条目格式
    6. truncate 只保留最后一条
  WALReader:
    7.  无 WAL 文件 → None
    8.  空文件 → None
    9.  最后一条是 task_done → None（任务已结束）
    10. 只有 checkpoint → 从 iteration 0 恢复
    11. checkpoint + epoch_done(同轮) → 从 iteration+1 恢复
    12. 多个 checkpoint，只用最后一条
    13. 恢复状态包含 iteration / prompt / task_id
    14. is_task_completed：无文件 → False
    15. is_task_completed：有 task_done → True
    16. is_task_completed：只有 checkpoint → False
    17. 损坏行静默跳过，不崩溃
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from wal.wal_writer import WALWriter
from wal.wal_reader import WALReader


# ── helpers ────────────────────────────────────────────────────────────────────

def _read_entries(wal_path: str) -> list:
    """读取 WAL 文件中所有有效 JSON 行。"""
    entries = []
    with open(wal_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                entries.append(json.loads(line))
    return entries


def _write_raw(wal_path: str, entries: list):
    """直接写入 JSONL（绕过 WALWriter，用于构造 Reader 测试场景）。"""
    os.makedirs(os.path.dirname(wal_path), exist_ok=True)
    with open(wal_path, "w", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")


# ── WALWriter ─────────────────────────────────────────────────────────────────

class TestWALWriter(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def _writer(self) -> WALWriter:
        return WALWriter(self.ws)

    def _wal_path(self) -> str:
        return os.path.join(self.ws, ".gsd", "wal.jsonl")

    # ── 1. 写入后文件存在，字段完整 ──────────────────────────────────────────

    def test_checkpoint_creates_file(self):
        """write_checkpoint 后 .gsd/wal.jsonl 必须存在。"""
        w = self._writer()
        w.write_checkpoint("T1", 0, "build a feature", "/spec.md")
        self.assertTrue(os.path.exists(self._wal_path()))

    def test_checkpoint_entry_has_required_fields(self):
        """checkpoint 条目包含 type / task_id / iteration / prompt / seq / ts。"""
        w = self._writer()
        w.write_checkpoint("T1", 0, "build a feature", "/spec.md")
        entry = _read_entries(self._wal_path())[0]
        self.assertEqual(entry["type"], "checkpoint")
        self.assertEqual(entry["task_id"], "T1")
        self.assertEqual(entry["iteration"], 0)
        self.assertIn("prompt", entry)
        self.assertIn("seq", entry)
        self.assertIn("ts", entry)

    # ── 2. seq 自增 ──────────────────────────────────────────────────────────

    def test_seq_increments_across_writes(self):
        """连续写入三条，seq 分别为 1, 2, 3。"""
        w = self._writer()
        w.write_checkpoint("T1", 0, "p", "/s")
        w.write_epoch_done("T1", 0, 80)
        w.write_task_done("T1", "success")
        seqs = [e["seq"] for e in _read_entries(self._wal_path())]
        self.assertEqual(seqs, [1, 2, 3])

    # ── 3. 重启后续接 seq ────────────────────────────────────────────────────

    def test_restart_continues_seq_from_max(self):
        """新建 WALWriter 实例后 seq 从已有最大值 +1 开始。"""
        w1 = self._writer()
        w1.write_checkpoint("T1", 0, "p", "/s")
        w1.write_epoch_done("T1", 0, 70)
        # 模拟重启
        w2 = WALWriter(self.ws)
        w2.write_task_done("T1", "success")
        seqs = [e["seq"] for e in _read_entries(self._wal_path())]
        self.assertEqual(seqs, [1, 2, 3])

    # ── 4. prompt 截断 ───────────────────────────────────────────────────────

    def test_prompt_truncated_at_200_chars(self):
        """超过 200 字符的 prompt 只保留前 200 个字符。"""
        long_prompt = "x" * 500
        w = self._writer()
        w.write_checkpoint("T1", 0, long_prompt, "/s")
        entry = _read_entries(self._wal_path())[0]
        self.assertEqual(len(entry["prompt"]), 200)

    def test_short_prompt_not_truncated(self):
        """短于 200 字符的 prompt 原样保留。"""
        prompt = "hello world"
        w = self._writer()
        w.write_checkpoint("T1", 0, prompt, "/s")
        entry = _read_entries(self._wal_path())[0]
        self.assertEqual(entry["prompt"], prompt)

    # ── 5. epoch_done / task_done 条目格式 ──────────────────────────────────

    def test_epoch_done_entry_fields(self):
        """epoch_done 包含 type / task_id / iteration / score。"""
        w = self._writer()
        w.write_epoch_done("T1", 2, 95)
        entry = _read_entries(self._wal_path())[0]
        self.assertEqual(entry["type"], "epoch_done")
        self.assertEqual(entry["task_id"], "T1")
        self.assertEqual(entry["iteration"], 2)
        self.assertEqual(entry["score"], 95)

    def test_task_done_entry_fields(self):
        """task_done 包含 type / task_id / status。"""
        w = self._writer()
        w.write_task_done("T1", "failed")
        entry = _read_entries(self._wal_path())[0]
        self.assertEqual(entry["type"], "task_done")
        self.assertEqual(entry["status"], "failed")

    def test_step_entries_fields(self):
        """step_started / step_done / step_failed 包含小计划字段。"""
        w = self._writer()
        w.write_step_started("T1", 0, "planner")
        w.write_step_done("T1", 0, "planner", artifact="spec.md")
        w.write_step_failed("T1", 0, "builder", reason="compile failed")
        entries = _read_entries(self._wal_path())
        self.assertEqual(entries[0]["type"], "step_started")
        self.assertEqual(entries[0]["step_id"], "planner")
        self.assertEqual(entries[1]["type"], "step_done")
        self.assertEqual(entries[1]["artifact"], "spec.md")
        self.assertEqual(entries[2]["type"], "step_failed")
        self.assertEqual(entries[2]["reason"], "compile failed")

    # ── 6. truncate 只保留最后一条 ──────────────────────────────────────────

    def test_truncate_keeps_exactly_one_line(self):
        """truncate 后文件只剩一行。"""
        w = self._writer()
        w.write_checkpoint("T1", 0, "p", "/s")
        w.write_epoch_done("T1", 0, 80)
        w.write_task_done("T1", "success")
        w.truncate()
        entries = _read_entries(self._wal_path())
        self.assertEqual(len(entries), 1)

    def test_truncate_keeps_last_entry(self):
        """truncate 保留的是最后写入的条目（task_done）。"""
        w = self._writer()
        w.write_checkpoint("T1", 0, "p", "/s")
        w.write_task_done("T1", "success")
        w.truncate()
        entry = _read_entries(self._wal_path())[0]
        self.assertEqual(entry["type"], "task_done")


# ── WALReader ─────────────────────────────────────────────────────────────────

class TestWALReader(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def _reader(self) -> WALReader:
        return WALReader(self.ws)

    def _wal_path(self) -> str:
        return os.path.join(self.ws, ".gsd", "wal.jsonl")

    # ── 7. 无 WAL 文件 → None ────────────────────────────────────────────────

    def test_no_wal_file_returns_none(self):
        """WAL 文件不存在时 get_resume_state() 返回 None。"""
        self.assertIsNone(self._reader().get_resume_state())

    # ── 8. 空文件 → None ─────────────────────────────────────────────────────

    def test_empty_file_returns_none(self):
        """WAL 文件为空时返回 None。"""
        os.makedirs(os.path.join(self.ws, ".gsd"), exist_ok=True)
        open(self._wal_path(), "w").close()
        self.assertIsNone(self._reader().get_resume_state())

    # ── 9. 最后一条是 task_done → None ──────────────────────────────────────

    def test_last_entry_task_done_returns_none(self):
        """task_done 为最后一条时表示任务已正常结束，无需恢复。"""
        _write_raw(self._wal_path(), [
            {"seq": 1, "type": "checkpoint", "task_id": "T1", "iteration": 0, "prompt": "p"},
            {"seq": 2, "type": "epoch_done",  "task_id": "T1", "iteration": 0, "score": 90},
            {"seq": 3, "type": "task_done",   "task_id": "T1", "status": "success"},
        ])
        self.assertIsNone(self._reader().get_resume_state())

    # ── 10. 只有 checkpoint → 从 iteration 0 恢复 ───────────────────────────

    def test_checkpoint_only_resumes_at_same_iteration(self):
        """只有 checkpoint（无 epoch_done）→ 从该 iteration 重新执行。"""
        _write_raw(self._wal_path(), [
            {"seq": 1, "type": "checkpoint", "task_id": "T1", "iteration": 2, "prompt": "hello"},
        ])
        state = self._reader().get_resume_state()
        self.assertIsNotNone(state)
        self.assertEqual(state["iteration"], 2)

    # ── 11. checkpoint + epoch_done(同轮) → 从 iteration+1 恢复 ─────────────

    def test_epoch_done_advances_iteration(self):
        """checkpoint 0 + epoch_done 0 → 该轮已完成，从 iteration 1 恢复。"""
        _write_raw(self._wal_path(), [
            {"seq": 1, "type": "checkpoint", "task_id": "T1", "iteration": 0, "prompt": "p"},
            {"seq": 2, "type": "epoch_done",  "task_id": "T1", "iteration": 0, "score": 75},
        ])
        state = self._reader().get_resume_state()
        self.assertEqual(state["iteration"], 1)

    # ── 12. 多个 checkpoint，只用最后一条 ───────────────────────────────────

    def test_uses_last_checkpoint(self):
        """有多条 checkpoint，取最后一条作为恢复基准。"""
        _write_raw(self._wal_path(), [
            {"seq": 1, "type": "checkpoint", "task_id": "T1", "iteration": 0, "prompt": "p0"},
            {"seq": 2, "type": "epoch_done",  "task_id": "T1", "iteration": 0, "score": 60},
            {"seq": 3, "type": "checkpoint", "task_id": "T1", "iteration": 1, "prompt": "p1"},
        ])
        state = self._reader().get_resume_state()
        # iteration 1 没有 epoch_done → 从 1 恢复
        self.assertEqual(state["iteration"], 1)
        self.assertEqual(state["prompt"], "p1")

    def test_last_checkpoint_with_epoch_done_advances(self):
        """最后一条 checkpoint 的轮次已有 epoch_done → 从 iteration+1 恢复。"""
        _write_raw(self._wal_path(), [
            {"seq": 1, "type": "checkpoint", "task_id": "T1", "iteration": 0, "prompt": "p0"},
            {"seq": 2, "type": "epoch_done",  "task_id": "T1", "iteration": 0, "score": 60},
            {"seq": 3, "type": "checkpoint", "task_id": "T1", "iteration": 1, "prompt": "p1"},
            {"seq": 4, "type": "epoch_done",  "task_id": "T1", "iteration": 1, "score": 80},
        ])
        state = self._reader().get_resume_state()
        self.assertEqual(state["iteration"], 2)

    # ── 13. 恢复状态包含正确字段 ─────────────────────────────────────────────

    def test_resume_state_has_iteration_prompt_task_id(self):
        """恢复状态字典包含 iteration / prompt / task_id。"""
        _write_raw(self._wal_path(), [
            {"seq": 1, "type": "checkpoint", "task_id": "US-007", "iteration": 3, "prompt": "fix bug"},
        ])
        state = self._reader().get_resume_state()
        self.assertIn("iteration", state)
        self.assertIn("prompt", state)
        self.assertIn("task_id", state)
        self.assertEqual(state["task_id"], "US-007")
        self.assertEqual(state["prompt"], "fix bug")

    # ── 14/15/16. is_task_completed ──────────────────────────────────────────

    def test_is_task_completed_false_when_no_file(self):
        """无 WAL 文件 → is_task_completed() 返回 False。"""
        self.assertFalse(self._reader().is_task_completed())

    def test_is_task_completed_false_for_empty_wal(self):
        os.makedirs(os.path.join(self.ws, ".gsd"), exist_ok=True)
        open(self._wal_path(), "w").close()

        self.assertFalse(self._reader().is_task_completed())

    def test_is_task_completed_false_for_non_terminal_events(self):
        _write_raw(self._wal_path(), [
            {"seq": 1, "type": "artifact_event", "task_id": "T1", "path": "app.py"},
        ])

        self.assertFalse(self._reader().is_task_completed())

    def test_is_task_completed_true_when_task_done_present(self):
        """WAL 最后一条是 task_done → 任务已完成，返回 True。"""
        _write_raw(self._wal_path(), [
            {"seq": 1, "type": "task_done", "task_id": "T1", "status": "success"},
        ])
        self.assertTrue(self._reader().is_task_completed())

    def test_is_task_completed_false_when_checkpoint_only(self):
        """WAL 只有 checkpoint（任务中途崩溃）→ 未完成，返回 False。"""
        _write_raw(self._wal_path(), [
            {"seq": 1, "type": "checkpoint", "task_id": "T1", "iteration": 0, "prompt": "p"},
        ])
        self.assertFalse(self._reader().is_task_completed())

    # ── 17. 损坏行静默跳过 ──────────────────────────────────────────────────

    def test_corrupted_lines_silently_skipped(self):
        """包含非 JSON 行时，Reader 不应崩溃，正常解析有效行。"""
        os.makedirs(os.path.join(self.ws, ".gsd"), exist_ok=True)
        with open(self._wal_path(), "w", encoding="utf-8") as f:
            f.write("NOT_JSON_AT_ALL\n")
            f.write(json.dumps({"seq": 1, "type": "checkpoint", "task_id": "T1",
                                 "iteration": 0, "prompt": "p"}) + "\n")
            f.write("{broken json\n")
        # 不应抛出异常
        state = self._reader().get_resume_state()
        self.assertIsNotNone(state)
        self.assertEqual(state["iteration"], 0)

    def test_contract_gate_and_artifact_entries_are_recorded(self):
        w = WALWriter(self.ws)

        w.write_contract_snapshot("T1", 0, "contract-1", artifact=".gsd/plans/T1/iteration-0-contract.json", trace_id="tr-1")
        w.write_gate_snapshot("T1", 0, "compile_gate", "passed", trace_id="tr-1")
        w.write_artifact_event("T1", 0, "file_change", "app.py", trace_id="tr-1")

        entries = _read_entries(self._wal_path())
        self.assertEqual([e["type"] for e in entries], ["contract_snapshot", "gate_snapshot", "artifact_event"])
        self.assertEqual(entries[0]["contract_id"], "contract-1")
        self.assertEqual(self._reader().get_artifact_events("tr-1")[0]["path"], "app.py")


if __name__ == "__main__":
    unittest.main()
