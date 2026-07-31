"""
Unit tests for C-5 SBFL + C-2 Prometheus Metrics — no LLM calls, no network.

Coverage:
  SBFL (_sbfl_from_pytest_output):
    1.  无 FAILED 关键字 → 返回空字符串
    2.  标准 traceback 格式解析（File "path.py", line N）
    3.  简短 pytest 格式解析（path.py:N: XxxError）
    4.  site-packages 路径过滤
    5.  _pytest 内部路径过滤
    6.  pluggy 内部路径过滤
    7.  频率排序：命中次数多的排在前面
    8.  最多返回 5 个位置
    9.  结果含 Builder 提示行
    10. 标准 + 简短两种格式混合解析
    11. 同一文件不同行分开计数
    12. 输出格式含 C-5 标签头

  Prometheus Metrics (C-2):
    13. get_prometheus_metrics() 返回 bytes
    14. get_prometheus_content_type() 返回 str
    15. MetricsCollector.finish() 不抛出异常（Prometheus 可选依赖）
    16. PROMETHEUS_AVAILABLE 为 False 时返回占位内容
"""
import os
import sys
import unittest
from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from agents.evaluator import GsdEvaluator


# ── helpers ────────────────────────────────────────────────────────────────────

def make_evaluator() -> GsdEvaluator:
    return GsdEvaluator(workspace_path="/tmp/test_eval_ws")


# 典型 pytest 标准 traceback 片段
_STANDARD_TRACEBACK = """\
FAILED tests/test_user.py::test_create - AssertionError
FAILED tests/test_auth.py::test_login - ValueError

  File "src/user_service.py", line 42, in create_user
    assert user.name
  File "src/user_service.py", line 42, in create_user
    assert user.name
  File "src/auth_handler.py", line 17, in login
    raise ValueError("bad token")
  File "/usr/lib/python3.14/site-packages/pytest/runner.py", line 99, in call
    result = func()
  File "/usr/lib/python3.14/_pytest/python.py", line 184, in runtest
    self.ihook.pytest_pyfunc_call(pyfuncitem=self)
"""

# 典型 pytest 简短格式
_SHORT_TRACEBACK = """\
FAILED tests/test_order.py::test_submit
src/order_service.py:88: AssertionError
src/order_service.py:88: AssertionError
src/payment.py:55: ValueError
"""

# 混合格式
_MIXED_TRACEBACK = """\
FAILED tests/test_foo.py::test_bar
  File "src/foo.py", line 10, in bar
    assert x
src/baz.py:99: AssertionError
"""


# ── C-5 SBFL ──────────────────────────────────────────────────────────────────

class TestSBFL(unittest.TestCase):

    def setUp(self):
        self.ev = make_evaluator()

    # ── 1. 无 FAILED → 空字符串 ──────────────────────────────────────────────

    def test_no_failed_keyword_returns_empty(self):
        """输出中没有 FAILED/failed 关键字时，直接返回空字符串。"""
        result = self.ev._sbfl_from_pytest_output("All tests passed. 3 passed in 0.5s")
        self.assertEqual(result, "")

    def test_empty_output_returns_empty(self):
        """空字符串输入返回空字符串。"""
        self.assertEqual(self.ev._sbfl_from_pytest_output(""), "")

    # ── 2. 标准 traceback 格式解析 ───────────────────────────────────────────

    def test_standard_traceback_file_line_parsed(self):
        """标准 `File "path.py", line N` 格式的文件名和行号被正确提取。"""
        result = self.ev._sbfl_from_pytest_output(_STANDARD_TRACEBACK)
        self.assertIn("user_service.py:42", result)

    def test_standard_traceback_auth_handler_parsed(self):
        """auth_handler.py:17 出现一次，应在结果中出现。"""
        result = self.ev._sbfl_from_pytest_output(_STANDARD_TRACEBACK)
        self.assertIn("auth_handler.py:17", result)

    # ── 3. 简短 pytest 格式解析 ──────────────────────────────────────────────

    def test_short_format_parsed(self):
        """`src/order_service.py:88: AssertionError` 格式被解析出 order_service.py:88。"""
        result = self.ev._sbfl_from_pytest_output(_SHORT_TRACEBACK)
        self.assertIn("order_service.py:88", result)

    def test_short_format_payment_parsed(self):
        """payment.py:55 在简短格式中被解析。"""
        result = self.ev._sbfl_from_pytest_output(_SHORT_TRACEBACK)
        self.assertIn("payment.py:55", result)

    # ── 4/5/6. 过滤框架内部路径 ──────────────────────────────────────────────

    def test_site_packages_filtered_out(self):
        """site-packages 路径不应出现在结果中。"""
        result = self.ev._sbfl_from_pytest_output(_STANDARD_TRACEBACK)
        self.assertNotIn("runner.py", result)

    def test_pytest_internals_filtered_out(self):
        """_pytest 内部路径不应出现在结果中。"""
        result = self.ev._sbfl_from_pytest_output(_STANDARD_TRACEBACK)
        self.assertNotIn("python.py:184", result)

    def test_pluggy_filtered_out(self):
        """pluggy 路径不应出现在结果中。"""
        trace = "FAILED t.py::t\n  File \"/site-packages/pluggy/hooks.py\", line 9, in x\n"
        result = self.ev._sbfl_from_pytest_output(trace)
        self.assertNotIn("hooks.py", result)

    # ── 7. 频率排序 ──────────────────────────────────────────────────────────

    def test_frequency_ordering_high_first(self):
        """命中次数最多的位置排在最前面。"""
        # user_service.py:42 出现 2 次，auth_handler.py:17 出现 1 次
        result = self.ev._sbfl_from_pytest_output(_STANDARD_TRACEBACK)
        pos_user = result.find("user_service.py:42")
        pos_auth = result.find("auth_handler.py:17")
        self.assertGreater(pos_auth, pos_user,
                           "user_service.py:42 (2 hits) 应排在 auth_handler.py:17 (1 hit) 前面")

    def test_short_format_frequency(self):
        """order_service.py:88 出现 2 次，排在 payment.py:55 (1 次) 前面。"""
        result = self.ev._sbfl_from_pytest_output(_SHORT_TRACEBACK)
        pos_order = result.find("order_service.py:88")
        pos_pay = result.find("payment.py:55")
        self.assertGreater(pos_pay, pos_order)

    # ── 8. Top-5 限制 ────────────────────────────────────────────────────────

    def test_top_5_limit(self):
        """结果中最多只有 5 个 '•' 条目。"""
        # 构造 10 个不同位置的 traceback
        lines = ["FAILED tests/t.py::test_x\n"]
        for i in range(10):
            lines.append(f'  File "src/file_{i}.py", line {i+1}, in func\n')
        trace = "".join(lines)
        result = self.ev._sbfl_from_pytest_output(trace)
        bullet_count = result.count("•")
        self.assertLessEqual(bullet_count, 5)

    # ── 9. 含 Builder 提示行 ─────────────────────────────────────────────────

    def test_result_contains_builder_hint(self):
        """结果末尾有引导 Builder 优先修复的提示文字。"""
        result = self.ev._sbfl_from_pytest_output(_STANDARD_TRACEBACK)
        self.assertIn("Builder", result)

    # ── 10. 混合格式 ──────────────────────────────────────────────────────────

    def test_mixed_format_both_parsed(self):
        """标准和简短格式混合时，两种来源都被解析。"""
        result = self.ev._sbfl_from_pytest_output(_MIXED_TRACEBACK)
        self.assertIn("foo.py:10", result)
        self.assertIn("baz.py:99", result)

    # ── 11. 同一文件不同行分开计数 ───────────────────────────────────────────

    def test_different_lines_same_file_counted_separately(self):
        """同一文件的不同行号算不同位置，不合并计数。"""
        trace = (
            "FAILED t.py::t\n"
            '  File "src/svc.py", line 10, in f\n'
            '  File "src/svc.py", line 20, in g\n'
        )
        result = self.ev._sbfl_from_pytest_output(trace)
        self.assertIn("svc.py:10", result)
        self.assertIn("svc.py:20", result)

    # ── 12. 结果含 C-5 标签头 ─────────────────────────────────────────────────

    def test_output_contains_c5_header(self):
        """输出必须包含 C-5 标签，方便日志中 grep 定位。"""
        result = self.ev._sbfl_from_pytest_output(_STANDARD_TRACEBACK)
        self.assertIn("C-5", result)


# ── C-2 Prometheus Metrics ────────────────────────────────────────────────────

class TestPrometheusMetrics(unittest.TestCase):

    # ── 13. get_prometheus_metrics() 返回 bytes ──────────────────────────────

    def test_get_metrics_returns_bytes(self):
        """get_prometheus_metrics() 无论是否安装 prometheus_client，都返回 bytes。"""
        from utils.metrics_collector import get_prometheus_metrics
        result = get_prometheus_metrics()
        self.assertIsInstance(result, bytes)

    # ── 14. get_prometheus_content_type() 返回 str ───────────────────────────

    def test_get_content_type_returns_str(self):
        """get_prometheus_content_type() 返回非空字符串。"""
        from utils.metrics_collector import get_prometheus_content_type
        ct = get_prometheus_content_type()
        self.assertIsInstance(ct, str)
        self.assertTrue(len(ct) > 0)

    # ── 15. MetricsCollector.finish() 不崩溃 ────────────────────────────────

    def test_metrics_finish_does_not_raise(self):
        """MetricsCollector.start() + finish() 全流程不抛出异常。"""
        import tempfile
        from utils.metrics_collector import MetricsCollector
        with tempfile.TemporaryDirectory() as tmpdir:
            mc = MetricsCollector(metrics_dir=tmpdir)
            mc.start(task_id="TEST-001", project="test_proj", prompt="build feature")
            mc.record("evaluator_score", 85)
            mc.record("api_calls", increment=3)
            result = mc.finish(status="SUCCESS")
        self.assertIsNotNone(result)
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(result["evaluator_score"], 85)

    def test_metrics_finish_failed_status(self):
        """finish(status='FAILED') 正确记录失败状态和错误信息。"""
        import tempfile
        from utils.metrics_collector import MetricsCollector
        with tempfile.TemporaryDirectory() as tmpdir:
            mc = MetricsCollector(metrics_dir=tmpdir)
            mc.start(task_id="TEST-002", project="proj", prompt="p")
            result = mc.finish(status="FAILED", error_message="builder collapsed")
        self.assertEqual(result["status"], "FAILED")
        self.assertIn("builder collapsed", result["error_message"])

    def test_metrics_writes_jsonl_file(self):
        """finish() 后 metrics.jsonl 文件存在且包含有效 JSON。"""
        import json, tempfile
        from utils.metrics_collector import MetricsCollector
        with tempfile.TemporaryDirectory() as tmpdir:
            mc = MetricsCollector(metrics_dir=tmpdir)
            mc.start(task_id="TEST-003", project="p", prompt="q")
            mc.finish(status="SUCCESS")
            jsonl = os.path.join(tmpdir, "metrics.jsonl")
            self.assertTrue(os.path.exists(jsonl))
            with open(jsonl) as f:
                record = json.loads(f.readline())
            self.assertEqual(record["task_id"], "TEST-003")

    # ── 16. 无 prometheus_client 时降级 ─────────────────────────────────────

    def test_fallback_metrics_when_prometheus_unavailable(self):
        """PROMETHEUS_AVAILABLE=False 时，get_prometheus_metrics() 返回占位字节。"""
        import utils.metrics_collector as mc_mod
        original = mc_mod.PROMETHEUS_AVAILABLE
        try:
            mc_mod.PROMETHEUS_AVAILABLE = False
            result = mc_mod.get_prometheus_metrics()
            self.assertIsInstance(result, bytes)
            self.assertIn(b"prometheus_client", result)
        finally:
            mc_mod.PROMETHEUS_AVAILABLE = original

    def test_fallback_content_type_when_prometheus_unavailable(self):
        """PROMETHEUS_AVAILABLE=False 时，content-type 返回 text/plain。"""
        import utils.metrics_collector as mc_mod
        original = mc_mod.PROMETHEUS_AVAILABLE
        try:
            mc_mod.PROMETHEUS_AVAILABLE = False
            ct = mc_mod.get_prometheus_content_type()
            self.assertEqual(ct, "text/plain")
        finally:
            mc_mod.PROMETHEUS_AVAILABLE = original


if __name__ == "__main__":
    unittest.main()
