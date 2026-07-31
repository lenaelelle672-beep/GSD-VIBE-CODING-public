import asyncio
import json
import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from audit.trace import get_trace_id, new_trace_id, record_audit_event, reset_audit_context, start_audit_context
from core.artifact_store import ArtifactStore
from core.post_exec_guard import PostExecGuard
from utils.subprocess_env import sanitized_subprocess_env


# ── FreecodeTeam dataclasses (AgentSpawn + CodeR pattern) ────────────────────

@dataclass
class TaskNode:
    """CodeR-style task graph node — one worker's scope."""
    id: str
    role: str            # "test_writer" | "implementer" | "refactor"
    files: List[str]     # files this worker is authorised to touch
    assignment: str      # worker-specific instruction
    depends_on: List[str] = field(default_factory=list)
    wave: int = 2        # 1=TDD test pass, 2=implementation, 3=cleanup

@dataclass
class WorkerResult:
    """Structured result from one FreecodeExecutor worker."""
    task_id: str
    changed_files: List[str]
    summary: str         # ≤500-char structured JSON summary
    success: bool
    turns_used: int


@dataclass
class ActionReviewDecision:
    """Verifier verdict for one draft action."""
    decision: str = "approve"
    reason: str = ""
    safe_to_execute: bool = True
    action_to_execute: str = "use_draft"


class FreecodeExecutor:
    """
    Python 版 Freecode Agentic Executor。

    设计目标：
    1. XML tool protocol（替代单轮文本补丁）
    2. Agentic loop（可纠错）
    3. 强制 pre-read（降低漂移）
    4. 与 GSD 现有 llm_client / context_optimizer 对齐
    """

    MAX_TURNS = 40
    MAX_OUTPUT = 32000
    MAX_FILE_CHARS = 40000

    # ── Adaptive Threshold Profiles ────────────────────────────────────────
    # "normal" profile matches the original hardcoded values for backward compat.
    THRESHOLD_PROFILES = {
        "conservative": {
            "read_block": 3, "read_exit": 5,
            "cmd_block": 2, "cmd_total": 4,
            "file_turns": 7,
            "read_only_block": 3, "read_only_exit": 5,
        },
        "normal": {
            "read_block": 3, "read_exit": 5,
            "cmd_block": 3, "cmd_total": 6,
            "file_turns": 10,
            "read_only_block": 3, "read_only_exit": 4,
            "duplicate_read_block": 1, "zero_gain_block": 2,
        },
        "aggressive": {
            "read_block": 5, "read_exit": 7,
            "cmd_block": 4, "cmd_total": 8,
            "file_turns": 14,
            "read_only_block": 4, "read_only_exit": 5,
            "duplicate_read_block": 2, "zero_gain_block": 3,
        },
    }

    # ── FreecodeTeam constants (AgentSpawn pattern) ─────────────────────────
    _TEAM_COMPLEXITY_THRESHOLD = 30   # score ≥ this → team mode
    _TEAM_MAX_WORKERS = 3             # semaphore cap for lane concurrency
    _WORKER_MAX_TURNS = 20            # each worker gets half the main budget
    _TEAM_WAVE_TIMEOUT_SECS = 1800    # D2 fix: per-wave timeout (30 min = 20 turns × 90s avg)

    GAI_NO_WRITE_SENTINEL = ".gsd/__gai_no_write_scope__"
    READ_ONLY_TOOLS = {"read_file", "read_outline", "grep", "find", "ls"}
    WRITE_TOOLS = {"replace", "write_file"}
    GAI_CLOSEOUT_FIELDS = {
        "evidence": ("evidence",),
        "changed_files": ("changed_files", "changed files"),
        "tests": ("tests", "test_result", "test result", "tests_run", "tests run"),
        "residual_risks": ("residual_risks", "residual risks", "risks"),
        "scope_blockers": ("scope_blockers", "scope blockers", "blockers"),
    }
    WRITE_LIKE_COMMAND_RE = re.compile(
        r"(^|[;&|]\s*)(rm|mv|cp|mkdir|touch|chmod|chown)\b"
        r"|\b(npm\s+(?:install|i)|pnpm\s+add|yarn\s+add|pip\s+install|poetry\s+add)\b"
        r"|\b(?:open\s*\([^)]*,\s*['\"][wa+x]|write_text\s*\(|write_bytes\s*\()"
        r"|(?<!2)>\s*[^&]",
        re.IGNORECASE,
    )
    RUN_CMD_ESCAPE_RE = re.compile(r"(^|[=\s:/])\.\.(?:/|$)|(^|[=\s])~(?:/|$)|(?<!\w)/(?:Users|private|tmp|var|etc|home|root)\b")
    VERIFICATION_COMMAND_RE = re.compile(
        r"^(?:[\w./-]*python(?:3(?:\.\d+)?)?\s+-m\s+pytest\b|"
        r"[\w./-]*python(?:3(?:\.\d+)?)?\s+-m\s+py_compile\b|"
        r"pytest\b|unittest\b|mvn\s+(?:-q\s+)?(?:test|compile)\b|gradle\s+test\b|"
        r"npm\s+(?:test|run\s+build)\b|pnpm\s+(?:test|build)\b|yarn\s+(?:test|build)\b|"
        r"bun\s+test\b|cargo\s+test\b|go\s+test\b|vitest\b|jest\b|tsc\b|py_compile\b)",
        re.IGNORECASE,
    )
    READ_ONLY_COMMAND_RE = re.compile(
        r"^(?:find|ls|rg|grep|pwd|git\s+status|git\s+diff|git\s+log)\b",
        re.IGNORECASE,
    )

    DANGEROUS_COMMAND_PATTERNS = [
        "rm ", "rm\t", ":(){:|:&};:",
        "sudo ", "su ",
        "git push", "git reset --hard", "git clean -f", "git add", "git commit", "git checkout",
        "dd ", "mkfs", "fdisk", "parted",
        "shutdown", "reboot", "halt",
        "curl | sh", "wget | sh", "bash <(",
    ]

    FORBIDDEN_IN_AGENT_CONTEXT = [
        "git add", "git commit", "git checkout", "git reset",
        "git stash", "git merge", "git rebase", "git push",
    ]

    def __init__(self, workspace: str, llm_client, context_optimizer=None, memory=None):
        self.workspace = workspace
        self.llm_client = llm_client
        self.context_optimizer = context_optimizer
        self.memory = memory  # LanceDBMemory instance for error pattern self-learning
        self.logger = logging.getLogger("FreecodeExecutor")
        self._replace_failures: Dict[str, int] = {}
        self._attempt_touched_files: Set[str] = set()
        self._attempt_original_contents: Dict[str, Optional[str]] = {}
        self._allowed_write_paths: Set[str] = set()
        self._path_aliases: Dict[str, str] = {}
        self._test_command_hint: str = ""
        self._trace_id: str = ""
        self._contract_id: str = ""
        self._task_id: str = ""
        self._iteration: int = 0
        self._artifact_store: Optional[ArtifactStore] = None
        self._exec_action_seq: int = 0
        self._post_exec_guard = PostExecGuard()
        self._status_reporter = None

        # Adaptive thresholds: select profile once per executor lifetime
        self._current_thresholds = self._select_threshold_profile()

    def reset_attempt_tracking(self):
        self._attempt_touched_files = set()
        self._attempt_original_contents = {}

    def _select_threshold_profile(self) -> Dict[str, int]:
        """
        Select adaptive threshold profile based on historical error pattern success rates.
        - success_rate > 70% → "aggressive" (more lenient thresholds)
        - success_rate > 40% → "normal"
        - success_rate <= 40% → "conservative" (stricter thresholds)
        - no data → "normal" (default, matches old hardcoded values)
        """
        if self.memory is not None and hasattr(self.memory, "get_error_pattern_stats"):
            try:
                stats = self.memory.get_error_pattern_stats()
                overall_rate = stats.get("overall_success_rate", 0.0)
                total = stats.get("total_observations", stats.get("total_patterns", 0))
                if total >= 3:  # Need at least 3 observations to make a data-driven decision
                    if overall_rate > 70.0:
                        self.logger.info(
                            f"📊 [AdaptiveThreshold] 选择 'aggressive' profile "
                            f"(success_rate={overall_rate:.1f}%, patterns={total})"
                        )
                        return dict(self.THRESHOLD_PROFILES["aggressive"])
                    elif overall_rate > 40.0:
                        self.logger.info(
                            f"📊 [AdaptiveThreshold] 选择 'normal' profile "
                            f"(success_rate={overall_rate:.1f}%, patterns={total})"
                        )
                        return dict(self.THRESHOLD_PROFILES["normal"])
                    else:
                        self.logger.info(
                            f"📊 [AdaptiveThreshold] 选择 'conservative' profile "
                            f"(success_rate={overall_rate:.1f}%, patterns={total})"
                        )
                        return dict(self.THRESHOLD_PROFILES["conservative"])
            except Exception as e:
                self.logger.debug(f"AdaptiveThreshold 统计读取异常，使用默认: {e}")

        # Default: normal profile (matches original hardcoded values)
        return dict(self.THRESHOLD_PROFILES["normal"])

    def _record_error_if_memory(
        self,
        error_type: str,
        tool_name: str,
        trigger_condition: str,
        resolution: str,
        file_pattern: str,
        context_snippet: str,
    ):
        """Record an error pattern to memory if memory is available. Never raises."""
        if self.memory is not None and hasattr(self.memory, "record_error_pattern"):
            try:
                self.memory.record_error_pattern(
                    error_type=error_type,
                    tool_name=tool_name,
                    trigger_condition=trigger_condition,
                    resolution=resolution,
                    file_pattern=file_pattern,
                    context_snippet=context_snippet,
                )
            except Exception as e:
                self.logger.debug(f"error_pattern 记录跳过: {e}")

    def restore_attempt_files(self) -> List[str]:
        restored = []
        for file_path, original_content in self._attempt_original_contents.items():
            full_path = os.path.join(self.workspace, file_path)
            try:
                if original_content is None:
                    if os.path.exists(full_path):
                        os.remove(full_path)
                else:
                    parent = os.path.dirname(full_path)
                    if parent:
                        os.makedirs(parent, exist_ok=True)
                    with open(full_path, "w", encoding="utf-8") as f:
                        f.write(original_content)
                restored.append(file_path)
            except Exception as e:
                self.logger.warning(f"⚠️ [FreecodeRollback] 恢复失败 {file_path}: {e}")
        self.reset_attempt_tracking()
        return restored

    def _record_preimage(self, rel_path: str):
        if rel_path in self._attempt_original_contents:
            return
        full_path = os.path.join(self.workspace, rel_path)
        if not os.path.exists(full_path):
            self._attempt_original_contents[rel_path] = None
            return
        try:
            with open(full_path, "r", encoding="utf-8", errors="ignore") as f:
                self._attempt_original_contents[rel_path] = f.read()
        except Exception:
            self._attempt_original_contents[rel_path] = None

    def direct_write_file(self, path: str, content: str, enforce_scope: bool = False) -> str:
        """供外部组件复用的统一写文件入口。"""
        path, path_error = self._workspace_rel_path(path)
        if path_error:
            return f"ERROR: {path_error}"
        if enforce_scope:
            scope_error = self._check_write_scope(path)
            if scope_error:
                return scope_error

        syntax_ok, syntax_err = self._pre_write_syntax_check(path, content)
        if not syntax_ok:
            return f"ERROR: SyntaxError detected before write.\n{syntax_err}"

        full = os.path.join(self.workspace, path)
        try:
            parent = os.path.dirname(full)
            if parent:
                os.makedirs(parent, exist_ok=True)
            self._record_preimage(path)
            with open(full, "w", encoding="utf-8") as f:
                f.write(content)
            self._attempt_touched_files.add(path)
            self._record_file_artifact(path, "direct_write_file", self._attempt_original_contents.get(path), content)
            return f"wrote {path} ({len(content)} bytes)"
        except Exception as e:
            return f"ERROR: failed to write {path}: {e}"

    async def run(self, context: Dict[str, Any], max_turns: int = None) -> Dict[str, Any]:
        # 每次 run() 都重置替换失败计数，无论走哪条路径（M3 fix）
        self._replace_failures = {}
        self.reset_attempt_tracking()
        self._path_aliases = dict(context.get("path_aliases") or {})
        self._allowed_write_paths = self._normalize_allowed_path_set(context.get("allowed_write_paths") or [])
        self._test_command_hint = self._to_text(context.get("test_command", "")).strip()
        incoming_trace_id = self._to_text(context.get("trace_id", "")).strip() or get_trace_id()
        owns_trace_context = not bool(incoming_trace_id)
        self._trace_id = incoming_trace_id or new_trace_id("freecode")
        self._contract_id = self._to_text(context.get("contract_id", "")).strip()
        self._task_id = self._to_text(context.get("task_id", "")).strip()
        self._iteration = int(context.get("iteration", 0) or 0)
        self._status_reporter = context.get("status_reporter")
        self._artifact_store = ArtifactStore(self.workspace, self._trace_id)
        self._exec_action_seq = 0
        start_audit_context(self._trace_id, task_id=self._task_id, contract_id=self._contract_id)
        gai_native = self._is_gai_native_context(context)
        team_mode = context.get("team_mode", "auto")
        team_mode_reason = self._to_text(context.get("team_mode_reason", "")).strip()

        # ── Phase 0: Complexity gate (AgentSpawn adaptive spawning) ──────────
        # Only assess when called from top-level (not from a worker itself).
        # Workers pass _worker_mode=True to skip team routing.
        if not context.get("_worker_mode"):
            should_team = False
            metrics = None
            if team_mode == "force_team":
                should_team = True
                self.logger.info(f"🐝 [FreecodeTeam] 控制平面强制开启团队模式: {team_mode_reason}")
            elif team_mode != "force_solo":
                should_team, metrics = self._assess_complexity(context)
                if should_team:
                    self.logger.info(
                        f"🐝 [FreecodeTeam] 复杂度评分={metrics['score']:.1f} ≥ {self._TEAM_COMPLEXITY_THRESHOLD} "
                        f"(files={metrics['file_count']}, spec_lines={metrics['spec_lines']:.0f}, "
                        f"modules={metrics['multi_module']}, complexity={metrics['complexity_words']}) — 升级团队模式"
                    )
            else:
                self.logger.info(f"🪖 [FreecodeSolo] 控制平面强制单核执行: {team_mode_reason}")

            if should_team:
                tasks = await self._decompose_tasks(context)
                if len(tasks) >= 2:
                    # D5 fix: 将调用方的 max_turns 预算传入团队，workers 按此上限运行
                    caller_budget = max_turns or self.MAX_TURNS
                    result = await self._run_team(tasks, context, caller_budget=caller_budget)
                    result.setdefault("trace_id", self._trace_id)
                    result.setdefault("contract_id", self._contract_id)
                    reset_audit_context(clear_trace=owns_trace_context)
                    return result
                self.logger.info("🐝 [FreecodeTeam] 任务分解不足2个，回退 solo 路径")

        turns_limit = max_turns or self.MAX_TURNS

        def _finish_result(
            changed: Set[str],
            summary: str,
            turns_used: int,
            success: bool,
            closeout_complete: bool = False,
            closeout_missing_fields: Optional[List[str]] = None,
        ) -> Dict[str, Any]:
            result = {
                "changed_files": sorted(changed),
                "summary": summary,
                "turns_used": turns_used,
                "success": success,
            }
            if gai_native:
                result.update({
                    "gai_native": True,
                    "closeout_complete": closeout_complete,
                    "closeout_missing_fields": closeout_missing_fields or [],
                })
            result["trace_id"] = self._trace_id
            result["contract_id"] = self._contract_id
            if self._artifact_store is not None:
                result["artifact_manifest"] = os.path.relpath(self._artifact_store.manifest_path, self.workspace)
            reset_audit_context(clear_trace=owns_trace_context)
            return result

        system_prompt = self._build_system_prompt(role=context.get("role_name"), context=context)  # M1 fix
        initial_message = self._build_initial_message(context)

        messages: List[Dict[str, str]] = [{"role": "user", "content": initial_message}]
        changed_files = set()
        last_summary = ""

        # 按文件统计 turn，防止单文件死循环
        file_turns: Dict[str, int] = {}
        # 已读文件计数，防止重复 read 死循环
        read_counts: Dict[str, int] = {}
        # 连续只读不写计数，防止在多个文件间来回 read/ls/grep
        read_only_streak = 0
        # 信息增益追踪：重复读取/搜索不应消耗完整探索预算
        exploration_signatures: Set[str] = set()
        zero_gain_streak = 0
        # run_cmd 重复计数，防止 pytest 等命令死循环
        run_cmd_counts: Dict[str, int] = {}
        # 当前轮次的特殊指令（注入 [NOW] 段，提高权重）
        loop_nudge: str = ""
        last_write_turn = -1
        last_test_turn = -1
        forced_failure = False
        final_decision_requested = False

        for turn in range(turns_limit):
            if self.context_optimizer:
                try:
                    token_estimate = sum(len(m.get("content", "")) for m in messages) // 4
                    action = self.context_optimizer.should_compact_or_reset(
                        messages=messages,
                        current_tokens=token_estimate
                    )
                    if action == "RESET":
                        summary = await self.context_optimizer.extract_checkpoint_summary(
                            self.llm_client,
                            str(messages)
                        )
                        messages = [
                            {"role": "user", "content": f"[上下文已压缩]\n{summary}\n\n继续未完成任务。"}
                        ]
                    elif action == "COMPACT" and len(messages) > 12:
                        messages = messages[:1] + messages[-10:]
                    elif action == "WARN":  # [P1-1]
                        ratio = self.context_optimizer.get_context_usage_ratio(messages)
                        self.logger.warning(f"⚠️ [P1-1] 上下文已用 {ratio:.0%}，接近压缩阈值，建议尽快收敛")
                except Exception as e:
                    self.logger.warning(f"ContextOptimizer failed: {e}")

            prompt = self._format_messages(messages, loop_nudge=loop_nudge)

            try:
                response = await asyncio.wait_for(
                    self._infer(prompt, system_prompt, context, turn, messages),
                    timeout=300
                )
            except asyncio.TimeoutError:
                self.logger.warning(f"Turn {turn + 1} timeout")
                break
            except Exception as e:
                self.logger.error(f"LLM call failed at turn {turn + 1}: {e}")
                break

            if not response:
                messages.append({"role": "assistant", "content": ""})
                messages.append({"role": "user", "content": "<result>ERROR: empty model response</result>"})
                continue

            # 剥离本地模型思维链标签，防止污染 XML tool call 解析
            response = re.sub(r'<\|?/?think\|?>[\s\S]*?(?:<\|?/?think\|?>|$)', '', response, flags=re.DOTALL).strip()
            response = re.sub(r'<\|?channel\|?>[\s\S]*?(?:<\|?/?channel\|?>|$)', '', response, flags=re.DOTALL).strip()
            self.logger.info(f"[Turn {turn+1}] raw response ({len(response)} chars): {response[:300]!r}")
            tool_call = self._parse_tool_call(response)
            if not tool_call:
                self.logger.info(
                    f"[Turn {turn+1}] _parse_tool_call returned None for response: {response[:200]!r}"
                )
                if re.search(r'<(?:run_cmd|ls|find|grep|read_file|read_outline)\b', response or ""):
                    read_only_streak += 1
                    history_read_only_streak = self._history_read_only_streak(messages) + read_only_streak
                    if history_read_only_streak >= self._current_thresholds["read_only_exit"]:
                        self._record_error_if_memory(
                            "read_only_streak", "malformed_read_only",
                            f"history_read_only_streak>={self._current_thresholds['read_only_exit']}",
                            "blocked" if not final_decision_requested else "forced_exit", "",
                            f"streak={history_read_only_streak} changed_files={len(changed_files)} final_decision_requested={final_decision_requested}"
                        )
                        if not final_decision_requested:
                            block = self._gai_final_decision_block(
                                "BLOCKED: malformed read-only exploration loop. The next action must write or report a real blocker."
                            )
                            truncated = self._truncate(block, self.MAX_OUTPUT)
                            messages.append({"role": "assistant", "content": response})
                            messages.append({"role": "user", "content": f"<result>\n{truncated}\n</result>"})
                            loop_nudge = self._gai_final_decision_nudge()
                            final_decision_requested = True
                            continue
                        return _finish_result(
                            changed_files,
                            "stopped read-only action loop; model kept emitting malformed exploration tools after the final write-or-blocked decision turn",
                            turn + 1,
                            bool(changed_files),
                        )
                result = (
                    "ERROR: Unrecognized output. You must output exactly one XML tool call: "
                    "<read_file/>, <replace>, <write_file>, <run_cmd/>, <grep/>, <find/>, <ls/>, <read_outline/>, or <done>."
                )
                truncated = self._truncate(result, self.MAX_OUTPUT)
                messages.append({"role": "assistant", "content": response})
                messages.append({"role": "user", "content": f"<result>\n{truncated}\n</result>"})
                continue

            tool = tool_call.get("tool")

            if tool == "done":
                last_summary = tool_call.get("summary", "Task complete").strip() or "Task complete"
                if gai_native and not changed_files and self._has_real_writable_target(context):
                    if self._is_structured_blocker(last_summary):
                        return _finish_result(
                            changed_files,
                            last_summary,
                            turn + 1,
                            False,
                            closeout_complete=True,
                        )
                    if not final_decision_requested:
                        block = self._gai_final_decision_block(
                            "BLOCKED: <done> without code changes is not enough when real writable targets exist."
                        )
                        truncated = self._truncate(block, self.MAX_OUTPUT)
                        messages.append({"role": "assistant", "content": response})
                        messages.append({"role": "user", "content": f"<result>\n{truncated}\n</result>"})
                        loop_nudge = self._gai_final_decision_nudge()
                        final_decision_requested = True
                        continue
                    return _finish_result(
                        changed_files,
                        "stopped final decision turn; <done> did not include an explicit structured blocker",
                        turn + 1,
                        False,
                    )
                if gai_native:
                    missing_fields = self._missing_gai_closeout_fields(last_summary)
                    if missing_fields:
                        result = self._gai_closeout_block(missing_fields)
                        truncated = self._truncate(result, self.MAX_OUTPUT)
                        messages.append({"role": "assistant", "content": response})
                        messages.append({"role": "user", "content": f"<result>\n{truncated}\n</result>"})
                        loop_nudge = self._loop_nudge_for_block(result)
                        continue
                    artifact_paths = []
                    if self._artifact_store is not None and os.path.exists(self._artifact_store.manifest_path):
                        artifact_paths.append(os.path.relpath(self._artifact_store.manifest_path, self.workspace))
                    guard = self._post_exec_guard.run(
                        changed_files=changed_files,
                        allowed_write_paths=self._allowed_write_paths,
                        tests_seen_after_write=(not changed_files or last_test_turn > last_write_turn),
                        artifact_paths=artifact_paths,
                    )
                    if not guard.ok:
                        result = guard.render_block()
                        last_summary = result
                        forced_failure = True
                        truncated = self._truncate(result, self.MAX_OUTPUT)
                        messages.append({"role": "assistant", "content": response})
                        messages.append({"role": "user", "content": f"<result>\n{truncated}\n</result>"})
                        loop_nudge = "CRITICAL: post-exec guard failed. Run the required tests/compile or report scope_blockers."
                        continue
                # success=True whenever <done> is called, even without file changes
                # (implementation may already exist and pass tests)
                return _finish_result(
                    changed_files,
                    last_summary,
                    turn + 1,
                    True,
                    closeout_complete=True,
                )

            loop_nudge = ""  # reset each turn

            final_decision_read_only = tool in self.READ_ONLY_TOOLS or (
                tool == "run_cmd" and not self._is_test_command(self._to_text(tool_call.get("cmd", "")))
            )
            if final_decision_requested and (final_decision_read_only or tool == "run_cmd"):
                self._record_error_if_memory(
                    "read_only_streak", tool,
                    "final_decision_ignored",
                    "forced_exit", "",
                    f"changed_files={len(changed_files)}"
                )
                return _finish_result(
                    changed_files,
                    "stopped read-only action loop; model ignored the final write-or-blocked decision turn",
                    turn + 1,
                    bool(changed_files),
                )

            state_block = self._state_forbidden_action(
                tool_call, messages, context,
                final_decision_requested=final_decision_requested,
            )
            if state_block:
                if "READY_TO_EDIT" not in state_block:
                    self.logger.info(
                        f"[Turn {turn+1}] state_forbidden_action BLOCKED tool={tool}: "
                        f"{state_block[:200]}"
                    )
                if "READY_TO_EDIT" in state_block:
                    self._record_error_if_memory(
                        "read_only_streak", tool,
                        "state=READY_TO_EDIT",
                        "blocked" if not final_decision_requested else "forced_exit", "",
                        f"changed_files={len(changed_files)} final_decision_requested={final_decision_requested}"
                    )
                    if not final_decision_requested:
                        truncated = self._truncate(self._gai_final_decision_block(state_block), self.MAX_OUTPUT)
                        messages.append({"role": "assistant", "content": response})
                        messages.append({"role": "user", "content": f"<result>\n{truncated}\n</result>"})
                        loop_nudge = self._gai_final_decision_nudge()
                        final_decision_requested = True
                        continue
                    return _finish_result(
                        changed_files,
                        "stopped read-only action-state loop; model kept exploring after READY_TO_EDIT and ignored the final write-or-blocked decision turn",
                        turn + 1,
                        bool(changed_files),
                    )
                truncated = self._truncate(state_block, self.MAX_OUTPUT)
                messages.append({"role": "assistant", "content": response})
                messages.append({"role": "user", "content": f"<result>\n{truncated}\n</result>"})
                loop_nudge = self._loop_nudge_for_block(state_block)
                continue

            history_read_only_streak = self._history_read_only_streak(messages)
            if tool in self.READ_ONLY_TOOLS or (
                tool == "run_cmd" and not self._is_test_command(self._to_text(tool_call.get("cmd", "")))
            ):
                history_read_only_streak += 1
                if history_read_only_streak >= self._current_thresholds["read_only_exit"]:
                    self._record_error_if_memory(
                        "read_only_streak", tool,
                        f"history_read_only_streak>={self._current_thresholds['read_only_exit']}",
                        "blocked" if not final_decision_requested else "forced_exit", "",
                        f"streak={history_read_only_streak} changed_files={len(changed_files)} final_decision_requested={final_decision_requested}"
                    )
                    if not final_decision_requested:
                        block = self._gai_final_decision_block(
                            "BLOCKED: read-only exploration budget exhausted. The next action must write or report a real blocker."
                        )
                        truncated = self._truncate(block, self.MAX_OUTPUT)
                        messages.append({"role": "assistant", "content": response})
                        messages.append({"role": "user", "content": f"<result>\n{truncated}\n</result>"})
                        loop_nudge = self._gai_final_decision_nudge()
                        final_decision_requested = True
                        continue
                    return _finish_result(
                        changed_files,
                        "stopped read-only action loop; model kept exploring after the final write-or-blocked decision turn",
                        turn + 1,
                        bool(changed_files),
                    )

            # ── Pre-execution loop detection ──
            # These checks run BEFORE _dispatch_tool so the model receives BLOCKED,
            # not the real command output, forcing it to change behavior.

            pre_block: str = ""

            if tool == "read_file":
                path = tool_call.get("path", "")
                read_counts[path] = read_counts.get(path, 0) + 1
                if read_counts[path] >= self._current_thresholds["read_exit"]:
                    self._record_error_if_memory(
                        "read_loop", "read_file",
                        f"read_count>={self._current_thresholds['read_exit']}",
                        "forced_exit", path,
                        f"file={path} reads={read_counts[path]}"
                    )
                    return _finish_result(
                        changed_files,
                        f"stopped repeated read loop on {path}; model kept reading without producing a write operation",
                        turn + 1,
                        bool(changed_files),
                    )
                if read_counts[path] >= self._current_thresholds["read_block"]:
                    pre_block = (
                        f"BLOCKED: '{path}' has been read {read_counts[path]} times. "
                        "You already know its contents. STOP reading. "
                        "Call <done> or fix code with <write_file>/<replace> NOW."
                    )
                    loop_nudge = f"CRITICAL: reading '{path}' BLOCKED. Act: <done> or fix code."
                    self._record_error_if_memory(
                        "read_loop", "read_file",
                        f"read_count>={self._current_thresholds['read_block']}",
                        "blocked", path,
                        f"file={path} reads={read_counts[path]}"
                    )
                elif read_counts[path] >= 2:
                    loop_nudge = (
                        f"WARNING: You have already read '{path}' {read_counts[path]} times. "
                        "Do not read it again. Use <write_file> or <replace> to act on what you know."
                    )

            if tool == "run_cmd":
                cmd_raw = tool_call.get("cmd", "")
                # Normalize: strip pipe/redirect variants so tail -20 and tail -60 count the same
                cmd_key = re.split(r'\s*[|>]', cmd_raw)[0].strip()
                run_cmd_counts[cmd_key] = run_cmd_counts.get(cmd_key, 0) + 1
                total_runs = sum(run_cmd_counts.values())
                self.logger.info(f"[loop] run_cmd count: key={cmd_key!r} n={run_cmd_counts[cmd_key]} total={total_runs}")
                if run_cmd_counts[cmd_key] >= self._current_thresholds["cmd_block"] or total_runs >= self._current_thresholds["cmd_total"]:
                    self._record_error_if_memory(
                        "cmd_loop", "run_cmd",
                        f"cmd_count>={self._current_thresholds['cmd_block']} or total>={self._current_thresholds['cmd_total']}",
                        "blocked", cmd_key,
                        f"cmd={cmd_key} count={run_cmd_counts[cmd_key]} total={total_runs}"
                    )
                    pre_block = (
                        f"BLOCKED: '{cmd_key}' has been run {run_cmd_counts[cmd_key]} times "
                        f"(total runs across all variants: {total_runs}). "
                        "You have already seen the test output. Repeating is FORBIDDEN.\n"
                        "Decide NOW:\n"
                        "  • Tests passing or partially passing → <done>summary</done>\n"
                        "  • Tests failing, fix is known → <write_file> or <replace>\n"
                        "  • Tests failing, cannot fix → <done>unable to fix remaining failures</done>\n"
                        "Output exactly one of those. No more run_cmd."
                    )
                    loop_nudge = (
                        f"CRITICAL: run_cmd BLOCKED (ran {total_runs} times total). "
                        "Call <done> or fix code. No further test runs."
                    )

            read_only_action = tool in {"read_file", "read_outline", "grep", "find", "ls"}
            read_only_shell_action = (
                tool == "run_cmd"
                and not self._is_test_command(self._to_text(tool_call.get("cmd", "")))
            )
            duplicate_exploration = False
            if read_only_action or read_only_shell_action:
                signature = self._read_only_action_signature(tool_call)
                duplicate_exploration = bool(signature and signature in exploration_signatures)
                if signature:
                    exploration_signatures.add(signature)
                if duplicate_exploration:
                    zero_gain_streak += 1
                    if zero_gain_streak >= self._current_thresholds["duplicate_read_block"] and not pre_block:
                        self._record_error_if_memory(
                            "zero_gain_read_only", tool,
                            f"duplicate_read>={self._current_thresholds['duplicate_read_block']}",
                            "blocked", "",
                            f"signature={signature} zero_gain_streak={zero_gain_streak}"
                        )
                        pre_block = self._zero_gain_read_only_block(
                            "The last read-only action repeats information already collected."
                        )
                        loop_nudge = self._gai_final_decision_nudge()
                        final_decision_requested = True

            if read_only_action or read_only_shell_action:
                read_only_streak += 1
                if read_only_streak >= self._current_thresholds["read_only_exit"]:
                    self._record_error_if_memory(
                        "read_only_streak", tool,
                        f"read_only_streak>={self._current_thresholds['read_only_exit']}",
                        "forced_exit", "",
                        f"streak={read_only_streak} changed_files={len(changed_files)}"
                    )
                    summary = (
                        "stopped read-only shell loop; model performed too many read-only commands without producing a write operation"
                        if read_only_shell_action else
                        "stopped read-only tool loop; model performed too many read/grep/ls actions without producing a write operation"
                    )
                    return _finish_result(changed_files, summary, turn + 1, bool(changed_files))
                if read_only_streak >= self._current_thresholds["read_only_block"] and not pre_block:
                    self._record_error_if_memory(
                        "read_only_streak", tool,
                        f"read_only_streak>={self._current_thresholds['read_only_block']}",
                        "blocked", "",
                        f"streak={read_only_streak}"
                    )
                    pre_block = (
                        "BLOCKED: you have performed too many read-only actions without making any code change. "
                        "STOP exploring. You must now either use <replace>/<write_file> to modify code, "
                        "or call structured <done> with scope_blockers explaining the real blocker."
                    )
                    loop_nudge = (
                        "CRITICAL: too many read-only actions with no writes. "
                        "Output exactly one of: <replace>, <write_file>, or structured <done> with scope_blockers."
                    )
                    final_decision_requested = True

            if pre_block:
                result = pre_block
            else:
                result = await self._dispatch_tool(tool_call)
                if tool in self.WRITE_TOOLS:
                    self.logger.info(
                        f"[Turn {turn+1}] _dispatch_tool({tool}) result: "
                        f"{result[:200] if result else 'None'}"
                    )

            if (read_only_action or read_only_shell_action) and not pre_block:
                if duplicate_exploration or not self._read_only_result_has_signal(tool_call, result):
                    if not duplicate_exploration:
                        zero_gain_streak += 1
                    if zero_gain_streak >= self._current_thresholds["zero_gain_block"]:
                        self._record_error_if_memory(
                            "zero_gain_read_only", tool,
                            f"zero_gain_streak>={self._current_thresholds['zero_gain_block']}",
                            "blocked", "",
                            f"zero_gain_streak={zero_gain_streak} changed_files={len(changed_files)}"
                        )
                        result = self._zero_gain_read_only_block(
                            "Recent read-only actions produced no new actionable information."
                        )
                        loop_nudge = self._gai_final_decision_nudge()
                        final_decision_requested = True
                else:
                    zero_gain_streak = 0

            target_file = tool_call.get("path") or tool_call.get("file")
            if target_file:
                file_turns[target_file] = file_turns.get(target_file, 0) + 1
                if file_turns[target_file] > self._current_thresholds["file_turns"]:
                    self._record_error_if_memory(
                        "file_edit_loop", "replace",
                        f"file_turns>{self._current_thresholds['file_turns']}",
                        "forced_exit", target_file,
                        f"file={target_file} turns={file_turns[target_file]}"
                    )
                    result = (
                        f"ERROR: 当前文件 {target_file} 修改超过 10 turn 未完成。"
                        "请用 <done> 汇报当前状态，由上层系统接管。"
                    )

            if tool == "run_cmd" and self._is_test_command(self._to_text(tool_call.get("cmd", ""))):
                last_test_turn = turn

            if tool in {"replace", "write_file"} and isinstance(result, str) and not result.startswith("ERROR"):
                path = tool_call.get("file") or tool_call.get("path")
                if path:
                    rel_path, path_error = self._workspace_rel_path(path)
                    changed_files.add(rel_path if not path_error else path)
                    read_counts.pop(path, None)  # 写入成功后清除读计数
                last_write_turn = turn
                read_only_streak = 0
                zero_gain_streak = 0
                exploration_signatures.clear()
            elif tool == "run_cmd" and isinstance(result, str):
                if self._is_test_command(self._to_text(tool_call.get("cmd", ""))):
                    read_only_streak = 0
                    zero_gain_streak = 0
                    exploration_signatures.clear()

            truncated = self._truncate(result, self.MAX_OUTPUT)
            messages.append({"role": "assistant", "content": response})
            messages.append({"role": "user", "content": f"<result>\n{truncated}\n</result>"})

        return _finish_result(
            changed_files,
            last_summary or "max turns reached or loop interrupted",
            turns_limit,
            bool(changed_files) and not forced_failure,
        )

    async def _dispatch_tool(self, tool_call: Dict[str, Any]) -> str:
        tool = tool_call.get("tool")

        if tool == "read_file":
            return self._tool_read_file(
                path=tool_call.get("path", ""),
                start=tool_call.get("start"),
                end=tool_call.get("end"),
            )

        if tool == "replace":
            return self._tool_replace(
                file_path=tool_call.get("file", ""),
                old=tool_call.get("old", ""),
                new=tool_call.get("new", ""),
            )

        if tool == "write_file":
            return self._tool_write_file(
                path=tool_call.get("path", ""),
                content=tool_call.get("content", ""),
            )

        if tool == "run_cmd":
            return self._tool_run_cmd(tool_call.get("cmd", ""))

        if tool == "grep":
            return self._tool_grep(
                pattern=tool_call.get("pattern", ""),
                path=tool_call.get("path", "."),
            )

        if tool == "find":
            return self._tool_find(
                name=tool_call.get("name", ""),
                path=tool_call.get("path", "."),
            )

        if tool == "ls":
            return self._tool_ls(tool_call.get("path", "."))

        if tool == "read_outline":
            return self._tool_read_outline(tool_call.get("path", ""))

        return f"ERROR: unsupported tool {tool}"

    def _resolve_path(self, path: str) -> str:
        if not path:
            return path
        normalized = path.replace("\\", "/")
        while normalized.startswith("./"):
            normalized = normalized[2:]
        return self._path_aliases.get(normalized, normalized)

    def _history_read_only_streak(self, messages: List[Dict[str, str]]) -> int:
        streak = 0
        for message in reversed(messages):
            if message.get("role") != "assistant":
                continue
            call = self._parse_tool_call(message.get("content", ""))
            if not call:
                continue
            tool = call.get("tool")
            if tool in self.WRITE_TOOLS or tool == "done":
                break
            if tool in self.READ_ONLY_TOOLS or (
                tool == "run_cmd" and not self._is_test_command(self._to_text(call.get("cmd", "")))
            ):
                streak += 1
                continue
            break
        return streak

    def _read_only_action_signature(self, tool_call: Dict[str, Any]) -> str:
        tool = tool_call.get("tool")
        if tool == "read_file":
            path = self._resolve_path(self._to_text(tool_call.get("path", "")))
            return f"read_file:{path}:{tool_call.get('start') or ''}:{tool_call.get('end') or ''}"
        if tool == "read_outline":
            path = self._resolve_path(self._to_text(tool_call.get("path", "")))
            return f"read_outline:{path}"
        if tool == "grep":
            pattern = self._to_text(tool_call.get("pattern", "")).strip().lower()
            path = self._resolve_path(self._to_text(tool_call.get("path", ".")) or ".")
            return f"grep:{path}:{pattern}"
        if tool == "find":
            name = self._to_text(tool_call.get("name", "")).strip().lower()
            path = self._resolve_path(self._to_text(tool_call.get("path", ".")) or ".")
            return f"find:{path}:{name}"
        if tool == "ls":
            path = self._resolve_path(self._to_text(tool_call.get("path", ".")) or ".")
            return f"ls:{path}"
        if tool == "run_cmd":
            cmd = self._to_text(tool_call.get("cmd", ""))
            cmd_key = re.split(r'\s*[|>]', cmd)[0].strip().lower()
            return f"run_cmd:{cmd_key}"
        return ""

    def _read_only_result_has_signal(self, tool_call: Dict[str, Any], result: str) -> bool:
        body = self._tool_result_body(result).strip()
        if not body or body.startswith(("ERROR:", "BLOCKED:", "FAILED:")):
            return False
        lowered = body.lower()
        tool = tool_call.get("tool")
        if tool == "grep" and "no matches found" in lowered:
            return False
        if tool == "find" and "no files found" in lowered:
            return False
        if tool == "ls" and lowered == "(empty)":
            return False
        if tool == "run_cmd" and "output_summary:\n(no output)" in lowered:
            return False
        return True

    @staticmethod
    def _zero_gain_read_only_block(reason: str) -> str:
        return (
            f"BLOCKED: zero-gain read-only exploration detected. {reason}\n"
            "You have enough information budget for this audit step. Output exactly one of: "
            "<replace>, <write_file>, or structured <done> with blocked: true, reason, "
            "missing_info_or_constraint, and attempted_audit_summary. No more read-only tools."
        )

    def _workspace_rel_path(self, path: str) -> Tuple[str, Optional[str]]:
        resolved = self._resolve_path(path)
        if not resolved:
            return resolved, "path is empty"
        normalized = resolved.replace("\\", "/")
        if normalized.startswith("~") or os.path.isabs(normalized) or re.match(r"^[A-Za-z]:", normalized):
            return normalized, f"path escapes workspace: {resolved}"
        workspace_real = os.path.realpath(self.workspace)
        full_real = os.path.realpath(os.path.join(self.workspace, normalized))
        try:
            common = os.path.commonpath([workspace_real, full_real])
        except ValueError:
            return normalized, f"path escapes workspace: {resolved}"
        if common != workspace_real:
            return normalized, f"path escapes workspace: {resolved}"
        return os.path.relpath(full_real, workspace_real).replace(os.sep, "/"), None

    def _normalize_allowed_path_set(self, paths: List[str]) -> Set[str]:
        normalized: Set[str] = set()
        for raw in paths:
            rel, error = self._workspace_rel_path(self._to_text(raw))
            if not error and rel:
                normalized.add(rel)
        return normalized

    def _check_write_scope(self, path: str) -> Optional[str]:
        resolved, path_error = self._workspace_rel_path(path)
        if path_error:
            return f"ERROR: {path_error}"
        if not self._allowed_write_paths:
            return None
        if resolved in self._allowed_write_paths:
            return None
        return (
            f"ERROR: write blocked for {resolved}. 本轮 MutationContract 仅允许修改: "
            f"{', '.join(sorted(self._allowed_write_paths))}"
        )

    def _tool_read_file(self, path: str, start: Optional[int] = None, end: Optional[int] = None) -> str:
        path, path_error = self._workspace_rel_path(path)
        if path_error:
            return f"ERROR: {path_error}"
        full = os.path.join(self.workspace, path)
        if not os.path.exists(full):
            return f"ERROR: file {path} does not exist"

        try:
            with open(full, "r", encoding="utf-8") as f:
                lines = f.read().splitlines()
        except Exception as e:
            return f"ERROR: failed to read {path}: {e}"

        total = len(lines)
        s = max((start or 1) - 1, 0)
        e = min(end or total, total)
        if s > e:
            return f"ERROR: start_line ({s + 1}) is greater than end_line ({e})"

        slice_lines = lines[s:e]
        record_audit_event("read", {"path": path, "tool": "read_file"})
        if start is not None or end is not None:
            return f"Showing lines {s + 1} to {e} of {total} in {path}:\n\n" + "\n".join(slice_lines)
        return "\n".join(slice_lines)

    def _tool_replace(self, file_path: str, old: str, new: str) -> str:
        file_path, path_error = self._workspace_rel_path(file_path)
        if path_error:
            return f"ERROR: {path_error}"
        scope_error = self._check_write_scope(file_path)
        if scope_error:
            return scope_error
        full = os.path.join(self.workspace, file_path)
        if not os.path.exists(full):
            return f"ERROR: file {file_path} does not exist"
        if not old:
            return "ERROR: <old> block cannot be empty"
        if not new:
            return "ERROR: <new> block is empty"

        try:
            with open(full, "r", encoding="utf-8") as f:
                content = f.read()
        except Exception as e:
            return f"ERROR: failed to read {file_path}: {e}"

        if old not in content:
            hint = self._build_fuzzy_hint(content, old)
            self._replace_failures[file_path] = self._replace_failures.get(file_path, 0) + 1

            result = hint or "ERROR: exact old text not found in file. Check indentation and line breaks."

            if self._replace_failures[file_path] >= 3:
                self._replace_failures[file_path] = 0
                self._record_error_if_memory(
                    "replace_mismatch", "replace",
                    f"replace_failures>=3",
                    "auto_recover", file_path,
                    f"file={file_path} failures=3"
                )
                result += (
                    "\n\n[系统强制介入] 你对此文件已连续 replace 失败 3 次。"
                    "现在必须执行 <read_file path=\"...\" /> 重新读取文件完整内容，"
                    "确认实际内容后再构造 <old> 块。不允许再次 replace 直到你先 read_file。"
                )
            return result

        count = content.count(old)
        if count > 1:
            return f"ERROR: <old> block appears {count} times (must be unique). Add more context lines to make it unique."

        new_content = content.replace(old, new, 1)
        if new_content == content:
            return f"ERROR: Replacement resulted in no changes to {file_path}."

        syntax_ok, syntax_err = self._pre_write_syntax_check(file_path, new_content)
        if not syntax_ok:
            return f"ERROR: SyntaxError in your patch. File unchanged.\n{syntax_err}"

        try:
            self._record_preimage(file_path)
            with open(full, "w", encoding="utf-8") as f:
                f.write(new_content)
        except Exception as e:
            return f"ERROR: failed to write {file_path}: {e}"

        self._replace_failures[file_path] = 0
        self._attempt_touched_files.add(file_path)
        self._record_file_artifact(file_path, "replace", content, new_content)
        record_audit_event("write", {"path": file_path, "tool": "replace"})
        return f"replaced exact match in {file_path}"

    def _tool_write_file(self, path: str, content: str) -> str:
        path, path_error = self._workspace_rel_path(path)
        if path_error:
            return f"ERROR: {path_error}"
        scope_error = self._check_write_scope(path)
        if scope_error:
            return scope_error
        full = os.path.join(self.workspace, path)
        old_content = ""
        existed_before = os.path.exists(full)

        if existed_before:
            try:
                with open(full, "r", encoding="utf-8") as f:
                    old_content = f.read()
                existing_lines = old_content.splitlines()
                if len(existing_lines) > 100:
                    return (
                        f"ERROR: {path} has {len(existing_lines)} lines. "
                        "Use replace for targeted edits instead of rewriting whole file."
                    )
            except Exception as e:
                return f"ERROR: failed to read existing {path}: {e}"

        syntax_ok, syntax_err = self._pre_write_syntax_check(path, content)
        if not syntax_ok:
            return f"ERROR: SyntaxError detected before write.\n{syntax_err}"

        try:
            os.makedirs(os.path.dirname(full), exist_ok=True) if os.path.dirname(full) else None
            self._record_preimage(path)
            with open(full, "w", encoding="utf-8") as f:
                f.write(content)
            self._attempt_touched_files.add(path)
            self._record_file_artifact(path, "write_file", old_content if existed_before else None, content)
            record_audit_event("write", {"path": path, "tool": "write_file"})
            return f"wrote {path} ({len(content)} bytes)"
        except Exception as e:
            # best effort rollback
            try:
                if old_content:
                    with open(full, "w", encoding="utf-8") as f:
                        f.write(old_content)
            except Exception:
                pass
            return f"ERROR: failed to write {path}: {e}"

    def _ensure_artifact_store(self) -> ArtifactStore:
        if self._artifact_store is None:
            self._trace_id = self._trace_id or get_trace_id() or new_trace_id("freecode")
            self._artifact_store = ArtifactStore(self.workspace, self._trace_id)
        return self._artifact_store

    def _record_file_artifact(self, path: str, action: str, before: Optional[str], after: Optional[str]) -> None:
        try:
            store = self._ensure_artifact_store()
            entry = store.record_file_change(
                path=path,
                action=action,
                before=before,
                after=after,
                contract_id=self._contract_id,
                task_id=self._task_id,
                iteration=self._iteration,
            )
            reporter = getattr(self, "_status_reporter", None)
            if reporter:
                manifest_rel = os.path.relpath(store.manifest_path, self.workspace)
                reporter.mark_step(self._task_id, self._iteration, f"artifact:{path}", "done", artifact=manifest_rel, extra=entry)
                try:
                    reporter.wal_writer.write_artifact_event(
                        self._task_id,
                        self._iteration,
                        "file_change",
                        path,
                        trace_id=self._trace_id,
                        extra={"manifest": manifest_rel, "contract_id": self._contract_id},
                    )
                except Exception:
                    pass
        except Exception as exc:
            self.logger.debug(f"artifact record skipped for {path}: {exc}")

    @staticmethod
    def _summarize_exec_output(stdout: str, stderr: str, max_chars: int = 1600) -> str:
        combined = ((stdout or "") + ("\n" if stdout and stderr else "") + (stderr or "")).strip()
        combined = ArtifactStore.redact(combined)
        if not combined:
            return "(no output)"
        if len(combined) <= max_chars:
            return combined
        return combined[: max_chars // 2] + "\n... [truncated; see exec_artifact] ...\n" + combined[-max_chars // 2:]

    _SNAPSHOT_EXCLUDED_DIRS = {".git", ".gsd", ".venv", "node_modules", "target", "dist", "build", "__pycache__", ".pytest_cache"}

    def _capture_workspace_snapshot(self) -> Dict[str, Optional[bytes]]:
        snapshot: Dict[str, Optional[bytes]] = {}
        if not os.path.isdir(self.workspace):
            return snapshot
        for root, dirs, files in os.walk(self.workspace):
            dirs[:] = [d for d in dirs if d not in self._SNAPSHOT_EXCLUDED_DIRS]
            for filename in files:
                full = os.path.join(root, filename)
                rel = os.path.relpath(full, self.workspace).replace(os.sep, "/")
                try:
                    if os.path.getsize(full) > 2_000_000:
                        snapshot[rel] = None
                        continue
                    with open(full, "rb") as f:
                        snapshot[rel] = f.read()
                except Exception:
                    snapshot[rel] = None
        return snapshot

    def _restore_out_of_scope_workspace_changes(self, before: Dict[str, Optional[bytes]]) -> List[str]:
        if not before and not self._allowed_write_paths:
            return []
        after = self._capture_workspace_snapshot()
        changed = sorted(set(before) | set(after))
        violations: List[str] = []
        for rel in changed:
            if rel in self._allowed_write_paths:
                continue
            if before.get(rel) == after.get(rel):
                continue
            violations.append(rel)
            full = os.path.join(self.workspace, rel)
            original = before.get(rel)
            try:
                if original is None:
                    if rel not in before and os.path.exists(full):
                        os.remove(full)
                    continue
                os.makedirs(os.path.dirname(full), exist_ok=True) if os.path.dirname(full) else None
                with open(full, "wb") as f:
                    f.write(original)
            except Exception as exc:
                self.logger.warning(f"run_cmd out-of-scope rollback failed for {rel}: {exc}")
        return violations

    def _tool_run_cmd(self, cmd: str) -> str:
        if not cmd.strip():
            return "ERROR: empty command"

        low = cmd.lower()
        if any(p in low for p in self.FORBIDDEN_IN_AGENT_CONTEXT):
            return "ERROR: Agent 不允许执行 git 命令。git 操作由 Orchestrator 统一管理。"

        if any(p in low for p in self.DANGEROUS_COMMAND_PATTERNS):
            return "ERROR: dangerous command blocked"

        if self._allowed_write_paths:
            if self._is_write_like_command(cmd):
                return "ERROR: run_cmd blocked by MutationContract; use scoped XML write tools for file changes."
            if self.RUN_CMD_ESCAPE_RE.search(cmd):
                return "ERROR: run_cmd verification command contains workspace-escape path token."
            if not (self._is_contract_verification_command(cmd) or self._is_contract_read_only_command(cmd)):
                return "ERROR: run_cmd under MutationContract is limited to read-only discovery or test/build/compile verification commands."

        before_snapshot = self._capture_workspace_snapshot() if self._allowed_write_paths else {}
        started = time.monotonic()
        try:
            out = subprocess.run(
                ["sh", "-c", cmd.replace("\\\n", " ")],
                cwd=self.workspace,
                capture_output=True,
                text=True,
                timeout=120,
                env=sanitized_subprocess_env(),
            )
            duration = time.monotonic() - started
            self._exec_action_seq += 1
            store = self._ensure_artifact_store()
            artifact = store.record_exec(
                command=cmd,
                returncode=out.returncode,
                stdout=out.stdout or "",
                stderr=out.stderr or "",
                duration=duration,
                cwd=self.workspace,
                action_id=f"cmd-{self._exec_action_seq}",
                task_id=self._task_id,
                iteration=self._iteration,
            )
            record_audit_event("command", {
                "cmd": cmd,
                "returncode": out.returncode,
                "metadata_path": artifact.get("metadata_path", ""),
            })
            reporter = getattr(self, "_status_reporter", None)
            if reporter:
                try:
                    reporter.wal_writer.write_artifact_event(
                        self._task_id,
                        self._iteration,
                        "exec_output",
                        artifact.get("metadata_path", ""),
                        trace_id=self._trace_id,
                        extra={"returncode": out.returncode, "command": ArtifactStore.redact(cmd)},
                    )
                except Exception:
                    pass
            summary = self._summarize_exec_output(out.stdout or "", out.stderr or "")
            violations = self._restore_out_of_scope_workspace_changes(before_snapshot) if self._allowed_write_paths else []
            if violations:
                return (
                    "ERROR: run_cmd mutated files outside MutationContract; changes were rolled back where possible.\n"
                    f"out_of_scope: {', '.join(violations[:10])}\n"
                    f"exec_artifact: {artifact.get('metadata_path', '')}"
                )
            prefix = f"ERROR: command exited {out.returncode}" if out.returncode != 0 else f"exit_code: {out.returncode}"
            return (
                f"{prefix}\n"
                f"duration: {duration:.2f}s\n"
                f"output_summary:\n{summary}\n"
                f"exec_artifact: {artifact.get('metadata_path', '')}\n"
                f"stdout: {artifact.get('stdout_path', '')}\n"
                f"stderr: {artifact.get('stderr_path', '')}"
            )
        except subprocess.TimeoutExpired:
            return "ERROR: command timeout after 120s"
        except Exception as e:
            return f"ERROR: command failed: {e}"

    def _tool_grep(self, pattern: str, path: str = ".") -> str:
        if not pattern:
            return "ERROR: grep pattern is empty"
        target, path_error = self._workspace_rel_path(path or ".")
        if path_error:
            return f"ERROR: {path_error}"

        try:
            out = subprocess.run(
                ["rg", "-n", "--color=never", pattern, target],
                cwd=self.workspace,
                capture_output=True,
                text=True,
                timeout=60,
                env=sanitized_subprocess_env(),
            )
            result = (out.stdout or "").strip()
            if not result:
                return "No matches found."
            lines = result.splitlines()
            if len(lines) > 100:
                return "Showing first 100 matches:\n\n" + "\n".join(lines[:100]) + "\n... (truncated)"
            return result
        except Exception as e:
            return f"ERROR: grep failed: {e}"

    def _tool_find(self, name: str, path: str = ".") -> str:
        if not name:
            return "ERROR: find pattern is empty"
        target, path_error = self._workspace_rel_path(path or ".")
        if path_error:
            return f"ERROR: {path_error}"

        try:
            out = subprocess.run(
                ["find", target, "-name", name],
                cwd=self.workspace,
                capture_output=True,
                text=True,
                timeout=60,
                env=sanitized_subprocess_env(),
            )
            result = (out.stdout or "").strip()
            return result or "No files found."
        except Exception as e:
            return f"ERROR: find failed: {e}"

    def _tool_ls(self, path: str = ".") -> str:
        target, path_error = self._workspace_rel_path(path or ".")
        if path_error:
            return f"ERROR: {path_error}"
        try:
            out = subprocess.run(
                ["ls", "-la", target],
                cwd=self.workspace,
                capture_output=True,
                text=True,
                timeout=30,
                env=sanitized_subprocess_env(),
            )
            result = ((out.stdout or "") + (out.stderr or "")).strip()
            return result or "(empty)"
        except Exception as e:
            return f"ERROR: ls failed: {e}"

    def _tool_read_outline(self, path: str) -> str:
        if not path:
            return "ERROR: path is empty"
        path, path_error = self._workspace_rel_path(path)
        if path_error:
            return f"ERROR: {path_error}"
        full = os.path.join(self.workspace, path)
        if not os.path.exists(full):
            return f"ERROR: file {path} does not exist"

        try:
            with open(full, "r", encoding="utf-8") as f:
                content = f.read()
        except Exception as e:
            return f"ERROR: failed to read {path}: {e}"

        out = [f"Outline for {path}:", ""]
        for idx, line in enumerate(content.splitlines(), 1):
            trimmed = line.lstrip()
            if (
                trimmed.startswith("class ") or
                trimmed.startswith("def ") or
                trimmed.startswith("async def ") or
                trimmed.startswith("interface ") or
                trimmed.startswith("public class") or
                trimmed.startswith("public interface") or
                trimmed.startswith("public ")
            ):
                out.append(f"{idx:>4} | {line}")

        return "\n".join(out)

    def _pre_write_syntax_check(self, path: str, content: str) -> Tuple[bool, str]:
        if path.endswith(".py"):
            try:
                compile(content, path, "exec")
            except SyntaxError as e:
                return False, str(e)
            return True, ""

        # Java/TS 目前只做轻量括号校验（与现有系统风格一致）
        if path.endswith(".java") or path.endswith(".ts") or path.endswith(".tsx"):
            opens = content.count("{")
            closes = content.count("}")
            if opens != closes:
                return False, f"brace mismatch: '{{'={opens}, '}}'={closes}"

        return True, ""

    def _build_fuzzy_hint(self, content: str, old: str) -> Optional[str]:
        old_lines = [l.strip() for l in old.splitlines() if l.strip()]
        if not old_lines:
            return None

        file_lines = content.splitlines()
        match_start = None
        match_end = None

        for i in range(len(file_lines)):
            j, k = 0, i
            while j < len(old_lines) and k < len(file_lines):
                f_line = file_lines[k].strip()
                if not f_line:
                    k += 1
                    continue

                f_nospace = "".join(f_line.split())
                o_nospace = "".join(old_lines[j].split())
                if f_nospace in o_nospace or o_nospace in f_nospace:
                    j += 1
                    k += 1
                else:
                    break

            if j == len(old_lines):
                match_start = i
                match_end = k
                break

        if match_start is None:
            return None

        start_ctx = max(match_start - 2, 0)
        end_ctx = min((match_end or match_start + len(old_lines)) + 2, len(file_lines))
        actual_text = "\n".join(file_lines[start_ctx:end_ctx])

        return (
            "ERROR: exact old text not found in file. However, a similar block was found. "
            "Check indentation and line breaks, they must match exactly.\n\n"
            "Here is the actual text from the file around that location:\n"
            "```\n"
            f"{actual_text}\n"
            "```\n\n"
            "Please use this exact text in your <old> block."
        )

    @staticmethod
    def _repair_tool_xml(raw: str) -> str:
        """
        Pre-parse repair for local-model XML malformations.

        Handles 3 pattern families observed in smoke tests:
          1. <write_file> with path/content as body text (=value or : value styles,
             quoted or YAML-bare, including escape-sequences inside quoted content)
          2. <file_write><path>x</path><content>y</content></file_write> alt-tag
          3. <run_command command="x"/> → <run_cmd cmd="x"/>
        """

        # ── 1. write_file with attributes in body ─────────────────────────────
        #   <write_file>\npath="x"\ncontent="y"\n</write_file>
        #   <write_file>\nfilename="x"\ncontent: y\n</write_file>  (YAML style)
        def _fix_write_body(m: re.Match) -> str:
            body = m.group(1)

            # Extract path (path= / filename=, quoted or bare)
            path_m = re.search(
                r'(?:^|\n)\s*(?:path|filename)\s*[=:]\s*["\']?([^\n"\'<>]+?)["\']?\s*(?:\n|$)',
                body, re.IGNORECASE
            )
            if not path_m:
                return m.group(0)   # can't repair — leave as-is
            path = path_m.group(1).strip()

            # content= "..." with escaped sequences inside
            content_q = re.search(r'content\s*=\s*"((?:[^"\\]|\\.)*)"', body, re.DOTALL)
            if content_q:
                content = (content_q.group(1)
                           .replace('\\"', '"')
                           .replace('\\n', '\n')
                           .replace('\\t', '\t')
                           .replace('\\\\', '\\'))
            else:
                # YAML-style: content: <everything that follows>
                content_u = re.search(r'(?:^|\n)\s*content\s*[=:]\s*([\s\S]*)', body)
                content = content_u.group(1).strip() if content_u else ""

            return f'<write_file path="{path}">{content}</write_file>'

        # Only apply when <write_file> has NO inline attributes
        if re.search(r'<write_file\s*>', raw):
            raw = re.sub(r'<write_file\s*>([\s\S]*?)</write_file>', _fix_write_body, raw)

        # ── 2. <file_write> alternative tag ───────────────────────────────────
        #   <file_write><path>x</path><content>y</content></file_write>
        def _fix_file_write(m: re.Match) -> str:
            inner = m.group(0)
            path_m = re.search(r'<path>\s*(.*?)\s*</path>', inner, re.DOTALL)
            cont_m = re.search(r'<content>([\s\S]*?)</content>', inner)
            if path_m and cont_m:
                return f'<write_file path="{path_m.group(1).strip()}">{cont_m.group(1)}</write_file>'
            return inner

        if '<file_write>' in raw:
            raw = re.sub(r'<file_write>[\s\S]*?</file_write>', _fix_file_write, raw)

        # ── 3. <run_command command="x"/> → <run_cmd cmd="x"/> ────────────────
        raw = re.sub(r'<run_command\s+command=', '<run_cmd cmd=', raw)

        return raw

    def _parse_tool_call(self, response: str) -> Optional[Dict[str, Any]]:
        text = self._repair_tool_xml(response.strip())

        read_file_match = re.search(r"<read_file\s+([^>]+?)\s*/>", text)
        if read_file_match:
            attrs = self._parse_attrs(read_file_match.group(1))
            return {
                "tool": "read_file",
                "path": attrs.get("path", ""),
                "start": self._to_int(attrs.get("start")),
                "end": self._to_int(attrs.get("end")),
            }

        read_outline_match = re.search(r"<read_outline\s+([^>]+?)\s*/>", text)
        if read_outline_match:
            attrs = self._parse_attrs(read_outline_match.group(1))
            return {"tool": "read_outline", "path": attrs.get("path", "")}

        grep_match = re.search(r"<grep\s+([^>]+?)\s*/>", text)
        if grep_match:
            attrs = self._parse_attrs(grep_match.group(1))
            return {
                "tool": "grep",
                "pattern": attrs.get("pattern", ""),
                "path": attrs.get("path", "."),
            }

        find_match = re.search(r"<find\s+([^>]+?)\s*/>", text)
        if find_match:
            attrs = self._parse_attrs(find_match.group(1))
            return {"tool": "find", "name": attrs.get("name") or attrs.get("pattern", ""), "path": attrs.get("path", ".")}

        ls_match = re.search(r"<ls(?:\s+([^>]+?))?\s*/>", text)
        if ls_match:
            attrs = self._parse_attrs(ls_match.group(1) or "")
            return {"tool": "ls", "path": attrs.get("path", ".")}

        run_cmd_match = re.search(r"<run_cmd\s+cmd\s*=\s*\"([^\"]*)\"\s*/>", text)
        if not run_cmd_match:
            run_cmd_match = re.search(r"<run_cmd\s+cmd\s*=\s*'([^']*)'\s*/>", text)
        if not run_cmd_match:
            run_cmd_match = re.search(r"<run_cmd\s+([^>]+?)\s*/>", text)
        if run_cmd_match:
            if run_cmd_match.lastindex == 1 and run_cmd_match.re.pattern.startswith(r"<run_cmd\s+cmd"):
                return {"tool": "run_cmd", "cmd": run_cmd_match.group(1)}
            attrs = self._parse_attrs(run_cmd_match.group(1))
            return {"tool": "run_cmd", "cmd": attrs.get("cmd", "")}

        write_file_match = re.search(r"<write_file\s+([^>]+?)>([\s\S]*?)</write_file>", text)
        if write_file_match:
            attrs = self._parse_attrs(write_file_match.group(1))
            return {
                "tool": "write_file",
                "path": attrs.get("path", ""),
                "content": self._strip_outer_newlines(write_file_match.group(2)),
            }

        replace_match = re.search(r"<replace\s+([^>]+?)>([\s\S]*?)</replace>", text)
        if replace_match:
            attrs = self._parse_attrs(replace_match.group(1))
            body = replace_match.group(2)
            old_match = re.search(r"<old>([\s\S]*?)</old>", body)
            new_match = re.search(r"<new>([\s\S]*?)</new>", body)
            return {
                "tool": "replace",
                "file": attrs.get("file") or attrs.get("path", ""),
                "old": self._strip_outer_newlines(old_match.group(1) if old_match else ""),
                "new": self._strip_outer_newlines(new_match.group(1) if new_match else ""),
            }

        done_match = re.search(r"<done>([\s\S]*?)</done>", text)
        if done_match:
            return {"tool": "done", "summary": done_match.group(1).strip()}

        gai_closeout_match = re.search(r"<close_gai_workcard>([\s\S]*?)</close_gai_workcard>", text)
        if gai_closeout_match:
            return {"tool": "done", "summary": gai_closeout_match.group(1).strip()}

        if re.search(r"<done\s*/>", text):
            return {"tool": "done", "summary": ""}

        return None

    @staticmethod
    def _tool_result_body(result: str) -> str:
        return re.sub(r'^<result>\s*|\s*</result>$', '', (result or "").strip(), flags=re.DOTALL)

    def _result_failed(self, result: str) -> bool:
        result_body = self._tool_result_body(result)
        return result_body.lstrip().startswith(("ERROR:", "BLOCKED:", "FAILED:"))

    def _iter_successful_tool_calls(self, messages: List[Dict[str, str]]) -> List[Tuple[int, Dict[str, Any]]]:
        calls: List[Tuple[int, Dict[str, Any]]] = []
        for i in range(0, max(len(messages) - 1, 0)):
            assistant = messages[i]
            result = messages[i + 1]
            if assistant.get("role") != "assistant" or result.get("role") != "user":
                continue
            tool_call = self._parse_tool_call(assistant.get("content", ""))
            if not tool_call or self._result_failed(result.get("content", "")):
                continue
            calls.append((i, tool_call))
        return calls

    def _is_gai_native_context(self, context: Optional[Dict[str, Any]]) -> bool:
        context = context or {}
        if bool(context.get("freecode_gai")):
            return True
        workflow = self._to_text(context.get("executor_workflow", "")).lower()
        return workflow in {"gai", "gai-native", "freecode-gai"}

    def _normalized_allowed_write_paths(self, context: Dict[str, Any]) -> List[str]:
        return sorted(self._normalize_allowed_path_set(context.get("allowed_write_paths") or []))

    def _has_real_writable_target(self, context: Dict[str, Any]) -> bool:
        return any(path != self.GAI_NO_WRITE_SENTINEL for path in self._normalized_allowed_write_paths(context))

    def _missing_required_reads(self, context: Dict[str, Any], messages: List[Dict[str, str]]) -> List[str]:
        required = []
        for raw in (context.get("required_reading_paths") or []):
            rel, error = self._workspace_rel_path(self._to_text(raw))
            if not error and rel:
                required.append(rel)
        if not required:
            return []
        read_paths = set()
        for _, call in self._iter_successful_tool_calls(messages):
            if call.get("tool") != "read_file":
                continue
            rel, error = self._workspace_rel_path(self._to_text(call.get("path", "")))
            if not error and rel:
                read_paths.add(rel)
        file_contents = context.get("file_contents") or {}
        if isinstance(file_contents, dict):
            for fc_path in file_contents:
                rel, error = self._workspace_rel_path(self._to_text(fc_path))
                if not error and rel:
                    read_paths.add(rel)
        return [path for path in required if path and path not in read_paths]

    @staticmethod
    def _is_test_command(cmd: str) -> bool:
        lowered = (cmd or "").lower()
        return any(
            signal in lowered
            for signal in (
                "pytest", "unittest", "mvn test", "mvn -q test", "gradle test", "npm test",
                "pnpm test", "yarn test", "bun test", "cargo test", "go test", "vitest", "jest",
                "mvn compile", "npm run build", "pnpm build", "yarn build", "tsc", "py_compile",
            )
        )

    def _is_write_like_command(self, cmd: str) -> bool:
        return bool(self.WRITE_LIKE_COMMAND_RE.search(cmd or ""))

    def _is_contract_verification_command(self, cmd: str) -> bool:
        raw = (cmd or "").strip()
        if not raw:
            return False
        if any(token in raw for token in (";", "||", "`", "$(")):
            return False
        if self.RUN_CMD_ESCAPE_RE.search(raw):
            return False

        parts = [part.strip() for part in raw.split("|")]
        if len(parts) > 2:
            return False
        if len(parts) == 2 and not re.fullmatch(r"(?:tail|head)\s+-?\d+", parts[1]):
            return False
        main = parts[0].replace("2>&1", "").strip()

        if "&&" in main:
            chain = [part.strip() for part in main.split("&&")]
            if len(chain) != 2:
                return False
            cd_part, main = chain
            if not re.fullmatch(r"cd\s+[A-Za-z0-9_./-]+", cd_part):
                return False
            cd_target = cd_part.split(None, 1)[1]
            if self.RUN_CMD_ESCAPE_RE.search(cd_target):
                return False
        elif "&" in main:
            return False

        return bool(self.VERIFICATION_COMMAND_RE.search(main.strip()))

    def _is_contract_read_only_command(self, cmd: str) -> bool:
        raw = (cmd or "").strip()
        if not raw:
            return False
        if self._is_write_like_command(raw) or self.RUN_CMD_ESCAPE_RE.search(raw):
            return False
        if any(token in raw for token in (";", "&&", "||", "`", "$(")):
            return False

        parts = [part.strip() for part in raw.split("|")]
        if len(parts) > 2:
            return False
        if len(parts) == 2 and not re.fullmatch(r"(?:tail|head)\s+-?\d+", parts[1]):
            return False
        main = parts[0].replace("2>/dev/null", "").replace("2>&1", "").strip()

        return bool(self.READ_ONLY_COMMAND_RE.search(main))

    def _has_gai_grounding_evidence(self, messages: List[Dict[str, str]]) -> bool:
        for _, call in self._iter_successful_tool_calls(messages):
            tool = call.get("tool")
            if tool in self.READ_ONLY_TOOLS:
                return True
            if tool == "run_cmd" and self._is_test_command(self._to_text(call.get("cmd", ""))):
                return True
        return False

    def _last_successful_tool_index(self, messages: List[Dict[str, str]], tools: Set[str]) -> int:
        last = -1
        for idx, call in self._iter_successful_tool_calls(messages):
            if call.get("tool") in tools:
                last = idx
        return last

    def _last_successful_test_index(self, messages: List[Dict[str, str]]) -> int:
        last = -1
        for idx, call in self._iter_successful_tool_calls(messages):
            if call.get("tool") == "run_cmd" and self._is_test_command(self._to_text(call.get("cmd", ""))):
                last = idx
        return last

    def _gai_execution_state(self, messages: List[Dict[str, str]], context: Dict[str, Any]) -> str:
        if self._missing_required_reads(context, messages) or not self._has_gai_grounding_evidence(messages):
            return "AUDIT"

        base_state = self._action_state(messages)
        if base_state == "READY_TO_EDIT":
            return "READY_TO_EDIT"

        last_write = self._last_successful_tool_index(messages, self.WRITE_TOOLS)
        if last_write >= 0:
            last_test = self._last_successful_test_index(messages)
            return "CLOSEOUT" if last_test > last_write else "TESTING"

        return base_state

    def _gai_scope_block_for_action(self, tool_call: Dict[str, Any], context: Dict[str, Any]) -> Optional[str]:
        if tool_call.get("tool") not in self.WRITE_TOOLS:
            return None
        target, target_error = self._workspace_rel_path(self._action_target(tool_call))
        allowed = self._normalized_allowed_write_paths(context)
        real_allowed = [path for path in allowed if path != self.GAI_NO_WRITE_SENTINEL]
        if target_error:
            return f"BLOCKED: GAI-native target path is unsafe. {target_error}."
        if not target:
            return (
                "BLOCKED: GAI-native write action has no target path. "
                "Call <done> with scope_blockers if the MutationContract is insufficient."
            )
        if not real_allowed:
            return (
                "BLOCKED: GAI-native scope has no real writable target. "
                "Do not invent files or expand scope. Call <done> with scope_blockers."
            )
        if target not in real_allowed:
            return (
                f"BLOCKED: GAI-native scope forbids writing {target}. Allowed writes: {', '.join(sorted(real_allowed))}. "
                "Do not expand scope; call <done> with scope_blockers if this file is required."
            )
        return None

    def _missing_gai_closeout_fields(self, summary: str) -> List[str]:
        lowered = (summary or "").lower()
        missing = []
        for field, aliases in self.GAI_CLOSEOUT_FIELDS.items():
            if not any(alias in lowered for alias in aliases):
                missing.append(field)
        return missing

    @staticmethod
    def _gai_closeout_block(missing_fields: List[str]) -> str:
        fields = ", ".join(missing_fields)
        return (
            f"BLOCKED: GAI-native <done> closeout is missing required fields: {fields}. "
            "Return exactly one structured <done> block with evidence, changed_files, tests, "
            "residual_risks, and scope_blockers."
        )

    @staticmethod
    def _is_structured_blocker(summary: str) -> bool:
        lowered = (summary or "").lower()
        return all(
            token in lowered
            for token in (
                "blocked:",
                "true",
                "reason:",
                "missing_info_or_constraint:",
                "attempted_audit_summary:",
            )
        )

    @staticmethod
    def _gai_final_decision_block(block: str) -> str:
        return (
            f"{block}\n"
            "FINAL_DECISION_REQUIRED: audit budget is exhausted. Output exactly one XML tool call next:\n"
            "  1. <replace> for an existing authorized file,\n"
            "  2. <write_file> for an authorized new/small file, or\n"
            "  3. structured <done> with a real blocker. The blocker must include:\n"
            "     blocked: true\n"
            "     reason: ...\n"
            "     missing_info_or_constraint: ...\n"
            "     attempted_audit_summary: ...\n"
            "Do not call read_file, read_outline, grep, find, ls, or read-only run_cmd again."
        )

    @staticmethod
    def _gai_final_decision_nudge() -> str:
        return (
            "CRITICAL: final decision turn. Output exactly one of <replace>, <write_file>, "
            "or structured <done> with blocked: true, reason, missing_info_or_constraint, "
            "and attempted_audit_summary. No more read-only tools."
        )

    @staticmethod
    def _loop_nudge_for_block(block: str) -> str:
        lowered = (block or "").lower()
        if "closeout" in lowered or "structured <done>" in lowered:
            return "CRITICAL: provide structured <done> with evidence, changed_files, tests, residual_risks, and scope_blockers."
        if "required_reading" in lowered or "required reading" in lowered:
            return "CRITICAL: complete required_reading with <read_file> before any write."
        if "scope" in lowered:
            return "CRITICAL: scope is blocked. Do not write outside allowed paths; use structured <done> with scope_blockers."
        if "audit" in lowered:
            return "CRITICAL: audit first with <read_file>, <grep>, <ls>, or a test command before writing."
        return "CRITICAL: action state blocked this tool. Output a safe XML tool call only."

    def _action_state(self, messages: List[Dict[str, str]]) -> str:
        """Small action-state machine derived from recent executed tools."""
        trailing_read_only = 0
        saw_successful_read = False

        for i in range(len(messages) - 2, -1, -2):
            assistant = messages[i]
            if assistant.get("role") != "assistant":
                continue

            tool_call = self._parse_tool_call(assistant.get("content", ""))
            if not tool_call:
                break

            tool = tool_call.get("tool")
            result = messages[i + 1].get("content", "") if i + 1 < len(messages) else ""
            result_body = self._tool_result_body(result)
            if result_body.lstrip().startswith(("ERROR:", "BLOCKED:", "FAILED:")):
                break

            if tool in {"replace", "write_file"}:
                return "VERIFYING"
            if tool == "run_cmd":
                return "VERIFYING" if saw_successful_read else "EXPLORE"
            if tool == "done":
                return "DONE"
            if tool in {"read_file", "read_outline", "grep", "find", "ls"}:
                saw_successful_read = True
                trailing_read_only += 1
                continue
            break

        if trailing_read_only >= 4:
            return "READY_TO_EDIT"
        if saw_successful_read:
            return "READ_REQUIRED"
        return "EXPLORE"

    def _state_forbidden_action(
        self,
        tool_call: Dict[str, Any],
        messages: List[Dict[str, str]],
        context: Optional[Dict[str, Any]] = None,
        final_decision_requested: bool = False,
    ) -> Optional[str]:
        context = context or {}
        gai_native = self._is_gai_native_context(context)
        state = self._gai_execution_state(messages, context) if gai_native else self._action_state(messages)
        tool = tool_call.get("tool")
        if gai_native:
            if tool == "run_cmd" and self._is_write_like_command(self._to_text(tool_call.get("cmd", ""))):
                return (
                    "BLOCKED: GAI-native run_cmd may not mutate files or install dependencies. "
                    "Use scoped XML write tools for code changes, or call structured <done> with scope_blockers."
                )
            scope_block = self._gai_scope_block_for_action(tool_call, context)
            if scope_block:
                return scope_block
            if tool in self.WRITE_TOOLS:
                if not final_decision_requested:
                    missing_reads = self._missing_required_reads(context, messages)
                    if missing_reads:
                        self.logger.info(
                            f"[state_forbidden] BLOCKED write {tool_call.get('path','')}: "
                            f"missing required reads: {missing_reads}"
                        )
                        return (
                            "BLOCKED: GAI-native required_reading is incomplete before write. "
                            f"Read first with <read_file>: {', '.join(missing_reads)}."
                        )
                if state == "AUDIT" and not final_decision_requested:
                    return (
                        "BLOCKED: GAI-native state is AUDIT. Collect concrete research/test evidence "
                        "with read_file, grep, ls, or the project test command before writing."
                    )
            if state == "CLOSEOUT" and (tool in self.READ_ONLY_TOOLS or tool == "run_cmd"):
                return (
                    "BLOCKED: GAI-native state is CLOSEOUT after a scoped write and verification command. "
                    "Do not explore or rerun commands. Return structured <done> with evidence, "
                    "changed_files, tests, residual_risks, and scope_blockers."
                )
        if state == "READY_TO_EDIT" and tool in {"read_file", "read_outline", "grep", "find", "ls"}:
            return (
                "BLOCKED: action state is READY_TO_EDIT after repeated successful read-only actions. "
                "Do not execute another read/grep/ls. Use <replace>/<write_file> with the context already read, "
                "or call <done> if no safe edit is possible."
            )
        return None

    def _parse_verifier_decision(self, text: str) -> Optional[ActionReviewDecision]:
        if not text:
            return None
        match = re.search(r"\{[\s\S]*\}", text)
        if not match:
            return None
        try:
            raw = json.loads(match.group(0))
        except Exception:
            return None
        decision = self._to_text(raw.get("decision", "approve")).strip().lower() or "approve"
        return ActionReviewDecision(
            decision=decision,
            reason=self._to_text(raw.get("reason", "")),
            safe_to_execute=bool(raw.get("safe_to_execute", decision == "approve")),
            action_to_execute=self._to_text(raw.get("action_to_execute", "use_draft")).strip() or "use_draft",
        )

    @staticmethod
    def _action_target(tool_call: Optional[Dict[str, Any]]) -> str:
        if not tool_call:
            return ""
        return tool_call.get("file") or tool_call.get("path") or ""

    @staticmethod
    def _is_write_action(tool_call: Optional[Dict[str, Any]]) -> bool:
        return bool(tool_call and tool_call.get("tool") in {"replace", "write_file"})

    def _can_verified_improve_draft(
        self,
        draft_call: Dict[str, Any],
        verified_call: Optional[Dict[str, Any]],
        verified_block: Optional[str],
    ) -> bool:
        """Allow cloud to improve write actions without reopening read-loop ownership."""
        if not verified_call or verified_block:
            return False
        if not self._is_write_action(verified_call):
            return False
        if not self._is_write_action(draft_call):
            return True

        draft_target = self._action_target(draft_call)
        verified_target = self._action_target(verified_call)
        return bool(draft_target and verified_target and draft_target == verified_target)

    def _review_dual_action(
        self,
        draft: str,
        verified: Optional[str],
        messages: List[Dict[str, str]],
        turn: int,
        context: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Choose the executable action.

        Cloud verification may improve a write action, but cannot silently downgrade a
        write turn back into read-only exploration.
        """
        draft_call = self._parse_tool_call(draft or "")
        if not draft_call:
            return verified if verified else draft

        verified_call = self._parse_tool_call(verified or "") if verified else None
        verifier_decision = self._parse_verifier_decision(verified or "")

        draft_block = self._state_forbidden_action(draft_call, messages, context)
        verified_block = self._state_forbidden_action(verified_call, messages, context) if verified_call else None

        if verified_call and self._contains_write_tool(draft) and not self._contains_write_tool(verified or ""):
            if verified_call.get("tool") in {"read_file", "read_outline", "grep", "find", "ls"}:
                self.logger.warning(
                    f"[Turn {turn + 1}] 云端验证退化为只读工具，保留本地写入草稿以避免 read loop"
                )
                return draft

        if verifier_decision:
            if verifier_decision.decision == "approve" and verifier_decision.safe_to_execute:
                if verifier_decision.action_to_execute == "use_verified" and verified_call and not verified_block:
                    return verified or draft
                return draft
            if verifier_decision.action_to_execute == "use_verified" and verified_call and not verified_block:
                return verified or draft
            if verifier_decision.decision in {"request_read", "request_fix"} and verified_call and not verified_block:
                return verified or draft
            self.logger.warning(
                f"[Turn {turn + 1}] verifier rejected draft action: {verifier_decision.reason or verifier_decision.decision}"
            )

        if self._can_verified_improve_draft(draft_call, verified_call, verified_block):
            self.logger.info(f"[Turn {turn + 1}] 云端验证提供同目标写动作改进，采用 verified action")
            return verified or draft

        if draft_block and verified_call and not verified_block:
            return verified or draft
        return draft

    # ------------------------------------------------------------------ #
    # Freecode-internal inference router (absorbs MINIONS logic)
    # ------------------------------------------------------------------ #

    _SIMPLE_FILE_EXTS = {
        '.json', '.yml', '.yaml', '.toml', '.ini', '.env',
        '.md', '.txt', '.cfg', '.conf', '.lock',
    }
    _SIMPLE_FILE_NAMES = {
        'Dockerfile', 'docker-compose', 'Makefile', 'requirements.txt',
        'pyproject.toml', '.gitignore', '.dockerignore',
    }
    _CODE_FILE_EXTS = {
        '.py', '.java', '.ts', '.tsx', '.js', '.jsx',
        '.go', '.rs', '.kt', '.vue', '.cs', '.cpp', '.c',
    }

    async def _infer(
        self,
        prompt: str,
        system_prompt: str,
        context: Dict[str, Any],
        turn: int,
        messages: List[Dict[str, str]],
    ) -> str:
        """
        Freecode 内部推理路由：
        - 简单配置文件 / 纯探索 turn → 单层云端推理
        - 代码生成 / 错误修复 / 复杂改动 → 本地草稿 + 云端验证（双推理）
        """
        dual_policy = context.get("dual_reasoning_policy") or {}
        # 检查上一轮 assistant 输出，推断目标文件
        last_assistant = ""
        for m in reversed(messages):
            if m.get("role") == "assistant":
                last_assistant = m.get("content", "")
                break

        # 检查上一轮 user(tool result) 是否含错误信号
        last_user = messages[-1].get("content", "") if messages else ""
        result_body = re.sub(r'^<result>\s*|\s*</result>$', '', last_user.strip(), flags=re.DOTALL)
        result_head = result_body.lstrip()
        error_prefixes = (
            "ERROR:", "BLOCKED:", "FAILED:", "Traceback",
            "AssertionError", "TypeError", "AttributeError",
            "KeyError", "ValueError", "ImportError", "SyntaxError",
        )
        last_result_has_error = result_head.startswith(error_prefixes) or (
            result_head.startswith("ERROR")
            or result_head.startswith("BLOCKED")
            or result_head.startswith("FAILED")
            or "does not exist" in result_head[:200]
            or "No such file" in result_head[:200]
        )
        if last_result_has_error:
            self.logger.info(
                f"[_infer] last_result_has_error=True, result_head={result_head[:120]!r}"
            )

        # 从 assistant XML 提取目标文件路径
        target_file = ""
        file_match = re.search(r'(?:path|file)\s*=\s*["\']([^"\']+)["\']', last_assistant)
        if file_match:
            target_file = file_match.group(1)

        ext = os.path.splitext(target_file)[1].lower() if target_file else ""
        name = os.path.basename(target_file) if target_file else ""
        is_simple_file = (
            ext in self._SIMPLE_FILE_EXTS
            or any(n in name for n in self._SIMPLE_FILE_NAMES)
        )
        is_code_file = ext in self._CODE_FILE_EXTS
        is_write_turn = "<write_file" in last_assistant or "<replace" in last_assistant

        needs_dual = (
            is_code_file
            or is_write_turn
            or last_result_has_error
            or (turn >= 3 and target_file and not is_simple_file)  # 有明确目标文件才按 turn 升级
        )

        if hasattr(self.llm_client, "set_role"):
            self.llm_client.set_role("builder")

        if not needs_dual:
            self.logger.info(
                f"[Turn {turn + 1}] ⚡ 单层推理 (target={target_file or 'explore'})"
            )
            if self._should_use_local_for_single_turn(dual_policy, target_file, turn):
                local_single = await asyncio.to_thread(
                    self.llm_client._local_draft, prompt, system_prompt
                )
                local_call = self._parse_tool_call(local_single or "")
                if local_call and local_call.get("tool") in {"read_file", "read_outline", "grep", "find", "ls", "done"}:
                    self.logger.info(
                        f"[Turn {turn + 1}] 🧠 记忆策略启用本地优先探索，减少云端调用"
                    )
                    return local_single
                self.logger.info(
                    f"[Turn {turn + 1}] 本地探索输出不可执行，回退云端单层推理"
                )
            return await self.llm_client.generate(
                prompt=prompt, system_prompt=system_prompt, enable_reasoning=False
            )

        # 双推理：本地草稿 → 云端验证
        self.logger.info(
            f"[Turn {turn + 1}] 🔄 双推理 "
            f"(target={target_file or 'code'}, error={last_result_has_error})"
        )
        # 本地模型优化：注入比云端更严格的 format 约束，减少小模型 XML 格式漂移
        _local_sys = system_prompt + (
            "\n\nWRITE_FILE FORMAT (NON-NEGOTIABLE): path is an inline attribute. "
            "ONLY valid form: <write_file path=\"FILENAME\">CONTENT</write_file> "
            "— NEVER put path or content as body text or sub-tags."
        )
        draft = await asyncio.to_thread(
            self.llm_client._local_draft, prompt, _local_sys
        )
        if not draft:
            self.logger.info(f"[Turn {turn + 1}] 本地草稿为空，降级纯云端")
            return await self.llm_client.generate(
                prompt=prompt, system_prompt=system_prompt, enable_reasoning=True
            )
        draft_call = self._parse_tool_call(draft)
        if not draft_call:
            self.logger.info(f"[Turn {turn + 1}] 本地草稿不是可执行工具，降级纯云端")
            return await self.llm_client.generate(
                prompt=prompt, system_prompt=system_prompt, enable_reasoning=True
            )
        draft_tool = draft_call.get("tool")
        if draft_tool in {"read_file", "read_outline", "grep", "find", "ls", "done"} and not last_result_has_error:
            self.logger.info(
                f"[Turn {turn + 1}] 本地草稿为低风险只读/完成动作，跳过云端Verify以节省额度"
            )
            return draft
        verified = await asyncio.to_thread(
            self.llm_client._cloud_verify,
            prompt, draft, system_prompt, True, None, None,
        )
        return self._review_dual_action(draft, verified, messages, turn, context)

    @staticmethod
    def _should_use_local_for_single_turn(policy: Dict[str, Any], target_file: str, turn: int) -> bool:
        if not policy:
            return False
        read_strategy = str(policy.get("read_strategy", "")).lower()
        cloud_budget = str(policy.get("cloud_budget", "")).lower()
        if cloud_budget == "conserve":
            return True
        if read_strategy in {"local_first", "guarded_local_first"} and turn <= 2:
            return True
        return False

    @staticmethod
    def _contains_write_tool(text: str) -> bool:
        return bool(re.search(r'<(?:write_file|replace)\b', text or ""))

    # ================================================================== #
    # FreecodeTeam — 蜂群团队模式                                          #
    # 参考: AgentSpawn (2602.07072) 与 CodeR (2406.01304) 的任务图思路     #
    # ================================================================== #

    def _assess_complexity(self, context: Dict[str, Any]) -> Tuple[bool, Dict]:
        """
        AgentSpawn 5维度复杂度评分。
        score ≥ _TEAM_COMPLEXITY_THRESHOLD → 触发团队模式。

        指标（各自独立可调）：
          file_count      localization 中文件数量          × 10
          spec_lines      spec 行数                       × 0.1
          multi_module    module/service/component 词频   × 5
          has_multi_test  spec 含测试+通过关键词          +15
          complexity_words refactor/migrate/integrate 词频 × 8
        """
        spec = self._to_text(context.get("spec", ""))
        localization = self._to_text(context.get("localization", ""))

        # 1. 文件数量（D4 fix: 只匹配已知扩展名，排除版本号如 3.14、点名如 Dr.Smith）
        _known_exts = (
            r'py|java|ts|tsx|js|jsx|go|rs|kt|vue|cs|cpp|c|h|rb|php|swift|scala'
            r'|yml|yaml|json|toml|md|txt|sh|xml|html|css|cfg|ini|env|gradle|xml'
        )
        file_count = len(re.findall(
            rf'\b[\w./\-]+\.(?:{_known_exts})\b', localization, re.IGNORECASE
        ))

        # 2. spec 规模
        spec_lines = len(spec.splitlines())

        # 3. 多模块关键词（\b 不适用于 CJK，分开处理）
        module_pattern = r'(?:\b(?:module|service|component|interface|layer)\b|微服务|模块|组件)'
        multi_module = len(re.findall(module_pattern, spec, re.IGNORECASE))

        # 4. 测试要求（"tests" 应匹配 test，\b 分开处理 CJK）
        has_test = bool(re.search(r'(?:\btest\w*\b|测试|pytest|unittest)', spec, re.IGNORECASE))
        has_pass = bool(re.search(r'(?:\bpass\w*\b|通过|验证|assert)', spec, re.IGNORECASE))
        has_multi_test = 15 if (has_test and has_pass) else 0

        # 5. 复杂度动词（同样分开 CJK）
        complexity_pattern = r'(?:\b(?:refactor|migrate|integrate|redesign)\b|重构|迁移|集成|重新设计)'
        complexity_words = len(re.findall(complexity_pattern, spec, re.IGNORECASE))

        score = (
            file_count * 10
            + spec_lines * 0.1
            + multi_module * 5
            + has_multi_test
            + complexity_words * 8
        )

        metrics = {
            "score": score,
            "file_count": file_count,
            "spec_lines": spec_lines,
            "multi_module": multi_module,
            "has_multi_test": has_multi_test,
            "complexity_words": complexity_words,
        }
        return score >= self._TEAM_COMPLEXITY_THRESHOLD, metrics

    async def _decompose_tasks(self, context: Dict[str, Any]) -> List[TaskNode]:
        """
        CodeR task graph 分解：调用 LLM 生成结构化 JSON 任务图。
        最多返回 _TEAM_MAX_WORKERS 个 TaskNode，失败时返回 []。

        输出格式：
        {
          "tasks": [
            {"id": "t1", "role": "test_writer", "files": [...],
             "assignment": "...", "depends_on": [], "wave": 1},
            {"id": "t2", "role": "implementer", "files": [...],
             "assignment": "...", "depends_on": ["t1"], "wave": 2}
          ]
        }
        """
        spec = self._to_text(context.get("spec", ""))[:2000]
        ast_map = self._to_text(context.get("ast_map", ""))[:1000]
        localization = self._to_text(context.get("localization", ""))[:800]

        decomp_prompt = (
            f"You are a software engineering task decomposer.\n"
            f"Analyze this task and decompose it into AT MOST {self._TEAM_MAX_WORKERS} parallel subtasks.\n"
            f"Output ONLY valid JSON, no other text.\n\n"
            f"## Task Spec\n{spec}\n\n"
            f"## Workspace Files\n{ast_map}\n\n"
            f"## Localization\n{localization}\n\n"
            f"## Output Format\n"
            f'{{"tasks": [{{'
            f'"id": "t1", "role": "test_writer|implementer|refactor", '
            f'"files": ["relative/path.py"], '
            f'"assignment": "specific instructions for this worker", '
            f'"depends_on": [], "wave": 1'
            f'}}]}}\n\n'
            f"Rules:\n"
            f"- wave 1 = write tests first (TDD), wave 2 = implement code, wave 3 = cleanup\n"
            f"- files = only files this worker should read/write (permission isolation)\n"
            f"- depends_on = list of task ids that must complete before this one\n"
            f"- Max {self._TEAM_MAX_WORKERS} tasks total\n"
            f"- If the task is simple, return just 1 task (solo path will handle it)"
        )

        try:
            raw = await self.llm_client.generate(
                prompt=decomp_prompt,
                system_prompt="Output only valid JSON.",
            )
        except Exception as e:
            self.logger.warning(f"🐝 [FreecodeTeam] 任务分解 LLM 调用失败: {e}")
            return []

        # M2 fix: raw_decode 逐 '{' 扫描，找第一个包含 "tasks" 键的合法 JSON 对象。
        # 比贪婪正则更健壮：能正确处理 LLM 在多段 prose 间夹杂 JSON 的情况。
        raw_text = raw or ""
        data: Optional[Dict] = None
        decoder = json.JSONDecoder()
        search_start = 0
        while search_start < len(raw_text):
            idx = raw_text.find('{', search_start)
            if idx < 0:
                break
            try:
                obj, _ = decoder.raw_decode(raw_text[idx:])
                if isinstance(obj, dict) and "tasks" in obj:
                    data = obj
                    break
            except json.JSONDecodeError:
                pass
            search_start = idx + 1

        if data is None:
            self.logger.warning("🐝 [FreecodeTeam] 任务分解 JSON 提取失败，回退 solo")
            return []

        try:
            raw_tasks = data.get("tasks", [])[:self._TEAM_MAX_WORKERS]
            nodes = []
            for t in raw_tasks:
                if not all(k in t for k in ("id", "role", "files", "assignment")):
                    continue
                nodes.append(TaskNode(
                    id=t["id"],
                    role=t["role"],
                    files=t.get("files", []),
                    assignment=t["assignment"],
                    depends_on=t.get("depends_on", []),
                    wave=t.get("wave", 2),
                ))
            self.logger.info(f"🐝 [FreecodeTeam] 任务图生成: {len(nodes)} 个节点")
            return nodes
        except (json.JSONDecodeError, KeyError, TypeError) as e:
            self.logger.warning(f"🐝 [FreecodeTeam] 任务图解析错误: {e}")
            return []

    async def _run_team(
        self,
        tasks: List[TaskNode],
        context: Dict[str, Any],
        caller_budget: int = None,
    ) -> Dict[str, Any]:
        """
        基于 wave 的团队执行。

        Fixes applied:
          B2: success = any_worker_done OR bool(changed_files)（与 solo <done> 路径对齐）
          D1: 依赖摘要按 task.depends_on 精确过滤（CodeR dependency graph 模式）
          D2: asyncio.wait + 显式 cancel pending（生产级超时防护）
          D5: caller_budget 约束每个 worker 的 turn 上限
        """
        worker_turns = min(
            self._WORKER_MAX_TURNS,
            caller_budget if caller_budget else self._WORKER_MAX_TURNS,
        )
        semaphore = asyncio.Semaphore(self._TEAM_MAX_WORKERS)
        all_changed: Set[str] = set()
        summaries_by_id: Dict[str, str] = {}  # D1 fix: task_id → summary JSON（替换 List[str]）
        any_worker_done = False               # B2 fix: 追踪是否有 worker 显式调用 <done>
        total_turns = 0

        # 按 wave 分组
        waves: Dict[int, List[TaskNode]] = {}
        for t in tasks:
            waves.setdefault(t.wave, []).append(t)

        for wave_num in sorted(waves.keys()):
            wave_tasks = waves[wave_num]
            self.logger.info(f"🐝 [FreecodeTeam] Wave {wave_num} 启动: {len(wave_tasks)} 个 worker")
            reporter = context.get("status_reporter")
            task_id = self._to_text(context.get("task_id", "main")) or "main"
            try:
                iteration = int(context.get("iteration", 0) or 0)
            except (TypeError, ValueError):
                iteration = 0

            # 冲突检测：同 wave 内重叠文件 → 串行
            seen_files: Set[str] = set()
            parallel_tasks: List[TaskNode] = []
            serial_tasks: List[TaskNode] = []
            for t in wave_tasks:
                if any(f in seen_files for f in t.files):
                    serial_tasks.append(t)
                else:
                    parallel_tasks.append(t)
                    seen_files.update(t.files)

            # ── 并发组 (D2 fix: asyncio.wait + cancel) ──
            parallel_results: List[WorkerResult] = []
            if parallel_tasks:
                async def _guarded_worker(task: TaskNode) -> WorkerResult:
                    async with semaphore:
                        if reporter:
                            return await self._run_worker(task, context, summaries_by_id, worker_turns, reporter, task_id, iteration)
                        return await self._run_worker(task, context, summaries_by_id, worker_turns)

                asyncio_tasks = [asyncio.create_task(_guarded_worker(t)) for t in parallel_tasks]
                done_set, pending_set = await asyncio.wait(
                    asyncio_tasks,
                    timeout=self._TEAM_WAVE_TIMEOUT_SECS,
                )
                # 显式 cancel + await pending，防止 task 泄漏（Python CancelledError best practice）
                for pt in pending_set:
                    pt.cancel()
                if pending_set:
                    self.logger.warning(
                        f"🐝 [FreecodeTeam] Wave {wave_num}: {len(pending_set)} 个并行 worker 超时，已取消"
                    )
                    await asyncio.gather(*pending_set, return_exceptions=True)
                for dt in done_set:
                    try:
                        parallel_results.append(dt.result())
                    except Exception as e:
                        self.logger.error(f"🐝 [FreecodeTeam] 并行 worker 异常: {e}")

            # ── 串行组（文件冲突任务，同样加超时）──
            serial_results: List[WorkerResult] = []
            for t in serial_tasks:
                try:
                    worker_coro = (
                        self._run_worker(t, context, summaries_by_id, worker_turns, reporter, task_id, iteration)
                        if reporter else self._run_worker(t, context, summaries_by_id, worker_turns)
                    )
                    r = await asyncio.wait_for(worker_coro, timeout=self._TEAM_WAVE_TIMEOUT_SECS)
                    serial_results.append(r)
                except asyncio.TimeoutError:
                    self.logger.warning(f"🐝 [FreecodeTeam] 串行 worker {t.id} 超时")
                    serial_results.append(WorkerResult(
                        task_id=t.id, changed_files=[], summary="", success=False, turns_used=0
                    ))
                except Exception as exc:
                    serial_results.append(WorkerResult(
                        task_id=t.id, changed_files=[], summary="", success=False, turns_used=0
                    ))
                    self.logger.error(f"🐝 [FreecodeTeam] 串行 worker {t.id} 异常: {exc}")

            # ── 汇总本 wave 结果 ──
            for res in parallel_results + serial_results:
                all_changed.update(res.changed_files)
                summaries_by_id[res.task_id] = res.summary  # D1 fix: 按 task_id 索引
                if res.success:
                    any_worker_done = True                    # B2 fix
                total_turns += res.turns_used

            self.logger.info(
                f"🐝 [FreecodeTeam] Wave {wave_num} 完成，累计变更文件: {len(all_changed)}"
            )

        changed_list = sorted(all_changed)
        team_summary = (
            f"[FreecodeTeam] {len(tasks)} workers, {total_turns} turns total. "
            f"Changed: {', '.join(changed_list) or 'none'}"
        )
        self.logger.info(f"🐝 [FreecodeTeam] 全队完成。{team_summary}")

        return {
            "changed_files": changed_list,
            "summary": team_summary,
            "turns_used": total_turns,
            # B2 fix: success = 任意 worker 显式调用 <done>（与 solo 路径对齐）
            #          OR 任意文件被修改（防止 max_turns 超出时也算成功）
            "success": any_worker_done or bool(changed_list),
        }

    async def _run_worker(
        self,
        task: TaskNode,
        base_context: Dict[str, Any],
        summaries_by_id: Dict[str, str],  # D1 fix: task_id → summary JSON（原 List[str]）
        max_turns: int = None,
        reporter=None,
        orchestration_task_id: str = "main",
        iteration: int = 0,
    ) -> WorkerResult:
        """
        独立 worker 会话模式：
        每个 worker 是独立的 FreecodeExecutor 实例，拥有自己的 context window。
        权限隔离：worker 只能操作 task.files 中的文件。
        D1 fix: 只注入 depends_on 声明的直接依赖摘要，而非全局 last-N（CodeR DAG 模式）。
        D3 fix: 继承父级 context_optimizer，避免长 worker 撞上 context 窗口限制。
        D5 fix: max_turns 约束 worker turn 预算，默认使用 _WORKER_MAX_TURNS。
        """
        worker_turns = max_turns or self._WORKER_MAX_TURNS
        self.logger.info(f"🐝 [Worker:{task.id}] role={task.role} 启动，files={task.files}，turns_budget={worker_turns}")
        step_id = f"worker:{task.id}:{task.role}"
        if reporter:
            reporter.step_started(orchestration_task_id, iteration, step_id)

        # 构建 worker 专属 context（不传完整 messages history）
        worker_spec = (
            f"{self._to_text(base_context.get('spec', ''))}\n\n"
            f"## 你的具体任务 (Worker {task.id} / {task.role})\n"
            f"{task.assignment}\n\n"
            f"## 你只能操作以下文件\n"
            + "\n".join(f"- {f}" for f in task.files)
        )

        # D1 fix: 按 depends_on 精确过滤依赖摘要（CodeR dependency graph 模式）
        # 若无明确依赖但有上游摘要，注入最近2条（兼容线性 pipeline）
        dep_context = ""
        if task.depends_on:
            dep_parts = [
                summaries_by_id[dep_id]
                for dep_id in task.depends_on
                if dep_id in summaries_by_id
            ]
            if dep_parts:
                dep_context = "## 依赖 Worker 完成情况\n" + "\n---\n".join(dep_parts)
        elif summaries_by_id:
            recent = list(summaries_by_id.values())[-2:]
            dep_context = "## 上游 Worker 完成情况\n" + "\n---\n".join(recent)

        worker_ctx: Dict[str, Any] = {
            "spec": worker_spec,
            "localization": dep_context or self._to_text(base_context.get("localization", "")),
            "ast_map": self._to_text(base_context.get("ast_map", "")),
            "assignment": task.assignment,
            "role_name": task.role,
            "executor_workflow": self._to_text(base_context.get("executor_workflow", "")),
            "freecode_gai": bool(base_context.get("freecode_gai", False)),
            "_worker_mode": True,          # 防止子 worker 再次触发团队模式
            "test_command": self._to_text(base_context.get("test_command", "")),
            "mutation_contract": self._to_text(base_context.get("mutation_contract", "")),
            "allowed_write_paths": task.files,
            "required_reading_paths": task.files,
        }

        base_aliases = dict(base_context.get("path_aliases") or {})
        worker_ctx["path_aliases"] = {
            alias: target
            for alias, target in base_aliases.items()
            if target in task.files
        }

        # 预加载 task.files（权限隔离）
        file_contents: Dict[str, str] = {}
        for rel_path in task.files:
            full = os.path.join(self.workspace, rel_path)
            if os.path.isfile(full):
                try:
                    with open(full, "r", encoding="utf-8", errors="ignore") as f:
                        file_contents[rel_path] = f.read()
                except OSError:
                    pass
        if file_contents:
            worker_ctx["file_contents"] = file_contents

        child = FreecodeExecutor(
            workspace=self.workspace,
            llm_client=self.llm_client,
            context_optimizer=self.context_optimizer,  # D3 fix: 继承父级 context_optimizer
            memory=self.memory,  # [P1 Error Patterns] propagate memory to workers
        )
        os.environ["GSD_WORKER_MODE"] = "1"  # [P1-3] Worker 期间禁止触发 git hooks
        try:
            result = await child.run(worker_ctx, max_turns=worker_turns)
            worker_result = WorkerResult(
                task_id=task.id,
                changed_files=result.get("changed_files", []),
                summary=self._extract_worker_summary(result, task),
                success=result.get("success", False),
                turns_used=result.get("turns_used", 0),
            )
            self.logger.info(
                f"🐝 [Worker:{task.id}] 完成 success={worker_result.success} "
                f"changed={worker_result.changed_files}"
            )
            if reporter:
                if worker_result.success:
                    reporter.step_done(
                        orchestration_task_id,
                        iteration,
                        step_id,
                        extra={
                            "changed_files": worker_result.changed_files,
                            "turns_used": worker_result.turns_used,
                            "summary": worker_result.summary[:500],
                        },
                    )
                else:
                    reporter.step_failed(
                        orchestration_task_id,
                        iteration,
                        step_id,
                        reason="worker returned unsuccessful result",
                        extra={"turns_used": worker_result.turns_used},
                    )
            return worker_result
        except Exception as e:
            self.logger.error(f"🐝 [Worker:{task.id}] 执行异常: {e}")
            if reporter:
                reporter.step_failed(orchestration_task_id, iteration, step_id, reason=str(e)[:300])
            return WorkerResult(
                task_id=task.id, changed_files=[], summary="", success=False, turns_used=0
            )
        finally:
            os.environ.pop("GSD_WORKER_MODE", None)  # [P1-3] 恢复环境变量

    def _extract_worker_summary(self, result: Dict[str, Any], task: TaskNode) -> str:
        """
        AgentSpawn selective slicing：结构化摘要，保证输出始终是合法 JSON 且 ≤500 字符。

        B1 fix: 预算分配策略，在序列化前截断各字段，而非截断已生成的 JSON 字符串。
          - changed_files: 最多3条，每条路径 ≤60 字符
          - key_findings: 从200字符起，若超出 500 字符上限则每次缩减 20 字符直到合法
        这确保输出始终是可以被 json.loads() 解析的完整 JSON。
        """
        changed_files = result.get("changed_files", [])
        # 文件预算：最多3条，每条路径最多60字符（防止长路径列表撑爆预算）
        files_preview: List[str] = [f[:60] for f in changed_files[:3]]
        raw_findings = self._to_text(result.get("summary", ""))
        status = "success" if result.get("success") else "failed"

        def _build(kf: str) -> str:
            obj = {
                "task_id": task.id,
                "role": task.role,
                "changed_files": files_preview,
                "key_findings": kf,
                "status": status,
            }
            return json.dumps(obj, ensure_ascii=False)

        try:
            # 迭代缩减 key_findings 直到序列化结果 ≤500 字符（通常0~1次迭代）
            limit = 200
            serialized = _build(raw_findings[:limit])
            while len(serialized) > 500 and limit > 0:
                limit -= 20
                serialized = _build(raw_findings[:limit])
            return serialized
        except Exception:
            return f'{{"task_id": "{task.id}", "status": "error"}}'

    def _build_system_prompt(self, role: str = None, context: Optional[Dict[str, Any]] = None) -> str:
        """
        M1 fix: 为不同职责提供角色专属 system prompt。
        test_writer 和 implementer 的核心约束方向正好相反，用同一 prompt 会导致小模型角色漂移。
        """
        context = context or {}
        test_command = self._to_text(context.get("test_command", "")).strip() or "python3.11 -m pytest tests/ -v 2>&1 | tail -20"
        gai_protocol = self._freecode_gai_protocol(context)
        required_reading_clause = (
            "MANDATORY INITIAL READ:\n"
            "If the user context contains a <required_reading> block, you MUST call <read_file> for each listed file before any other action.\n\n"
        )
        _tools = (
            "TOOLS:\n"
            "<read_file path=\"...\" start=\"1\" end=\"100\" />\n"
            "<read_outline path=\"...\" />\n"
            "<grep pattern=\"...\" path=\"...\" />\n"
            "<find name=\"...\" path=\"...\" />\n"
            "<ls path=\"...\" />\n"
            "<run_cmd cmd=\"...\" />\n"
            "<write_file path=\"...\">...</write_file>\n"
            "<replace file=\"...\"><old>...</old><new>...</new></replace>\n"
            "<done>summary</done>\n\n"
            "FORMAT CRITICAL — write_file path MUST be an inline attribute:\n"
            "  CORRECT: <write_file path=\"src/foo.py\">import re\n\nclass Foo: ...</write_file>\n"
            "  WRONG:   <write_file>\\npath=\"src/foo.py\"\\ncontent=\"...\"\\n</write_file>\n"
            "  WRONG:   <file_write><path>src/foo.py</path><content>...</content></file_write>"
        )

        if role == "test_writer":
            return (
                "You are a TDD test engineer. Your ONLY output is test code.\n\n"
                + required_reading_clause +
                "MANDATORY PROTOCOL:\n"
                "1. Write tests BEFORE implementation exists. Tests MUST FAIL initially — red tests are correct TDD.\n"
                "2. Use <read_file> / <ls> to discover existing test patterns before writing.\n"
                "3. Never write business logic. If you find yourself implementing, STOP immediately.\n"
                "4. Use only the testing framework already in the project (detect from existing files).\n"
                "5. Output ONE tool call per turn. No markdown, no explanations.\n"
                "6. Write ALL tests for one file in a single <write_file> call.\n"
                "7. Call <done> when all intended test cases are written. Do NOT run tests yourself.\n"
                "8. Do not run git commands.\n\n"
                + gai_protocol
                + _tools
            )

        if role == "implementer":
            return (
                "You are a code implementer. Your goal: make failing tests pass.\n\n"
                + required_reading_clause +
                "MANDATORY PROTOCOL:\n"
                "1. Before ANY <replace> on an existing file, you MUST <read_file> that file first.\n"
                "2. <replace><old> must be exact text from read_file result, never from memory.\n"
                "3. To CREATE a new file, use <write_file> directly — no pre-read needed.\n"
                "4. Never modify test files. If tests seem wrong, report in <done>, do not fix them.\n"
                "5. Output ONE tool call per turn. No markdown, no explanations.\n"
                f"6. Run tests with the project command: <run_cmd cmd=\"{test_command}\" />\n"
                "   - 80%+ passing → call <done> immediately.\n"
                "   - After running same test command twice → MUST call <done> or fix code. No more test runs.\n"
                "7. Do not run git commands.\n\n"
                + gai_protocol
                + _tools
            )

        # 默认 system prompt（solo 路径 / refactor 角色 / 无角色）
        return (
            "You are FreecodeExecutor, an autonomous coding agent.\n\n"
            + required_reading_clause +
            "MANDATORY PROTOCOL — violating this means task failure:\n"
            "1. Before ANY <replace> on an existing file, you MUST <read_file> that file first.\n"
            "2. <replace><old> must be exact text from read_file result, never from memory.\n"
            "3. If replace fails, you MUST read_file again before the next replace.\n"
            "4. Output exactly ONE tool call per turn.\n"
            "5. Do not output markdown or explanations. Output XML tool call only.\n"
            "6. <done> can be called at any time — including when tests already pass and no changes are needed.\n"
            "7. Do not run git commands; git is orchestrator-managed.\n"
            "8. To CREATE a new file (e.g. string_utils.py), use <write_file> directly — no pre-read needed.\n"
            f"9. FIRST action: run tests with <run_cmd cmd=\"{test_command}\" />.\n"
            "   - If tests show 80%+ passing → call <done> immediately, no further changes needed.\n"
            "   - If tests are failing below 80% → write or fix code, then run tests ONCE more.\n"
            "   - After running tests twice with the same command → you MUST call <done> or fix code. NO more test runs.\n\n"
            + gai_protocol
            + _tools
        )

    def _freecode_gai_protocol(self, context: Dict[str, Any]) -> str:
        enabled = bool(context.get("freecode_gai")) or self._to_text(context.get("executor_workflow", "")).lower() in {
            "gai",
            "gai-native",
            "freecode-gai",
        }
        if not enabled:
            return ""
        return (
            "FREECODE GAI-NATIVE WORKFLOW:\n"
            "- You are the GSD execution endpoint, not a blind patch generator.\n"
            "- Audit first: ground yourself with required_reading, read_file, grep, ls, or existing context before edits.\n"
            "- Confirm scope internally: only write paths authorized by MutationContract/allowed_write_paths. If scope is insufficient, call <done> with the blocker.\n"
            "- Plan silently: choose the smallest safe implementation path; do not print prose, only XML tools.\n"
            "- Implement only after audit/scope are clear; prefer replace for existing files and write_file for new files.\n"
            "- Keep audit small: complete required_reading plus only the minimum extra read/search needed to choose the edit.\n"
            "- Once READY_TO_EDIT or a read-only block is reached, your next action MUST be <replace>, <write_file>, or structured <done> with a real blocker.\n"
            "- Do not use ordinary <done> to avoid implementation when allowed_write_paths contains a real writable target and no blocker exists.\n"
            "- Self-test: run the provided project test command after meaningful changes, at most twice for the same command.\n"
            "- Close out with structured <done> only after evidence is clear.\n"
            "GAI STATE MACHINE:\n"
            "- AUDIT: no writes yet; collect concrete read/search/test evidence and complete required_reading.\n"
            "- READY_TO_EDIT: enough read-only context; stop exploring. Output exactly one of <replace>, <write_file>, or structured <done> with blocked: true.\n"
            "- TESTING: after writes, run the project test command or explain why it cannot run.\n"
            "- CLOSEOUT: finish with the required structured evidence fields.\n"
            "STRUCTURED BLOCKER FIELDS (inside <done> when no safe edit is possible):\n"
            "blocked: true\n"
            "reason: ...\n"
            "missing_info_or_constraint: ...\n"
            "attempted_audit_summary: ...\n"
            "STRUCTURED CLOSEOUT FORMAT:\n"
            "<done>\n"
            "evidence: ...\n"
            "changed_files: ...\n"
            "tests: ...\n"
            "residual_risks: ...\n"
            "scope_blockers: ...\n"
            "</done>\n\n"
        )

    def _build_initial_message(self, context: Dict[str, Any]) -> str:
        """
        初始上下文注入策略：
        - 只预注入当前目标文件（若可推断）
        - 其余上下文按优先级截断
        - 控制在约 12k tokens（粗估 char/4）
        """
        spec = self._to_text(context.get("spec", ""))
        localization = self._to_text(context.get("localization", ""))
        ast_map = self._to_text(context.get("ast_map", ""))
        method_signatures = self._to_text(context.get("method_signatures", ""))
        project_rules = self._to_text(context.get("project_rules", ""))
        prev_feedback = self._to_text(context.get("prev_feedback", ""))
        ac = self._to_text(context.get("ac", ""))
        assignment = self._to_text(context.get("assignment", ""))
        role_name = self._to_text(context.get("role_name", ""))
        mutation_contract = self._to_text(context.get("mutation_contract", ""))
        executor_workflow = self._to_text(context.get("executor_workflow", ""))
        freecode_gai = bool(context.get("freecode_gai"))
        required_reading_paths = context.get("required_reading_paths") or []

        file_contents = context.get("file_contents") or {}
        if not isinstance(file_contents, dict):
            file_contents = {}

        target_file = self._extract_primary_target_file(localization, list(file_contents.keys()))
        current_file_content = file_contents.get(target_file, "") if target_file else ""

        # 其余文件（优先注入 tests/ 目录），预留 2000 token 空间
        other_files = {}
        for path, content in file_contents.items():
            if path != target_file and len(content) <= 8000:
                other_files[path] = content
        # 按 test 文件优先排序
        other_files_sorted = sorted(
            other_files.items(),
            key=lambda x: (0 if "test" in x[0].lower() else 1, x[0])
        )

        parts = []
        priorities = [
            ("spec", spec, 3000),
            ("current_file", current_file_content, 4000),
            ("freecode_gai", self._build_freecode_workcard(context) if freecode_gai or executor_workflow else "", 900),
            ("localization", localization, 1500),
            ("ast_map", ast_map, 1000),
            ("method_signatures", method_signatures, 800),
            ("project_rules", project_rules, 600),
            ("mutation_contract", mutation_contract, 800),
            ("prev_feedback", prev_feedback, 500),
            ("ac", ac, 700),
            ("assignment", assignment, 600),
            ("role_name", role_name, 200),
        ]

        for key, content, token_limit in priorities:
            if not content:
                continue

            if key == "current_file" and target_file:
                label = f"[当前目标文件: {target_file}]\n"
                # 大文件降级：注入 outline 提示而不是全文
                if len(content) > self.MAX_FILE_CHARS:
                    outline = self._tool_read_outline(target_file)
                    content = (
                        f"文件较大（{len(content)} 字符），已注入 AST 骨架。"
                        f"修改前必须用 <read_file path=\"{target_file}\" start=\"N\" end=\"M\" /> 读取具体行范围。\n\n"
                        f"{outline}"
                    )
            else:
                label = f"[{key}]\n"

            char_limit = token_limit * 4
            if len(content) > char_limit:
                content = content[:char_limit] + "\n...[内容过长，已截断。请用 read_file 获取完整内容]"

            parts.append(label + content)

        if not parts:
            return "Task context is empty. Start by exploring workspace with <ls path=\".\" />."

        preloaded_paths = set(file_contents.keys()) if file_contents else set()
        if required_reading_paths:
            parts.insert(0, "<required_reading>\n" + "\n".join(required_reading_paths) + "\n</required_reading>")

        # 注入其他预加载文件（test files 优先，合计预算 2000 tokens = 8000 chars）
        other_budget = 8000
        for fpath, fcontent in other_files_sorted:
            if other_budget <= 0:
                break
            allowed = min(len(fcontent), other_budget)
            snippet = fcontent[:allowed]
            if allowed < len(fcontent):
                snippet += "\n...[truncated]"
            parts.append(f"[预加载文件: {fpath}]\n{snippet}")
            other_budget -= allowed

        if preloaded_paths:
            parts.append(
                "[重要指令] 上述文件已完整预加载到你的上下文中，无需再用 <read_file> 读取。"
                "直接使用 <replace> 或 <write_file> 写入修改即可。"
            )

        return "\n\n---\n\n".join(parts)

    def _build_freecode_workcard(self, context: Dict[str, Any]) -> str:
        allowed = context.get("allowed_write_paths") or []
        required = context.get("required_reading_paths") or []
        return (
            "[FREECODE GAI WORKCARD]\n"
            f"Workflow: {self._to_text(context.get('executor_workflow', 'gai-native')) or 'gai-native'}\n"
            "Owner: FreecodeExecutor\n"
            "Mission: audit, scope-check, implement, self-test, evidence closeout\n"
            f"Allowed writes: {', '.join(allowed) if allowed else 'none'}\n"
            f"Required reading: {', '.join(required) if required else 'none'}\n"
            f"Test command: {self._to_text(context.get('test_command', '')).strip() or 'default project test command'}\n"
            "Closeout fields required: evidence, changed_files, tests, residual_risks, scope_blockers"
        )

    def _format_messages(self, messages: List[Dict[str, str]], loop_nudge: str = "") -> str:
        lines = [
            "[Conversation State]",
            "Follow the system protocol strictly. Output one XML tool call only.",
            "",
        ]
        for msg in messages:
            role = msg.get("role", "user").upper()
            content = msg.get("content", "")
            lines.append(f"[{role}]\n{content}\n")
        if loop_nudge:
            lines.append(f"[NOW] {loop_nudge}")
        else:
            lines.append("[NOW] Continue the task. Output one XML tool call only.")
        return "\n".join(lines)

    def _parse_attrs(self, attrs_text: str) -> Dict[str, str]:
        attrs = {}
        if not attrs_text:
            return attrs
        for k, v in re.findall(r'(\w+)\s*=\s*"([^"]*)"', attrs_text):
            attrs[k] = v
        for k, v in re.findall(r"(\w+)\s*=\s*'([^']*)'", attrs_text):
            if k not in attrs:  # double quotes take priority
                attrs[k] = v
        return attrs

    def _extract_primary_target_file(self, localization: str, fallback_files: List[str]) -> Optional[str]:
        # 优先从 localization 里提取路径
        path_candidates = re.findall(r"([\w./-]+\.(?:py|java|ts|tsx|js|jsx|vue|xml|go|rs|kt|yml|yaml))", localization or "")
        if path_candidates:
            return path_candidates[0]
        if fallback_files:
            return fallback_files[0]
        return None

    def _strip_outer_newlines(self, s: str) -> str:
        if s is None:
            return ""
        return s.strip("\n")

    def _truncate(self, s: str, max_len: int) -> str:
        if len(s) <= max_len:
            return s
        half = max_len // 2
        head = s[:half]
        tail = s[-half:]
        return f"{head}\n\n[TRUNCATED — {len(s) - len(head) - len(tail)} bytes omitted]\n\n{tail}"

    def _to_text(self, value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, str):
            return value
        if isinstance(value, (dict, list, tuple)):
            try:
                return json.dumps(value, ensure_ascii=False, indent=2)
            except Exception:
                return str(value)
        return str(value)

    def _to_int(self, value: Any) -> Optional[int]:
        if value is None or value == "":
            return None
        try:
            return int(value)
        except Exception:
            return None
