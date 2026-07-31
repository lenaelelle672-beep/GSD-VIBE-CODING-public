"""
GSD Metrics Collector — 结构化指标采集引擎 [P3-4.1]

职责：采集每次任务的关键指标，持久化到 metrics.jsonl（每行一条 JSON）。
支持后续 Dashboard 可视化和趋势分析。
[C-2] 新增 Prometheus 指标导出：若安装了 prometheus_client 则暴露 Counter/Gauge，否则优雅降级。
"""

import os
import json
import time
import logging
from typing import Dict, Optional

logger = logging.getLogger("MetricsCollector")

# [C-2] Prometheus 可选依赖：未安装时降级为 no-op
try:
    from prometheus_client import Counter, Gauge, Histogram, CollectorRegistry, generate_latest, CONTENT_TYPE_LATEST
    _PROM_REGISTRY = CollectorRegistry()
    _prom_tasks_total   = Counter("gsd_tasks_total",   "Total GSD tasks",          ["status"],           registry=_PROM_REGISTRY)
    _prom_tokens_total  = Counter("gsd_tokens_total",  "Total LLM tokens consumed",                       registry=_PROM_REGISTRY)
    _prom_score         = Gauge(  "gsd_evaluator_score","Last evaluator score",                            registry=_PROM_REGISTRY)
    _prom_duration      = Histogram("gsd_task_duration_seconds", "Task duration",
                                    buckets=[30, 60, 120, 300, 600, 1200, 1800],  registry=_PROM_REGISTRY)
    _prom_l4_blocks     = Counter("gsd_l4_syntax_blocks", "L4 syntax blocks fired",                       registry=_PROM_REGISTRY)
    PROMETHEUS_AVAILABLE = True
    logger.info("📊 [C-2] Prometheus 指标导出已激活")
except ImportError:
    PROMETHEUS_AVAILABLE = False
    logger.debug("📊 [C-2] prometheus_client 未安装，指标导出降级为 JSONL only")


def get_prometheus_metrics() -> bytes:
    """返回 Prometheus text format 字节串，供 /metrics 端点使用。"""
    if not PROMETHEUS_AVAILABLE:
        return b"# prometheus_client not installed\n"
    return generate_latest(_PROM_REGISTRY)


def get_prometheus_content_type() -> str:
    if not PROMETHEUS_AVAILABLE:
        return "text/plain"
    return CONTENT_TYPE_LATEST


class MetricsCollector:
    """
    任务级指标采集器。
    每次 Sprint 任务开始时 start()，结束时 finish()，自动写入 metrics.jsonl。
    """

    def __init__(self, metrics_dir: str = None):
        self.metrics_dir = metrics_dir or os.path.join(
            os.path.dirname(__file__), "../../metrics"
        )
        os.makedirs(self.metrics_dir, exist_ok=True)
        self.metrics_file = os.path.join(self.metrics_dir, "metrics.jsonl")
        self._current: Optional[Dict] = None

    def start(self, task_id: str, project: str = "", prompt: str = ""):
        """开始一次任务指标采集。"""
        self._current = {
            "task_id": task_id,
            "project": project,
            "prompt_preview": prompt[:200],
            "start_time": time.time(),
            "start_iso": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "end_time": None,
            "duration_seconds": 0,
            # 防御阵列命中统计
            "l2_tool_calling_hits": 0,
            "l2_5_self_heal_hits": 0,
            "l3a_regex_hits": 0,
            "l3b_local_reshape_hits": 0,
            "l4_syntax_blocks": 0,
            # 文件操作统计
            "files_created": 0,
            "files_modified": 0,
            "files_deleted": 0,
            # LLM 统计
            "total_tokens": 0,
            "api_calls": 0,
            "api_errors": 0,
            "models_used": {},
            # 评估统计
            "evaluator_score": 0,
            "ac_total": 0,
            "ac_passed": 0,
            "ac_degraded": 0,
            # 状态
            "status": "running",
            "error_message": "",
        }
        logger.info(f"📊 [Metrics] 开始采集: {task_id}")

    def record(self, key: str, value=None, increment: int = 1):
        """记录单个指标。如果 value 为 None，则自增 increment。"""
        if not self._current:
            return
        if value is not None:
            self._current[key] = value
        elif key in self._current and isinstance(self._current[key], (int, float)):
            self._current[key] += increment

    def merge_llm_usage(self, usage_report: dict):
        """合并 LLMRouter 的使用报告。"""
        if not self._current:
            return
        self._current["total_tokens"] = usage_report.get("total_tokens", 0)
        self._current["api_calls"] = usage_report.get("api_calls", 0)
        self._current["api_errors"] = usage_report.get("api_errors", 0)
        self._current["models_used"] = usage_report.get("models_used", {})

    def finish(self, status: str = "SUCCESS", error_message: str = ""):
        """结束采集并写入 metrics.jsonl。"""
        if not self._current:
            return
        self._current["end_time"] = time.time()
        self._current["duration_seconds"] = round(
            self._current["end_time"] - self._current["start_time"], 1
        )
        self._current["status"] = status
        self._current["error_message"] = error_message

        try:
            with open(self.metrics_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(self._current, ensure_ascii=False) + "\n")
            logger.info(
                f"📊 [Metrics] 已记录: {self._current['task_id']} | "
                f"{status} | {self._current['duration_seconds']}s | "
                f"{self._current['total_tokens']} tokens"
            )
        except Exception as e:
            logger.error(f"❌ [Metrics] 写入失败: {e}")

        # [C-2] 同步更新 Prometheus 指标
        if PROMETHEUS_AVAILABLE:
            try:
                _prom_tasks_total.labels(status=status).inc()
                _prom_tokens_total.inc(self._current.get("total_tokens", 0))
                _prom_score.set(self._current.get("evaluator_score", 0))
                _prom_duration.observe(self._current.get("duration_seconds", 0))
                _prom_l4_blocks.inc(self._current.get("l4_syntax_blocks", 0))
            except Exception:
                pass

        result = self._current
        self._current = None
        return result

    def get_recent(self, n: int = 10) -> list:
        """读取最近 n 条指标记录。"""
        if not os.path.exists(self.metrics_file):
            return []
        try:
            with open(self.metrics_file, "r", encoding="utf-8") as f:
                lines = f.readlines()
            records = []
            for line in lines[-n:]:
                try:
                    records.append(json.loads(line.strip()))
                except json.JSONDecodeError:
                    pass
            return records
        except Exception:
            return []

    def get_summary(self) -> dict:
        """获取全局汇总统计。"""
        records = self.get_recent(n=9999)
        if not records:
            return {"total_tasks": 0}
        success = [r for r in records if r.get("status") == "SUCCESS"]
        return {
            "total_tasks": len(records),
            "success_count": len(success),
            "fail_count": len(records) - len(success),
            "success_rate": f"{len(success)/len(records)*100:.1f}%",
            "total_tokens": sum(r.get("total_tokens", 0) for r in records),
            "avg_duration": f"{sum(r.get('duration_seconds', 0) for r in records) / len(records):.0f}s",
            "total_l4_blocks": sum(r.get("l4_syntax_blocks", 0) for r in records),
        }
