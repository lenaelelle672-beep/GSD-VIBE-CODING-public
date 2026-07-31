"""
VIB Coding Harness — LanceDB Vector Memory (M-2 升级版)

持久化长久记忆引擎 (Long-term Persistent Memory)。
使用本地 LanceDB 向量数据库 + Sentence Embedding 实现真正的语义搜索。

核心能力：
  1. 将历史开发经验（Bug 反思、架构决策理由）嵌入向量并持久化
  2. 新任务启动前，语义检索相关历史知识辅助 Planner 做决策
  3. Sprint 完成后自动归档本轮总结（形成可回溯的知识资产）

注意：当 `lancedb` 与 `sentence-transformers` 未安装时，自动降级为关键词搜索模式。
"""

import os
import json
import logging
import hashlib
from typing import List, Dict, Optional
from datetime import datetime


class LanceDBMemory:
    """
    持久化语义记忆引擎。
    优先使用 LanceDB + SentenceTransformer 做真实向量检索。
    若依赖不可用，降级为基于 JSON 文件的关键词搜索。
    """

    # Valid error_type values for record_error_pattern()
    VALID_ERROR_TYPES = {
        "read_loop", "cmd_loop", "replace_mismatch", "syntax_error_loop",
        "read_only_streak", "file_edit_loop",
    }

    def __init__(self, db_path: str = "./.lancedb", embedding_model: str = "all-MiniLM-L6-v2"):
        self.db_path = db_path
        self.embedding_model_name = embedding_model
        self.logger = logging.getLogger("LanceDB-Memory")

        self._db = None
        self._table = None
        self._error_table = None
        self._embedder = None
        self._use_vector_mode = False

        # 降级存储路径
        self._fallback_path = os.path.join(db_path, "knowledge_store.json")
        self._error_fallback_path = os.path.join(db_path, "error_patterns_store.json")

        self._try_init_vector_mode()

    def _try_init_vector_mode(self):
        """尝试加载 LanceDB + SentenceTransformer。失败则降级。"""
        try:
            import lancedb
            from sentence_transformers import SentenceTransformer

            os.makedirs(self.db_path, exist_ok=True)
            self._db = lancedb.connect(self.db_path)
            self._embedder = SentenceTransformer(self.embedding_model_name)
            self._use_vector_mode = True
            self.logger.info(f"✅ 向量模式激活：LanceDB @ {self.db_path}, Embedding: {self.embedding_model_name}")

            # 检查或创建 knowledge 表
            if "knowledge" in self._db.table_names():
                self._table = self._db.open_table("knowledge")
                self.logger.info(f"📦 knowledge 表已加载 ({self._table.count_rows()} 条记录)。")
            else:
                # 表将在 persist_sprint_experience() 首次写入时自动创建
                self._table = None
                self.logger.info("📦 knowledge 表尚未创建，将在首次写入时初始化。")

            # 检查或创建 error_patterns 表
            if "error_patterns" in self._db.table_names():
                self._error_table = self._db.open_table("error_patterns")
                self.logger.info(f"📦 error_patterns 表已加载 ({self._error_table.count_rows()} 条记录)。")
            else:
                self._error_table = None
                self.logger.info("📦 error_patterns 表尚未创建，将在首次写入时初始化。")

        except Exception as e:
            self._use_vector_mode = False
            self.logger.warning(
                f"⚠️ 向量记忆不可用 ({type(e).__name__}: {e})，降级为关键词搜索模式。"
            )
            os.makedirs(self.db_path, exist_ok=True)

    def _fallback_load(self) -> List[Dict]:
        """从 JSON 文件加载降级存储。"""
        if os.path.exists(self._fallback_path):
            try:
                with open(self._fallback_path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                return []
        return []

    def _fallback_save(self, records: List[Dict]):
        """保存到 JSON 文件降级存储。"""
        with open(self._fallback_path, "w", encoding="utf-8") as f:
            json.dump(records, f, ensure_ascii=False, indent=2)

    def _error_fallback_load(self) -> List[Dict]:
        """从 JSON 文件加载 error_patterns 降级存储。"""
        if os.path.exists(self._error_fallback_path):
            try:
                with open(self._error_fallback_path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                return []
        return []

    def _error_fallback_save(self, records: List[Dict]):
        """保存 error_patterns 到 JSON 文件降级存储。"""
        os.makedirs(os.path.dirname(self._error_fallback_path), exist_ok=True)
        with open(self._error_fallback_path, "w", encoding="utf-8") as f:
            json.dump(records, f, ensure_ascii=False, indent=2)

    # ──────────────────────────────────────────────
    # 核心 API：语义检索
    # ──────────────────────────────────────────────
    def semantic_search_ki(self, task_prompt: str, top_k: int = 3) -> str:
        """
        供 Planner / Orchestrator 在宏观层调度。
        在执行新任务前，语义检索历史上是否处理过相同的需求并抽取过去有效的方案。
        """
        self.logger.info(f"🔍 语义检索: '{task_prompt[:30]}...'")

        if self._use_vector_mode and self._table is not None:
            # 真实向量检索
            try:
                query_vec = self._embedder.encode(task_prompt).tolist()
                results = self._table.search(query_vec).limit(top_k).to_pandas()

                if results.empty:
                    return self._empty_recall_message()

                recall_parts = ["[LONG-TERM KNOWLEDGE RECALL — 向量语义检索]\n"]
                for _, row in results.iterrows():
                    recall_parts.append(f"- [{row.get('timestamp', '?')}] {row.get('content', '无内容')}")
                return "\n".join(recall_parts)
            except Exception as e:
                self.logger.warning(f"向量检索异常: {e}，降级到关键词模式。")

        # 降级：关键词搜索
        records = self._fallback_load()
        if not records:
            return self._empty_recall_message()

        # 简单关键词匹配
        keywords = task_prompt.lower().split()[:10]
        scored = []
        for rec in records:
            content = rec.get("content", "").lower()
            score = sum(1 for kw in keywords if kw in content)
            if score > 0:
                scored.append((score, rec))

        scored.sort(key=lambda x: -x[0])
        top_results = scored[:top_k]

        if not top_results:
            return self._empty_recall_message()

        recall_parts = ["[LONG-TERM KNOWLEDGE RECALL — 关键词降级检索]\n"]
        for score, rec in top_results:
            recall_parts.append(f"- [{rec.get('timestamp', '?')}] (相关度:{score}) {rec.get('content', '')[:200]}")
        return "\n".join(recall_parts)

    def _empty_recall_message(self) -> str:
        return (
            "[LONG-TERM KNOWLEDGE RECALL]\n"
            "未找到相关历史经验。Agent 将基于 zero-shot 能力执行任务。"
        )

    # ──────────────────────────────────────────────
    # 核心 API：经验存档
    # ──────────────────────────────────────────────
    def persist_sprint_experience(self, spec: str, outcome: str, tags: Optional[List[str]] = None):
        """
        Sprint 结束时，提炼出结题报告并存入向量数据库或降级存储。
        这是知识资产积累的核心入口。
        """
        content = f"[SPEC] {spec[:200]}\n[OUTCOME] {outcome[:500]}"
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        record_id = hashlib.md5(content.encode()).hexdigest()[:12]

        if self._use_vector_mode and self._embedder is not None:
            try:
                import pyarrow as pa
                vector = self._embedder.encode(content).tolist()

                data = [{
                    "id": record_id,
                    "content": content,
                    "timestamp": timestamp,
                    "tags": ",".join(tags or []),
                    "vector": vector
                }]

                if self._table is None:
                    self._table = self._db.create_table("knowledge", data)
                else:
                    self._table.add(data)

                self.logger.info(f"✅ 经验已向量化并存入 LanceDB (id={record_id})。")
                return
            except Exception as e:
                self.logger.warning(f"向量存储异常: {e}，降级到 JSON。")

        # 降级存储
        records = self._fallback_load()
        records.append({
            "id": record_id,
            "content": content,
            "timestamp": timestamp,
            "tags": tags or []
        })
        self._fallback_save(records)
        self.logger.info(f"📁 经验已存入降级 JSON 存储 (id={record_id})。")

    # ──────────────────────────────────────────────
    # 核心 API：Error Pattern Self-Learning
    # ──────────────────────────────────────────────
    def record_error_pattern(
        self,
        error_type: str,
        tool_name: str,
        trigger_condition: str,
        resolution: str,
        file_pattern: str = "",
        context_snippet: str = "",
    ):
        """
        Record a loop/error pattern occurrence. If an identical error_type + file_pattern
        already exists, increment its counters; otherwise create a new entry.

        Args:
            error_type: One of VALID_ERROR_TYPES (read_loop, cmd_loop, etc.)
            tool_name: Tool that triggered (read_file, run_cmd, replace, etc.)
            trigger_condition: What threshold was hit (e.g. "read_count>=5")
            resolution: What happened (forced_exit, blocked, auto_recover, etc.)
            file_pattern: File path or pattern involved
            context_snippet: Surrounding context for embedding
        """
        if error_type not in self.VALID_ERROR_TYPES:
            self.logger.warning(f"⚠️ 无效 error_type '{error_type}'，跳过记录。")
            return

        now = datetime.now()
        timestamp = now.strftime("%Y-%m-%d %H:%M")
        timestamp_float = now.timestamp()

        # Build a unique key for dedup: error_type + file_pattern
        dedup_key = hashlib.md5(f"{error_type}:{file_pattern}".encode()).hexdigest()[:12]

        if self._use_vector_mode and self._embedder is not None:
            try:
                import pyarrow as pa
                vector = self._embedder.encode(context_snippet or f"{error_type} {tool_name} {trigger_condition}").tolist()

                # Try to find and update existing pattern
                if self._error_table is not None:
                    try:
                        import pandas as pd
                        existing = self._error_table.to_pandas()
                        mask = existing["id"] == dedup_key
                        if mask.any():
                            idx = existing.index[mask][0]
                            existing.at[idx, "success_count"] = int(existing.at[idx, "success_count"]) + (
                                1 if resolution == "auto_recover" else 0
                            )
                            existing.at[idx, "fail_count"] = int(existing.at[idx, "fail_count"]) + (
                                1 if resolution in ("forced_exit", "blocked") else 0
                            )
                            existing.at[idx, "last_seen"] = timestamp
                            existing.at[idx, "timestamp"] = timestamp_float
                            existing.at[idx, "context_snippet"] = context_snippet[:500]
                            existing.at[idx, "vector"] = vector
                            self._error_table.delete(f"id = '{dedup_key}'")
                            self._error_table.add(existing[mask].to_dict("records"))
                            self.logger.debug(f"🔄 error_pattern 已更新 (id={dedup_key})。")
                            return
                    except Exception as e:
                        self.logger.debug(f"error_pattern 更新异常，将添加新记录: {e}")

                data = [{
                    "id": dedup_key,
                    "error_type": error_type,
                    "tool_name": tool_name,
                    "trigger_condition": trigger_condition,
                    "resolution": resolution,
                    "file_pattern": file_pattern[:500],
                    "success_count": 1 if resolution == "auto_recover" else 0,
                    "fail_count": 1 if resolution in ("forced_exit", "blocked") else 0,
                    "last_seen": timestamp,
                    "context_snippet": context_snippet[:500],
                    "vector": vector,
                    "timestamp": timestamp_float,
                }]

                if self._error_table is None:
                    self._error_table = self._db.create_table("error_patterns", data)
                else:
                    self._error_table.add(data)

                self.logger.info(f"✅ error_pattern 已记录 (id={dedup_key}, type={error_type})。")
                return
            except Exception as e:
                self.logger.warning(f"error_pattern 向量存储异常: {e}，降级到 JSON。")

        # 降级：JSON 存储
        records = self._error_fallback_load()
        existing_idx = None
        for i, rec in enumerate(records):
            if rec.get("id") == dedup_key:
                existing_idx = i
                break

        if existing_idx is not None:
            rec = records[existing_idx]
            rec["success_count"] = int(rec.get("success_count", 0)) + (
                1 if resolution == "auto_recover" else 0
            )
            rec["fail_count"] = int(rec.get("fail_count", 0)) + (
                1 if resolution in ("forced_exit", "blocked") else 0
            )
            rec["last_seen"] = timestamp
            rec["trigger_condition"] = trigger_condition
            rec["resolution"] = resolution
            rec["context_snippet"] = context_snippet[:500]
            rec["timestamp"] = timestamp_float
        else:
            records.append({
                "id": dedup_key,
                "error_type": error_type,
                "tool_name": tool_name,
                "trigger_condition": trigger_condition,
                "resolution": resolution,
                "file_pattern": file_pattern[:500],
                "success_count": 1 if resolution == "auto_recover" else 0,
                "fail_count": 1 if resolution in ("forced_exit", "blocked") else 0,
                "last_seen": timestamp,
                "context_snippet": context_snippet[:500],
                "timestamp": timestamp_float,
            })

        self._error_fallback_save(records)
        self.logger.info(f"📁 error_pattern 已存入降级 JSON (id={dedup_key}, type={error_type})。")

    def query_error_patterns(
        self,
        error_type: Optional[str] = None,
        file_pattern: Optional[str] = None,
        limit: int = 10,
    ) -> List[Dict]:
        """
        Query error patterns, optionally filtered by error_type and/or file_pattern.
        Returns records sorted by recency (timestamp descending).
        """
        records = self._load_all_error_records()
        if not records:
            return []

        filtered = records
        if error_type:
            filtered = [r for r in filtered if r.get("error_type") == error_type]
        if file_pattern:
            filtered = [
                r for r in filtered
                if file_pattern.lower() in (r.get("file_pattern", "") or "").lower()
            ]

        # Sort by timestamp descending
        filtered.sort(key=lambda x: float(x.get("timestamp", 0)), reverse=True)
        return filtered[:limit]

    def get_error_pattern_stats(self) -> Dict:
        """
        Return aggregated error pattern statistics:
        - success_rate by error_type
        - top failure modes (error_type + trigger_condition combinations)
        - total patterns tracked
        """
        records = self._load_all_error_records()
        if not records:
            return {
                "total_patterns": 0,
                "success_rate_by_type": {},
                "top_failure_modes": [],
            }

        # Aggregate success_rate by error_type
        type_stats: Dict[str, Dict[str, int]] = {}
        for rec in records:
            et = rec.get("error_type", "unknown")
            if et not in type_stats:
                type_stats[et] = {"success": 0, "fail": 0}
            type_stats[et]["success"] += int(rec.get("success_count", 0))
            type_stats[et]["fail"] += int(rec.get("fail_count", 0))

        success_rate_by_type = {}
        for et, counts in type_stats.items():
            total = counts["success"] + counts["fail"]
            success_rate_by_type[et] = (counts["success"] / total * 100) if total > 0 else 0.0

        # Top failure modes: sorted by fail_count desc
        failure_modes = sorted(
            records,
            key=lambda x: int(x.get("fail_count", 0)),
            reverse=True,
        )[:5]
        top_failure_modes = [
            {
                "error_type": fm.get("error_type"),
                "trigger_condition": fm.get("trigger_condition"),
                "file_pattern": fm.get("file_pattern", ""),
                "fail_count": int(fm.get("fail_count", 0)),
            }
            for fm in failure_modes
            if int(fm.get("fail_count", 0)) > 0
        ]

        # Overall success rate
        total_success = sum(c["success"] for c in type_stats.values())
        total_fail = sum(c["fail"] for c in type_stats.values())
        total_all = total_success + total_fail

        return {
            "total_patterns": len(records),
            "total_success": total_success,
            "total_fail": total_fail,
            "total_observations": total_all,
            "overall_success_rate": (total_success / total_all * 100) if total_all > 0 else 0.0,
            "success_rate_by_type": success_rate_by_type,
            "top_failure_modes": top_failure_modes,
        }

    def get_adaptive_threshold(self, error_type: str, default_value: int) -> int:
        """
        Return a suggested threshold based on historical success rates.
        If the error type has a high failure rate, return a lower (stricter) threshold.
        If the error type has a high success rate, return a higher (more lenient) threshold.
        If no data, return the default_value unchanged.

        Adjustment formula:
          - rate < 30% → reduce by 20% (stricter)
          - rate 30-70% → keep default
          - rate > 70% → increase by 15% (more lenient)
        """
        stats = self.get_error_pattern_stats()
        rate = stats["success_rate_by_type"].get(error_type)
        if rate is None:
            return default_value

        if rate < 30.0:
            return max(2, int(default_value * 0.8))
        elif rate > 70.0:
            return int(default_value * 1.15)
        else:
            return default_value

    def _load_all_error_records(self) -> List[Dict]:
        """Load all error pattern records from LanceDB or JSON fallback."""
        if self._use_vector_mode and self._error_table is not None:
            try:
                import pandas as pd
                df = self._error_table.to_pandas()
                return df.to_dict("records")
            except Exception as e:
                self.logger.debug(f"error_pattern LanceDB 读取异常，降级 JSON: {e}")

        return self._error_fallback_load()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s:%(name)s:%(message)s")
    mem = LanceDBMemory(db_path="./.lancedb_test")
    mem.persist_sprint_experience(
        spec="重构 Evaluator 的测试沙盒机制",
        outcome="成功引入 subprocess 调用 pytest/vitest，并实现了 Trace 降噪器",
        tags=["evaluator", "testing", "sandbox"]
    )
    result = mem.semantic_search_ki("测试沙盒")
    print(result)
