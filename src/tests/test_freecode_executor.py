"""
Unit tests for FreecodeExecutor — no LLM calls, no network.

Coverage:
  1. _infer() routing   — needs_dual decision logic
  2. <think> stripping  — local model output sanitization
  3. loop detection     — run_cmd normalization + BLOCK thresholds
"""
import asyncio
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from agents.freecode_executor import FreecodeExecutor
from utils.llm_client import LLMRouter


# ── helpers ──────────────────────────────────────────────────────────────────

def make_executor() -> FreecodeExecutor:
    """FreecodeExecutor with a fully stubbed llm_client (no network)."""
    client = MagicMock()
    client.set_role = MagicMock()
    client.generate = AsyncMock(return_value="<run_cmd cmd='ls' />")
    client._local_draft = MagicMock(return_value="draft code")
    client._cloud_verify = MagicMock(return_value="verified code")
    return FreecodeExecutor(workspace="/tmp/test_ws", llm_client=client)


class FakeMemory:
    def __init__(self, stats):
        self.stats = stats

    def get_error_pattern_stats(self):
        return self.stats


def msgs(*pairs):
    return [{"role": r, "content": c} for r, c in pairs]


def run(coro):
    return asyncio.run(coro)


# ── 1. _infer() routing ───────────────────────────────────────────────────────

class TestInferRouting(unittest.TestCase):
    """
    Tests that _infer() picks the right path:
      - single inference  →  llm_client.generate called, _local_draft NOT called
      - dual inference    →  _local_draft called (cloud_verify follows)
    """

    def setUp(self):
        LLMRouter._GLOBAL_PROVIDER_CIRCUIT_BREAKER.clear()
        LLMRouter._GLOBAL_PROVIDER_RATE_LIMIT.clear()

    # ── single inference ──────────────────────────────────────

    def test_turn0_no_prior_assistant_is_single(self):
        """Turn 0: no assistant message yet → exploration, single inference."""
        ex = make_executor()
        m = msgs(("user", "initial task"))
        run(ex._infer("p", "s", {}, 0, m))
        ex.llm_client.generate.assert_called_once()
        ex.llm_client._local_draft.assert_not_called()

    def test_read_cmd_turn_no_error_is_single(self):
        """Turn 1: last action was run_cmd (ls), no error → single."""
        ex = make_executor()
        m = msgs(
            ("user", "task"),
            ("assistant", '<run_cmd cmd="ls tests/" />'),
            ("user", "<result>test_foo.py</result>"),
        )
        run(ex._infer("p", "s", {}, 1, m))
        ex.llm_client.generate.assert_called_once()
        ex.llm_client._local_draft.assert_not_called()

    def test_memory_policy_local_first_can_handle_single_read_turn(self):
        """Memory policy can route low-risk exploration to local model to reduce cloud calls."""
        ex = make_executor()
        ex.llm_client._local_draft.return_value = '<read_file path="README.md" />'
        m = msgs(("user", "initial task"))
        result = run(ex._infer(
            "p", "s",
            {"dual_reasoning_policy": {"read_strategy": "local_first"}},
            0,
            m,
        ))

        self.assertEqual(result, '<read_file path="README.md" />')
        ex.llm_client._local_draft.assert_called_once()
        ex.llm_client.generate.assert_not_called()

    def test_memory_policy_falls_back_when_local_single_is_not_tool(self):
        ex = make_executor()
        ex.llm_client._local_draft.return_value = 'not xml'
        ex.llm_client.generate.return_value = '<ls path="." />'
        m = msgs(("user", "initial task"))
        result = run(ex._infer(
            "p", "s",
            {"dual_reasoning_policy": {"cloud_budget": "conserve"}},
            0,
            m,
        ))

        self.assertEqual(result, '<ls path="." />')
        ex.llm_client._local_draft.assert_called_once()
        ex.llm_client.generate.assert_called_once()

    def test_yml_config_target_is_single(self):
        """.yml target file, no write, no error, turn < 3 → single."""
        ex = make_executor()
        m = msgs(
            ("user", "task"),
            ("assistant", '<read_file path="config.yml" />'),
            ("user", "<result>content</result>"),
        )
        run(ex._infer("p", "s", {}, 1, m))
        ex.llm_client.generate.assert_called_once()
        ex.llm_client._local_draft.assert_not_called()

    def test_json_config_target_is_single(self):
        """.json target → simple config → single."""
        ex = make_executor()
        m = msgs(
            ("user", "task"),
            ("assistant", '<read_file path="settings.json" />'),
            ("user", "<result>content</result>"),
        )
        run(ex._infer("p", "s", {}, 2, m))
        ex.llm_client.generate.assert_called_once()
        ex.llm_client._local_draft.assert_not_called()

    def test_dockerfile_target_is_single(self):
        """Dockerfile → simple file name → single."""
        ex = make_executor()
        m = msgs(
            ("user", "task"),
            ("assistant", '<read_file path="Dockerfile" />'),
            ("user", "<result>content</result>"),
        )
        run(ex._infer("p", "s", {}, 2, m))
        ex.llm_client.generate.assert_called_once()
        ex.llm_client._local_draft.assert_not_called()

    def test_turn_ge3_simple_file_still_single(self):
        """Turn >= 3 but target is .yml → simple overrides turn threshold."""
        ex = make_executor()
        m = msgs(
            ("user", "task"),
            ("assistant", '<read_file path="settings.yml" />'),
            ("user", "<result>content</result>"),
        )
        run(ex._infer("p", "s", {}, 3, m))
        ex.llm_client.generate.assert_called_once()
        ex.llm_client._local_draft.assert_not_called()

    # ── dual inference ────────────────────────────────────────

    def test_py_file_target_is_dual(self):
        """.py target → code file → dual."""
        ex = make_executor()
        ex.llm_client._local_draft.return_value = '<write_file path="src/utils.py">draft</write_file>'
        ex.llm_client._cloud_verify.return_value = '<write_file path="src/utils.py">verified</write_file>'
        m = msgs(
            ("user", "task"),
            ("assistant", '<read_file path="src/utils.py" />'),
            ("user", "<result>code</result>"),
        )
        result = run(ex._infer("p", "s", {}, 1, m))
        ex.llm_client._local_draft.assert_called_once()
        ex.llm_client._cloud_verify.assert_called_once()
        self.assertEqual(result, '<write_file path="src/utils.py">verified</write_file>')

    def test_dual_read_only_draft_skips_cloud_verify(self):
        """Code-file context can use local read-only actions without spending a verify call."""
        ex = make_executor()
        ex.llm_client._local_draft.return_value = '<grep pattern="foo" path="src" />'
        m = msgs(
            ("user", "task"),
            ("assistant", '<read_file path="src/utils.py" />'),
            ("user", "<result>code</result>"),
        )
        result = run(ex._infer("p", "s", {}, 1, m))
        self.assertEqual(result, '<grep pattern="foo" path="src" />')
        ex.llm_client._cloud_verify.assert_not_called()

    def test_dual_write_draft_still_uses_cloud_verify(self):
        """Write actions keep the quality gate even after draft-gated optimization."""
        ex = make_executor()
        ex.llm_client._local_draft.return_value = '<write_file path="app.py">draft</write_file>'
        ex.llm_client._cloud_verify.return_value = '<write_file path="app.py">verified</write_file>'
        m = msgs(
            ("user", "task"),
            ("assistant", '<read_file path="app.py" />'),
            ("user", "<result>code</result>"),
        )
        result = run(ex._infer("p", "s", {}, 1, m))
        self.assertEqual(result, '<write_file path="app.py">verified</write_file>')
        ex.llm_client._cloud_verify.assert_called_once()

    def test_java_file_target_is_dual(self):
        """.java target → code file → dual."""
        ex = make_executor()
        m = msgs(
            ("user", "task"),
            ("assistant", '<read_file path="src/Service.java" />'),
            ("user", "<result>code</result>"),
        )
        run(ex._infer("p", "s", {}, 1, m))
        ex.llm_client._local_draft.assert_called_once()

    def test_write_file_in_assistant_is_dual(self):
        """<write_file in last assistant response → dual."""
        ex = make_executor()
        m = msgs(
            ("user", "task"),
            ("assistant", '<write_file path="module.py">code</write_file>'),
            ("user", "wrote ok"),
        )
        run(ex._infer("p", "s", {}, 1, m))
        ex.llm_client._local_draft.assert_called_once()

    def test_replace_in_assistant_is_dual(self):
        """<replace in last assistant response → dual."""
        ex = make_executor()
        m = msgs(
            ("user", "task"),
            ("assistant", '<replace file="app.py"><old>x</old><new>y</new></replace>'),
            ("user", "replaced"),
        )
        run(ex._infer("p", "s", {}, 1, m))
        ex.llm_client._local_draft.assert_called_once()

    def test_error_keyword_in_result_is_dual(self):
        """ERROR in last user message → error recovery → dual."""
        ex = make_executor()
        m = msgs(
            ("user", "task"),
            ("assistant", '<run_cmd cmd="pytest" />'),
            ("user", "ERROR: 2 tests failed"),
        )
        run(ex._infer("p", "s", {}, 1, m))
        ex.llm_client._local_draft.assert_called_once()

    def test_all_error_signals_trigger_dual(self):
        """Every error keyword in the list triggers dual inference."""
        signals = [
            "Traceback (most recent call last):",
            "AssertionError: expected x got y",
            "TypeError: unsupported operand",
            "AttributeError: has no attribute",
            "KeyError: 'missing_key'",
            "ValueError: invalid literal",
            "ImportError: cannot import name",
            "SyntaxError: invalid syntax",
            "does not exist",
            "No such file or directory",
            "FAILED test_foo",
            "BLOCKED: command ran 3 times",
        ]
        for sig in signals:
            with self.subTest(signal=sig):
                ex = make_executor()
                m = msgs(
                    ("user", "task"),
                    ("assistant", '<run_cmd cmd="pytest" />'),
                    ("user", sig),
                )
                run(ex._infer("p", "s", {}, 1, m))
                ex.llm_client._local_draft.assert_called_once()

    def test_turn_ge3_no_target_file_stays_single(self):
        """Turn >= 3 but no target file identified (exploration) → still single."""
        ex = make_executor()
        m = msgs(
            ("user", "task"),
            ("assistant", '<run_cmd cmd="ls" />'),
            ("user", "<result>ok</result>"),
        )
        run(ex._infer("p", "s", {}, 3, m))
        ex.llm_client.generate.assert_called_once()
        ex.llm_client._local_draft.assert_not_called()

    def test_turn_ge3_with_target_file_is_dual(self):
        """Turn >= 3 with a non-simple target file → dual."""
        ex = make_executor()
        m = msgs(
            ("user", "task"),
            ("assistant", '<read_file path="src/handler.go" />'),
            ("user", "<result>ok</result>"),
        )
        run(ex._infer("p", "s", {}, 3, m))
        ex.llm_client._local_draft.assert_called_once()

    def test_local_draft_empty_falls_back_to_cloud_with_reasoning(self):
        """If _local_draft returns None, fallback cloud call uses enable_reasoning=True."""
        ex = make_executor()
        ex.llm_client._local_draft.return_value = None
        m = msgs(
            ("user", "task"),
            ("assistant", '<read_file path="app.py" />'),
            ("user", "<result>code</result>"),
        )
        run(ex._infer("p", "s", {}, 1, m))
        # .py → dual path → draft None → falls back to generate(enable_reasoning=True)
        ex.llm_client.generate.assert_called_once()
        call_kwargs = ex.llm_client.generate.call_args.kwargs
        self.assertTrue(call_kwargs.get("enable_reasoning", False))

    def test_local_draft_empty_returns_cloud_result(self):
        """When draft is None, result comes from cloud generate."""
        ex = make_executor()
        ex.llm_client._local_draft.return_value = None
        ex.llm_client.generate.return_value = "cloud output"
        m = msgs(
            ("user", "task"),
            ("assistant", '<read_file path="app.py" />'),
            ("user", "<result>ok</result>"),
        )
        result = run(ex._infer("p", "s", {}, 1, m))
        self.assertEqual(result, "cloud output")

    def test_verified_none_falls_back_to_draft(self):
        """If _cloud_verify returns None, return the draft itself."""
        ex = make_executor()
        ex.llm_client._local_draft.return_value = '<write_file path="app.py">raw draft</write_file>'
        ex.llm_client._cloud_verify.return_value = None
        m = msgs(
            ("user", "task"),
            ("assistant", '<read_file path="app.py" />'),
            ("user", "<result>ok</result>"),
        )
        result = run(ex._infer("p", "s", {}, 1, m))
        self.assertEqual(result, '<write_file path="app.py">raw draft</write_file>')

    def test_threshold_profile_uses_observation_count(self):
        memory = FakeMemory({
            "total_patterns": 1,
            "total_observations": 4,
            "overall_success_rate": 0.0,
        })

        ex = FreecodeExecutor(workspace="/tmp/test_ws", llm_client=MagicMock(), memory=memory)

        self.assertEqual(ex._current_thresholds["cmd_block"], 2)

    def test_llm_router_routes_roles_by_quality_and_frequency(self):
        router = LLMRouter()
        self.assertEqual(router.get_model_for_role("builder"), "glm-5.1")
        self.assertEqual(router.get_model_for_role("evaluator"), "glm-5-turbo")
        self.assertEqual(router.get_model_for_role("test_writer"), "glm-5-turbo")
        self.assertEqual(router.get_model_for_role("orchestrator"), "glm-5-turbo")
        self.assertEqual(router.get_model_for_role("swarm"), "glm-5-turbo")
        self.assertEqual(router.get_model_for_role("planner"), "glm-5.1")

    def test_builder_generation_tries_quality_model_before_fallback_pool(self):
        router = LLMRouter()
        router.cloud_min_interval_seconds = 0
        router.set_role("builder")
        router.MINIONS_ROLES = set()
        router._get_auth_and_base = MagicMock(return_value=("https://unit.test", {}))
        calls = []

        def fake_call_api(url, headers, payload, timeout):
            calls.append(payload["model"])
            content = "ok" if payload["model"] == "glm-5-turbo" else ""
            return {"choices": [{"message": {"content": content}}], "usage": {}}

        router._call_api = fake_call_api

        result = router._sync_generate("hello", enable_reasoning=False)

        self.assertEqual(result, "ok")
        self.assertEqual(calls, ["glm-5.1", "glm-5-turbo"])

    def test_builder_generation_stops_glm_fallback_after_provider_429(self):
        router = LLMRouter()
        router.cloud_min_interval_seconds = 0
        router.set_role("builder")
        router.MINIONS_ROLES = set()
        router._get_auth_and_base = MagicMock(return_value=("https://unit.test", {}))
        calls = []

        def fake_call_api(url, headers, payload, timeout):
            calls.append(payload["model"])
            raise RuntimeError("429 Too Many Requests | Retry-After: None")

        router._call_api = fake_call_api

        result = router._sync_generate("hello", enable_reasoning=False)

        self.assertIsNone(result)
        self.assertEqual(calls, ["glm-5.1"])

    def test_provider_429_breaker_is_shared_across_router_instances(self):
        first = LLMRouter()
        second = LLMRouter()
        first.cloud_min_interval_seconds = 0
        second.cloud_min_interval_seconds = 0

        first._trip_provider_circuit("glm-5.1", RuntimeError("429 Too Many Requests | Retry-After: None"))

        self.assertFalse(second._is_provider_healthy("glm-4.7"))
        self.assertFalse(second._is_provider_healthy("glm-5-turbo"))
        self.assertTrue(second._is_provider_healthy("local-lm"))

    def test_provider_guard_serializes_same_provider_across_router_instances(self):
        LLMRouter._GLOBAL_PROVIDER_CIRCUIT_BREAKER.clear()
        first = LLMRouter()
        second = LLMRouter()
        active = 0
        max_active = 0
        counter_lock = threading.Lock()

        def fake_call_api(url, headers, payload, timeout):
            nonlocal active, max_active
            with counter_lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.02)
            with counter_lock:
                active -= 1
            return {"choices": [{"message": {"content": "ok"}}], "usage": {}}

        first._call_api = fake_call_api
        second._call_api = fake_call_api

        threads = [
            threading.Thread(target=first._call_api_with_provider_guard, args=("glm-5.1", "https://unit.test", {}, {}, 1)),
            threading.Thread(target=second._call_api_with_provider_guard, args=("glm-4.7", "https://unit.test", {}, {}, 1)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(max_active, 1)

    def test_cloud_verify_stops_glm_fallback_after_provider_429(self):
        router = LLMRouter()
        router.set_role("builder")
        router._get_auth_and_base = MagicMock(return_value=("https://unit.test", {}))
        calls = []

        def fake_call_api(url, headers, payload, timeout):
            calls.append(payload["model"])
            raise RuntimeError("429 Too Many Requests | Retry-After: None")

        router._call_api = fake_call_api

        result = router._cloud_verify("prompt", "draft", enable_reasoning=False)

        self.assertIsNone(result)
        self.assertEqual(calls, ["glm-5.1"])


class TestActionReview(unittest.TestCase):

    def test_verify_read_only_downgrade_keeps_draft_write(self):
        ex = make_executor()
        draft = '<replace file="app.py"><old>x</old><new>y</new></replace>'
        ex.llm_client._local_draft.return_value = draft
        ex.llm_client._cloud_verify.return_value = '<read_file path="app.py" />'
        m = msgs(
            ("user", "task"),
            ("assistant", '<read_file path="app.py" />'),
            ("user", "<result>code</result>"),
        )

        result = run(ex._infer("p", "s", {}, 1, m))

        self.assertEqual(result, draft)

    def test_verifier_json_approve_uses_draft_action(self):
        ex = make_executor()
        draft = '<write_file path="app.py">print("ok")</write_file>'
        ex.llm_client._local_draft.return_value = draft
        ex.llm_client._cloud_verify.return_value = '{"decision":"approve","safe_to_execute":true}'
        m = msgs(
            ("user", "task"),
            ("assistant", '<read_file path="app.py" />'),
            ("user", "<result>code</result>"),
        )

        result = run(ex._infer("p", "s", {}, 1, m))

        self.assertEqual(result, draft)

    def test_verified_write_same_target_can_improve_draft(self):
        ex = make_executor()
        draft = '<write_file path="app.py">print("draft")</write_file>'
        verified = '<write_file path="app.py">print("verified")</write_file>'
        ex.llm_client._local_draft.return_value = draft
        ex.llm_client._cloud_verify.return_value = verified
        m = msgs(
            ("user", "task"),
            ("assistant", '<read_file path="app.py" />'),
            ("user", "<result>code</result>"),
        )

        result = run(ex._infer("p", "s", {}, 1, m))

        self.assertEqual(result, verified)

    def test_verified_write_different_target_does_not_steal_action(self):
        ex = make_executor()
        draft = '<write_file path="app.py">print("draft")</write_file>'
        verified = '<write_file path="other.py">print("verified")</write_file>'
        ex.llm_client._local_draft.return_value = draft
        ex.llm_client._cloud_verify.return_value = verified
        m = msgs(
            ("user", "task"),
            ("assistant", '<read_file path="app.py" />'),
            ("user", "<result>code</result>"),
        )

        result = run(ex._infer("p", "s", {}, 1, m))

        self.assertEqual(result, draft)

    def test_verifier_json_can_explicitly_use_verified_action(self):
        ex = make_executor()
        draft = '<write_file path="app.py">print("draft")</write_file>'
        verified = '{"decision":"approve","safe_to_execute":true,"action_to_execute":"use_verified"}\n<write_file path="app.py">print("verified")</write_file>'
        ex.llm_client._local_draft.return_value = draft
        ex.llm_client._cloud_verify.return_value = verified
        m = msgs(
            ("user", "task"),
            ("assistant", '<read_file path="app.py" />'),
            ("user", "<result>code</result>"),
        )

        result = run(ex._infer("p", "s", {}, 1, m))

        self.assertEqual(result, verified)

    def test_ready_to_edit_blocks_more_read_only_actions(self):
        ex = make_executor()
        m = msgs(
            ("user", "task"),
            ("assistant", '<read_file path="a.py" />'),
            ("user", "<result>a</result>"),
            ("assistant", '<grep pattern="foo" path="." />'),
            ("user", "<result>b</result>"),
            ("assistant", '<read_outline path="b.py" />'),
            ("user", "<result>c</result>"),
            ("assistant", '<ls path="." />'),
            ("user", "<result>d</result>"),
        )

        self.assertEqual(ex._action_state(m), "READY_TO_EDIT")
        blocked = ex._state_forbidden_action({"tool": "read_file", "path": "a.py"}, m)
        self.assertIsNotNone(blocked)
        self.assertIn("READY_TO_EDIT", blocked)

    def test_ready_to_edit_allows_write_actions(self):
        ex = make_executor()
        m = msgs(
            ("user", "task"),
            ("assistant", '<read_file path="a.py" />'),
            ("user", "<result>a</result>"),
            ("assistant", '<grep pattern="foo" path="." />'),
            ("user", "<result>b</result>"),
            ("assistant", '<read_outline path="b.py" />'),
            ("user", "<result>c</result>"),
            ("assistant", '<ls path="." />'),
            ("user", "<result>d</result>"),
        )

        blocked = ex._state_forbidden_action({"tool": "replace", "file": "a.py"}, m)
        self.assertIsNone(blocked)


class TestGaiNativeGuards(unittest.TestCase):

    def test_gai_native_blocks_write_before_audit_evidence(self):
        ex = make_executor()
        blocked = ex._state_forbidden_action(
            {"tool": "write_file", "path": "app.py", "content": "print('x')"},
            msgs(("user", "task")),
            {"freecode_gai": True, "allowed_write_paths": ["app.py"]},
        )

        self.assertIsNotNone(blocked)
        self.assertIn("AUDIT", blocked)

    def test_gai_native_blocks_required_reading_before_write(self):
        ex = make_executor()
        m = msgs(
            ("user", "task"),
            ("assistant", '<grep pattern="main" path="." />'),
            ("user", "<result>app.py:1:def main()</result>"),
        )

        blocked = ex._state_forbidden_action(
            {"tool": "replace", "file": "app.py", "old": "x", "new": "y"},
            m,
            {"freecode_gai": True, "allowed_write_paths": ["app.py"], "required_reading_paths": ["app.py"]},
        )

        self.assertIsNotNone(blocked)
        self.assertIn("required_reading", blocked)
        self.assertIn("app.py", blocked)

    def test_gai_native_allows_scoped_write_after_required_read(self):
        ex = make_executor()
        m = msgs(
            ("user", "task"),
            ("assistant", '<read_file path="app.py" />'),
            ("user", "<result>def main():\n    return 'old'</result>"),
        )

        blocked = ex._state_forbidden_action(
            {"tool": "replace", "file": "app.py", "old": "old", "new": "new"},
            m,
            {"freecode_gai": True, "allowed_write_paths": ["app.py"], "required_reading_paths": ["app.py"]},
        )

        self.assertIsNone(blocked)

    def test_gai_native_read_only_block_allows_one_final_write_decision(self):
        with tempfile.TemporaryDirectory() as workspace:
            with open(os.path.join(workspace, "app.py"), "w", encoding="utf-8") as f:
                f.write("value = 'old'\n")
            ex = FreecodeExecutor(workspace=workspace, llm_client=MagicMock())
            ex.llm_client.set_role = MagicMock()
            ex._infer = AsyncMock(side_effect=[
                '<read_file path="app.py" />',
                '<grep pattern="value" path="." />',
                '<read_outline path="app.py" />',
                '<replace file="app.py"><old>old</old><new>new</new></replace>',
            ])

            result = run(ex.run({
                "spec": "update app.py",
                "freecode_gai": True,
                "allowed_write_paths": ["app.py"],
                "required_reading_paths": ["app.py"],
            }, max_turns=4))

            self.assertTrue(result["success"])
            self.assertIn("app.py", result["changed_files"])
            with open(os.path.join(workspace, "app.py"), encoding="utf-8") as f:
                self.assertIn("new", f.read())

    def test_gai_native_final_decision_rejects_second_read_only_action(self):
        with tempfile.TemporaryDirectory() as workspace:
            with open(os.path.join(workspace, "app.py"), "w", encoding="utf-8") as f:
                f.write("value = 'old'\n")
            ex = FreecodeExecutor(workspace=workspace, llm_client=MagicMock())
            ex.llm_client.set_role = MagicMock()
            ex._infer = AsyncMock(side_effect=[
                '<read_file path="app.py" />',
                '<grep pattern="value" path="." />',
                '<read_outline path="app.py" />',
                '<ls path="." />',
            ])

            result = run(ex.run({
                "spec": "update app.py",
                "freecode_gai": True,
                "allowed_write_paths": ["app.py"],
                "required_reading_paths": ["app.py"],
            }, max_turns=4))

            self.assertFalse(result["success"])
            self.assertIn("final write-or-blocked decision", result["summary"])

    def test_gai_native_final_decision_rejects_done_without_blocker(self):
        with tempfile.TemporaryDirectory() as workspace:
            with open(os.path.join(workspace, "app.py"), "w", encoding="utf-8") as f:
                f.write("value = 'old'\n")
            ex = FreecodeExecutor(workspace=workspace, llm_client=MagicMock())
            ex.llm_client.set_role = MagicMock()
            ex._infer = AsyncMock(side_effect=[
                '<read_file path="app.py" />',
                '<grep pattern="value" path="." />',
                '<read_outline path="app.py" />',
                '<done>\n'
                'evidence: read app.py\n'
                'changed_files: none\n'
                'tests: not run\n'
                'residual_risks: none\n'
                'scope_blockers: none\n'
                '</done>',
            ])

            result = run(ex.run({
                "spec": "update app.py",
                "freecode_gai": True,
                "allowed_write_paths": ["app.py"],
                "required_reading_paths": ["app.py"],
            }, max_turns=4))

            self.assertFalse(result["success"])
            self.assertIn("structured blocker", result["summary"])

    def test_gai_native_final_decision_rejects_run_cmd_without_write_or_blocker(self):
        with tempfile.TemporaryDirectory() as workspace:
            with open(os.path.join(workspace, "app.py"), "w", encoding="utf-8") as f:
                f.write("value = 'old'\n")
            ex = FreecodeExecutor(workspace=workspace, llm_client=MagicMock())
            ex.llm_client.set_role = MagicMock()
            ex._infer = AsyncMock(side_effect=[
                '<read_file path="app.py" />',
                '<grep pattern="value" path="." />',
                '<read_outline path="app.py" />',
                '<run_cmd cmd="pytest -q" />',
            ])

            result = run(ex.run({
                "spec": "update app.py",
                "freecode_gai": True,
                "allowed_write_paths": ["app.py"],
                "required_reading_paths": ["app.py"],
            }, max_turns=4))

            self.assertFalse(result["success"])
            self.assertIn("final write-or-blocked decision", result["summary"])

    def test_gai_native_blocks_out_of_scope_write(self):
        ex = make_executor()
        m = msgs(
            ("user", "task"),
            ("assistant", '<read_file path="app.py" />'),
            ("user", "<result>code</result>"),
        )

        blocked = ex._state_forbidden_action(
            {"tool": "write_file", "path": "other.py", "content": "x"},
            m,
            {"freecode_gai": True, "allowed_write_paths": ["app.py"]},
        )

        self.assertIsNotNone(blocked)
        self.assertIn("scope", blocked.lower())
        self.assertIn("other.py", blocked)

    def test_gai_native_blocks_mutating_run_cmd(self):
        ex = make_executor()
        blocked = ex._state_forbidden_action(
            {"tool": "run_cmd", "cmd": "touch app.py"},
            msgs(("user", "task")),
            {"freecode_gai": True, "allowed_write_paths": ["app.py"]},
        )

        self.assertIsNotNone(blocked)
        self.assertIn("run_cmd", blocked)

    def test_gai_native_closeout_state_blocks_more_exploration(self):
        ex = make_executor()
        m = msgs(
            ("user", "task"),
            ("assistant", '<read_file path="app.py" />'),
            ("user", "<result>value = 'old'</result>"),
            ("assistant", '<replace file="app.py"><old>old</old><new>new</new></replace>'),
            ("user", "<result>replaced exact match in app.py</result>"),
            ("assistant", '<run_cmd cmd="python -m py_compile app.py" />'),
            ("user", "<result>exit_code: 0\noutput_summary:\n(no output)</result>"),
        )

        blocked = ex._state_forbidden_action(
            {"tool": "read_file", "path": "app.py"},
            m,
            {"freecode_gai": True, "allowed_write_paths": ["app.py"]},
        )

        self.assertIsNotNone(blocked)
        self.assertIn("CLOSEOUT", blocked)

    def test_gai_native_done_requires_structured_closeout(self):
        ex = make_executor()
        structured = (
            "<done>\n"
            "evidence: GAI audit snapshot only\n"
            "changed_files: none\n"
            "tests: not run\n"
            "residual_risks: none\n"
            "scope_blockers: none\n"
            "</done>"
        )
        ex.llm_client.generate = AsyncMock(side_effect=["<done>ok</done>", structured])

        result = run(ex.run({"spec": "inspect", "freecode_gai": True, "allowed_write_paths": [".gsd/__gai_no_write_scope__"]}, max_turns=2))

        self.assertTrue(result["success"])
        self.assertTrue(result["gai_native"])
        self.assertTrue(result["closeout_complete"])
        self.assertEqual(ex.llm_client.generate.call_count, 2)

    def test_gai_native_accepts_close_gai_workcard_as_done_closeout(self):
        ex = make_executor()
        ex.llm_client.generate = AsyncMock(return_value=(
            "<close_gai_workcard>\n"
            "<evidence>GAI audit snapshot only</evidence>\n"
            "<changed_files>none</changed_files>\n"
            "<tests>not run</tests>\n"
            "<residual_risks>none</residual_risks>\n"
            "<scope_blockers>none</scope_blockers>\n"
            "</close_gai_workcard>"
        ))

        result = run(ex.run({"spec": "inspect", "freecode_gai": True, "allowed_write_paths": [".gsd/__gai_no_write_scope__"]}, max_turns=1))

        self.assertTrue(result["success"])
        self.assertTrue(result["closeout_complete"])

    def test_done_self_closing_is_parsed_and_reprompted_for_gai_closeout(self):
        ex = make_executor()
        structured = (
            "<done>\n"
            "evidence: GAI audit snapshot only\n"
            "changed_files: none\n"
            "tests: not run\n"
            "residual_risks: none\n"
            "scope_blockers: none\n"
            "</done>"
        )
        ex.llm_client.generate = AsyncMock(side_effect=["<done/>", structured])

        result = run(ex.run({"spec": "inspect", "freecode_gai": True, "allowed_write_paths": [".gsd/__gai_no_write_scope__"]}, max_turns=2))

        self.assertTrue(result["success"])
        self.assertTrue(result["closeout_complete"])

    def test_gai_native_done_without_changes_on_real_target_gets_final_decision(self):
        with tempfile.TemporaryDirectory() as workspace:
            with open(os.path.join(workspace, "app.py"), "w", encoding="utf-8") as f:
                f.write("value = 'old'\n")
            ex = FreecodeExecutor(workspace=workspace, llm_client=MagicMock())
            ex.llm_client.set_role = MagicMock()
            ex._infer = AsyncMock(side_effect=[
                '<read_file path="app.py" />',
                "<done>\nevidence: read app.py\nchanged_files: none\ntests: not run\nresidual_risks: none\nscope_blockers: none\n</done>",
                '<replace file="app.py"><old>old</old><new>new</new></replace>',
            ])

            result = run(ex.run({"spec": "update app.py", "freecode_gai": True, "allowed_write_paths": ["app.py"]}, max_turns=3))

            self.assertTrue(result["success"])
            self.assertIn("app.py", result["changed_files"])

    def test_gai_native_structured_blocker_on_real_target_is_terminal_failure(self):
        ex = make_executor()
        ex.llm_client.generate = AsyncMock(return_value=(
            "<done>\n"
            "blocked: true\n"
            "reason: allowed target is generated coverage output\n"
            "missing_info_or_constraint: no safe business source file authorized\n"
            "attempted_audit_summary: inspected allowed write targets\n"
            "</done>"
        ))

        result = run(ex.run({"spec": "implement feature", "freecode_gai": True, "allowed_write_paths": ["app.py"]}, max_turns=1))

        self.assertFalse(result["success"])
        self.assertIn("blocked: true", result["summary"])

    def test_run_cmd_writes_exec_artifact_summary(self):
        with tempfile.TemporaryDirectory() as workspace:
            ex = FreecodeExecutor(workspace=workspace, llm_client=MagicMock())

            result = ex._tool_run_cmd("printf 'hello'")

            self.assertIn("exit_code: 0", result)
            self.assertIn("exec_artifact:", result)
            manifest = os.path.join(workspace, ".gsd", "artifacts", ex._trace_id, "manifest.jsonl")
            self.assertTrue(os.path.exists(manifest))
            with open(manifest, encoding="utf-8") as f:
                entries = [json.loads(line) for line in f if line.strip()]
            self.assertEqual(entries[0]["type"], "exec_output")

    def test_run_cmd_rolls_back_out_of_scope_workspace_write(self):
        with tempfile.TemporaryDirectory() as workspace:
            ex = FreecodeExecutor(workspace=workspace, llm_client=MagicMock())
            ex._allowed_write_paths = {"allowed.py"}

            result = ex._tool_run_cmd(f"{sys.executable} -c \"open('outside.py','w').write('x')\"")

            self.assertIn("run_cmd blocked by MutationContract", result)
            self.assertFalse(os.path.exists(os.path.join(workspace, "outside.py")))

    def test_run_cmd_under_contract_blocks_escape_path_tokens(self):
        with tempfile.TemporaryDirectory() as workspace:
            ex = FreecodeExecutor(workspace=workspace, llm_client=MagicMock())
            ex._allowed_write_paths = {"allowed.py"}

            result = ex._tool_run_cmd("pytest ../outside_tests")

            self.assertIn("workspace-escape", result)

    def test_contract_verification_command_rejects_chaining_and_embedded_escape(self):
        ex = make_executor()

        self.assertFalse(ex._is_contract_verification_command("pytest && pwd"))
        self.assertFalse(ex._is_contract_verification_command("pytest --rootdir=../outside"))
        self.assertFalse(ex._is_contract_verification_command("pytest path/../outside"))
        self.assertTrue(ex._is_contract_verification_command("cd backend && mvn test -q -DskipTests=false 2>&1 | tail -30"))
        self.assertTrue(ex._is_contract_verification_command("python -m py_compile app.py"))

    def test_run_cmd_under_contract_allows_read_only_discovery(self):
        with tempfile.TemporaryDirectory() as workspace:
            ex = FreecodeExecutor(workspace=workspace, llm_client=MagicMock())
            ex._allowed_write_paths = {"allowed.py"}

            result = ex._tool_run_cmd("find . -name '*.py' 2>/dev/null | head -20")

            self.assertIn("exit_code: 0", result)

    def test_contract_read_only_command_rejects_write_and_chaining(self):
        ex = make_executor()

        self.assertFalse(ex._is_contract_read_only_command("find . -name '*.py' && touch x"))
        self.assertFalse(ex._is_contract_read_only_command("find ../outside -name '*.py'"))
        self.assertFalse(ex._is_contract_read_only_command("cat app.py > copy.py"))
        self.assertTrue(ex._is_contract_read_only_command("rg -n Payment backend/src/main/java | head -20"))

    def test_read_only_errors_count_toward_forced_exit(self):
        with tempfile.TemporaryDirectory() as workspace:
            ex = FreecodeExecutor(workspace=workspace, llm_client=MagicMock())
            ex.llm_client.set_role = MagicMock()
            ex.llm_client.generate = AsyncMock(return_value='<ls path="missing" />')
            ex.llm_client._local_draft = MagicMock(return_value='<ls path="missing" />')
            ex.llm_client._cloud_verify = MagicMock(return_value='<ls path="missing" />')

            result = run(ex.run({"spec": "inspect only"}, max_turns=8))

            self.assertFalse(result["success"])
            self.assertIn("stopped read-only", result["summary"])
            self.assertLessEqual(ex.llm_client.generate.call_count, 5)

    def test_repeated_successful_reads_force_exit(self):
        with tempfile.TemporaryDirectory() as workspace:
            ex = FreecodeExecutor(workspace=workspace, llm_client=MagicMock())
            ex.llm_client.set_role = MagicMock()
            ex.llm_client.generate = AsyncMock(return_value='<ls path="." />')
            ex.llm_client._local_draft = MagicMock(return_value='<ls path="." />')
            ex.llm_client._cloud_verify = MagicMock(return_value='<ls path="." />')

            result = run(ex.run({"spec": "inspect only"}, max_turns=8))

            self.assertFalse(result["success"])
            self.assertIn("stopped read-only", result["summary"])
            self.assertLessEqual(ex.llm_client.generate.call_count, 5)

    def test_duplicate_read_file_gets_final_decision_without_extra_read(self):
        with tempfile.TemporaryDirectory() as workspace:
            with open(os.path.join(workspace, "app.py"), "w", encoding="utf-8") as f:
                f.write("value = 'old'\n")
            ex = FreecodeExecutor(workspace=workspace, llm_client=MagicMock())
            ex.llm_client.set_role = MagicMock()
            ex._infer = AsyncMock(side_effect=[
                '<read_file path="app.py" />',
                '<read_file path="app.py" />',
                '<replace file="app.py"><old>old</old><new>new</new></replace>',
            ])

            result = run(ex.run({"spec": "update app.py", "allowed_write_paths": ["app.py"]}, max_turns=3))

            self.assertTrue(result["success"])
            self.assertIn("app.py", result["changed_files"])
            self.assertEqual(ex._infer.call_count, 3)

    def test_duplicate_discovery_run_cmd_gets_final_decision_before_shell_repeat(self):
        with tempfile.TemporaryDirectory() as workspace:
            with open(os.path.join(workspace, "app.py"), "w", encoding="utf-8") as f:
                f.write("value = 'old'\n")
            ex = FreecodeExecutor(workspace=workspace, llm_client=MagicMock())
            ex.llm_client.set_role = MagicMock()
            ex._infer = AsyncMock(side_effect=[
                '<run_cmd cmd="find . -name \'*.py\' 2>/dev/null | head -20" />',
                '<run_cmd cmd="find . -name \'*.py\' 2>/dev/null | head -20" />',
                '<replace file="app.py"><old>old</old><new>new</new></replace>',
            ])

            result = run(ex.run({"spec": "update app.py", "allowed_write_paths": ["app.py"]}, max_turns=3))

            self.assertTrue(result["success"])
            self.assertIn("app.py", result["changed_files"])
            self.assertEqual(ex._infer.call_count, 3)

    def test_read_only_result_signal_detection_marks_empty_outputs_as_zero_gain(self):
        ex = make_executor()

        self.assertFalse(ex._read_only_result_has_signal({"tool": "grep"}, "No matches found."))
        self.assertFalse(ex._read_only_result_has_signal({"tool": "find"}, "No files found."))
        self.assertFalse(ex._read_only_result_has_signal({"tool": "run_cmd"}, "exit_code: 0\noutput_summary:\n(no output)"))
        self.assertTrue(ex._read_only_result_has_signal({"tool": "grep"}, "app.py:1:value = 'old'"))

    def test_repeated_discovery_run_cmds_force_exit(self):
        with tempfile.TemporaryDirectory() as workspace:
            ex = FreecodeExecutor(workspace=workspace, llm_client=MagicMock())
            ex.llm_client.set_role = MagicMock()
            ex.llm_client.generate = AsyncMock(return_value='<run_cmd cmd="find . -type f 2>/dev/null | head -20" />')
            ex.llm_client._local_draft = MagicMock(return_value='<run_cmd cmd="find . -type f 2>/dev/null | head -20" />')
            ex.llm_client._cloud_verify = MagicMock(return_value='<run_cmd cmd="find . -type f 2>/dev/null | head -20" />')

            result = run(ex.run({"spec": "inspect only"}, max_turns=8))

            self.assertFalse(result["success"])
            self.assertIn("stopped read-only", result["summary"])
            self.assertLessEqual(ex.llm_client.generate.call_count, 5)

    def test_malformed_discovery_run_cmds_force_exit(self):
        with tempfile.TemporaryDirectory() as workspace:
            ex = FreecodeExecutor(workspace=workspace, llm_client=MagicMock())
            ex.llm_client.set_role = MagicMock()
            ex.llm_client.generate = AsyncMock(return_value='<run_cmd cmd="find . -type f 2>/dev/null | head -20')
            ex.llm_client._local_draft = MagicMock(return_value='<run_cmd cmd="find . -type f 2>/dev/null | head -20')
            ex.llm_client._cloud_verify = MagicMock(return_value='<run_cmd cmd="find . -type f 2>/dev/null | head -20')

            result = run(ex.run({"spec": "inspect only"}, max_turns=8))

            self.assertFalse(result["success"])
            self.assertIn("stopped read-only", result["summary"])
            self.assertLessEqual(ex.llm_client.generate.call_count, 5)

    def test_malformed_read_only_loop_allows_one_final_write_decision(self):
        with tempfile.TemporaryDirectory() as workspace:
            with open(os.path.join(workspace, "app.py"), "w", encoding="utf-8") as f:
                f.write("value = 'old'\n")
            ex = FreecodeExecutor(workspace=workspace, llm_client=MagicMock())
            ex.llm_client.set_role = MagicMock()
            ex._infer = AsyncMock(side_effect=[
                '<run_cmd cmd="find . -type f 2>/dev/null | head -20',
                '<run_cmd cmd="find . -type f 2>/dev/null | head -20',
                '<run_cmd cmd="find . -type f 2>/dev/null | head -20',
                '<run_cmd cmd="find . -type f 2>/dev/null | head -20',
                '<replace file="app.py"><old>old</old><new>new</new></replace>',
            ])

            result = run(ex.run({"spec": "update app.py", "allowed_write_paths": ["app.py"]}, max_turns=5))

            self.assertTrue(result["success"])
            self.assertIn("app.py", result["changed_files"])

    def test_run_cmd_under_contract_blocks_write_text_variants(self):
        with tempfile.TemporaryDirectory() as workspace:
            ex = FreecodeExecutor(workspace=workspace, llm_client=MagicMock())
            ex._allowed_write_paths = {"allowed.py"}

            result = ex._tool_run_cmd(f"{sys.executable} -c \"from pathlib import Path; Path('outside.py').write_text('x')\"")

            self.assertIn("run_cmd blocked by MutationContract", result)
            self.assertFalse(os.path.exists(os.path.join(workspace, "outside.py")))

    def test_read_only_tools_block_workspace_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = os.path.join(tmp, "work")
            os.makedirs(workspace, exist_ok=True)
            with open(os.path.join(tmp, "secret.py"), "w", encoding="utf-8") as f:
                f.write("def SECRET_FUNC():\n    pass\n")
            ex = FreecodeExecutor(workspace=workspace, llm_client=MagicMock())

            self.assertIn("escapes workspace", ex._tool_read_outline("../secret.py"))
            self.assertIn("escapes workspace", ex._tool_grep("SECRET_FUNC", ".."))
            self.assertIn("escapes workspace", ex._tool_find("secret.py", ".."))
            self.assertIn("escapes workspace", ex._tool_ls(".."))

    def test_exec_artifact_redacts_command_secrets(self):
        with tempfile.TemporaryDirectory() as workspace:
            ex = FreecodeExecutor(workspace=workspace, llm_client=MagicMock())

            ex._tool_run_cmd(f"API_KEY=supersecret {sys.executable} -c \"print('ok')\"")

            manifest = os.path.join(workspace, ".gsd", "artifacts", ex._trace_id, "manifest.jsonl")
            with open(manifest, encoding="utf-8") as f:
                entry = json.loads(next(line for line in f if line.strip()))
            with open(os.path.join(workspace, entry["metadata_path"]), encoding="utf-8") as f:
                metadata = json.load(f)
            self.assertNotIn("supersecret", metadata["command"])
            self.assertIn("[REDACTED]", metadata["command"])

    def test_file_artifact_manifest_rebuilds_changed_files(self):
        with tempfile.TemporaryDirectory() as workspace:
            ex = FreecodeExecutor(workspace=workspace, llm_client=MagicMock())

            result = ex._tool_write_file("app.py", "print(1)\n")

            self.assertIn("wrote app.py", result)
            self.assertEqual(ex._artifact_store.rebuild_changed_files(), ["app.py"])

    def test_gai_native_done_blocks_changed_files_without_test_after_write(self):
        ex = make_executor()
        structured = (
            "<done>\n"
            "evidence: wrote file\n"
            "changed_files: app.py\n"
            "tests: not run\n"
            "residual_risks: tests missing\n"
            "scope_blockers: none\n"
            "</done>"
        )
        ex.llm_client.generate = AsyncMock(side_effect=[
            '<read_file path="app.py" />',
            '<write_file path="app.py">print(1)\n</write_file>',
            structured,
        ])
        with tempfile.TemporaryDirectory() as workspace:
            ex.workspace = workspace
            with open(os.path.join(workspace, "app.py"), "w", encoding="utf-8") as f:
                f.write("print(0)\n")

            result = run(ex.run({
                "spec": "update app.py",
                "freecode_gai": True,
                "allowed_write_paths": ["app.py"],
                "required_reading_paths": ["app.py"],
            }, max_turns=3))

            self.assertFalse(result["success"])
            self.assertIn("post-exec", result["summary"])


# ── 2. <think> / <channel> tag stripping ─────────────────────────────────────

def strip_think(text: str) -> str:
    """Replicate the sanitization from freecode_executor.run()."""
    text = re.sub(r'<\|?/?think\|?>[\s\S]*?(?:<\|?/?think\|?>|$)', '', text, flags=re.DOTALL).strip()
    text = re.sub(r'<\|?channel\|?>[\s\S]*?(?:<\|?/?channel\|?>|$)', '', text, flags=re.DOTALL).strip()
    return text


class TestThinkTagStripping(unittest.TestCase):

    def test_standard_think_tags_removed(self):
        raw = "<think>let me reason step by step</think><run_cmd cmd='pytest' />"
        self.assertEqual(strip_think(raw), "<run_cmd cmd='pytest' />")

    def test_lmstudio_pipe_think_tags_removed(self):
        raw = "<|think|>reasoning here<|/think|><run_cmd cmd='ls' />"
        result = strip_think(raw)
        self.assertNotIn("think", result)
        self.assertIn("<run_cmd", result)

    def test_unclosed_think_tag_strips_to_end(self):
        """Unclosed <|think|> eats the rest of the string."""
        raw = "<|think|>I will think about this forever..."
        self.assertEqual(strip_think(raw), "")

    def test_multiline_think_block_removed(self):
        raw = (
            "<think>\n"
            "line one\n"
            "  step two: consider edge cases\n"
            "  step three: write code\n"
            "</think>\n"
            "<write_file path='x.py'>code here</write_file>"
        )
        result = strip_think(raw)
        self.assertNotIn("<think>", result)
        self.assertNotIn("line one", result)
        self.assertIn("<write_file", result)

    def test_channel_tag_removed(self):
        raw = "<|channel|>internal data<|channel|><done>all good</done>"
        result = strip_think(raw)
        self.assertNotIn("channel", result)
        self.assertIn("<done>", result)

    def test_think_before_replace_tool(self):
        raw = "<think>I should replace line 42</think><replace file='a.py'><old>x</old><new>y</new></replace>"
        result = strip_think(raw)
        self.assertNotIn("<think>", result)
        self.assertIn("<replace", result)

    def test_no_tags_unchanged(self):
        raw = "<run_cmd cmd='python3.11 -m pytest tests/ -v' />"
        self.assertEqual(strip_think(raw), raw)

    def test_empty_think_block_removed(self):
        raw = "<think></think><done>task complete</done>"
        result = strip_think(raw)
        self.assertNotIn("<think>", result)
        self.assertIn("<done>", result)

    def test_think_inside_preserves_tool_after(self):
        """Tool call after stripping is still parseable."""
        raw = "<think>Step 1: read.\nStep 2: replace.</think><read_file path='foo.py' />"
        result = strip_think(raw)
        ex = make_executor()
        tool = ex._parse_tool_call(result)
        self.assertIsNotNone(tool)
        self.assertEqual(tool["tool"], "read_file")
        self.assertEqual(tool["path"], "foo.py")


# ── 3. run_cmd loop detection ─────────────────────────────────────────────────

def normalize_cmd(cmd_raw: str) -> str:
    """Replicate normalization from freecode_executor.run()."""
    return re.split(r'\s*[|>]', cmd_raw)[0].strip()


def should_block(counts: dict, cmd_key: str) -> bool:
    """Replicate the BLOCK condition from freecode_executor.run()."""
    total = sum(counts.values())
    return counts.get(cmd_key, 0) >= 3 or total >= 6


class TestLoopDetection(unittest.TestCase):

    # ── normalization ─────────────────────────────────────────

    def test_pipe_variants_produce_same_key(self):
        """All tail-variant pytest commands normalize to the same key."""
        variants = [
            "python3.11 -m pytest tests/ -v 2>&1 | tail -20",
            "python3.11 -m pytest tests/ -v 2>&1 | tail -60",
            "python3.11 -m pytest tests/ -v 2>&1 | tail -80",
            "python3.11 -m pytest tests/ -v 2>&1 | head -40",
        ]
        keys = {normalize_cmd(v) for v in variants}
        self.assertEqual(len(keys), 1, f"Expected 1 unique key, got: {keys}")

    def test_simple_pipe_stripped(self):
        cmd = "pytest tests/ | tail -20"
        key = normalize_cmd(cmd)
        self.assertEqual(key, "pytest tests/")

    def test_redirect_stripped(self):
        cmd = "cat file.txt > output.txt"
        self.assertEqual(normalize_cmd(cmd), "cat file.txt")

    def test_no_pipe_no_change(self):
        cmd = "python3.11 -m pytest tests/ -v"
        self.assertEqual(normalize_cmd(cmd), cmd)

    def test_simple_ls_no_change(self):
        self.assertEqual(normalize_cmd("ls -la"), "ls -la")

    # ── per-command threshold (>= 3) ─────────────────────────

    def test_count_3_blocks(self):
        counts = {"pytest tests/": 3}
        self.assertTrue(should_block(counts, "pytest tests/"))

    def test_count_2_no_block(self):
        counts = {"pytest tests/": 2}
        self.assertFalse(should_block(counts, "pytest tests/"))

    def test_count_4_blocks(self):
        counts = {"pytest tests/": 4}
        self.assertTrue(should_block(counts, "pytest tests/"))

    # ── total threshold (>= 6) ────────────────────────────────

    def test_total_6_across_different_commands_blocks(self):
        counts = {"pytest": 2, "ls": 2, "cat file.py": 2}
        self.assertTrue(should_block(counts, "pytest"))

    def test_total_5_no_block(self):
        counts = {"pytest": 2, "ls": 2, "cat file.py": 1}
        self.assertFalse(should_block(counts, "pytest"))

    def test_total_6_blocks_even_low_individual_count(self):
        """Command with count=1 is still blocked if total across all is 6."""
        counts = {"pytest": 3, "ls": 2, "cat file.py": 1}
        self.assertEqual(sum(counts.values()), 6)
        self.assertTrue(should_block(counts, "cat file.py"))

    def test_pipe_variants_accumulate_to_trigger_block(self):
        """3 different tail-variant pytest calls accumulate on the same key → BLOCK."""
        counts: dict = {}
        cmds = [
            "pytest tests/ -v | tail -20",
            "pytest tests/ -v | tail -50",
            "pytest tests/ -v | head -30",
        ]
        for cmd in cmds:
            key = normalize_cmd(cmd)
            counts[key] = counts.get(key, 0) + 1

        key = normalize_cmd(cmds[0])
        self.assertEqual(counts[key], 3)
        self.assertTrue(should_block(counts, key))

    def test_different_commands_do_not_cross_pollute(self):
        """pytest and ls are counted independently."""
        counts = {"pytest tests/": 2, "ls -la": 1}
        self.assertFalse(should_block(counts, "pytest tests/"))
        self.assertFalse(should_block(counts, "ls -la"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
