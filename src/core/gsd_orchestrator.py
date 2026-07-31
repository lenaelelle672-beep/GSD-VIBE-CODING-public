import asyncio
import logging
import os
import re
import json
import subprocess
import time
import traceback
from utils.udp_logger import hijack_root_logger
from memory.graph_memory import RepositoryMapMemory
from memory.lancedb_memory import LanceDBMemory
from memory.context_optimizer import ContextOptimizer
from agents.localizer import GsdLocalizer
from agents.evaluator import GsdEvaluator
from agents.freecode_executor import FreecodeExecutor
from agents.planner import GsdPlanner
from agents.investigator import RootCauseInvestigator
from utils.event_bus import vib_bus
from core.swarm_agency import SwarmSupervisor
from core.execution_policy import ExecutionPolicyEngine
from core.plan_runner import BuilderPlanRunner
from core.plan_state import PlanStateStore
from core.task_status_reporter import TaskStatusReporter
from core.gai_directive import GaiDirectiveRunner
from wal.wal_writer import WALWriter   # [B-1]
from wal.wal_reader import WALReader   # [B-1]
from utils.llm_client import OllamaClient
from utils.subprocess_env import sanitized_subprocess_env
from core.project_profile import ProjectProfile
from audit.trace import get_trace_id, new_trace_id, reset_audit_context, start_audit_context

class GsdOrchestrator:
    """
    GSD 3.0 原生进化版总控引擎 (The Vibe Orchestrator)。
    实现：FreecodeExecutor 单核执行 + 无限火力 (Model Drifting) + 规格驱动。
    """

    # [P0-1] 断点恢复：checkpoint 文件路径（相对于 workspace）
    _CHECKPOINT_FILE = ".gsd/state.json"

    # [P0-2] spec 范围缩减关键词（正则，忽略大小写）
    _SCOPE_REDUCTION_PATTERNS = [
        r'\btodo\b', r'\bv2\b', r'\b待实现\b', r'\b占位\b', r'\bplaceholder\b',
        r'\bfuture\b', r'\b暂不实现\b', r'\b后续\b', r'\b略去\b', r'\bskip\b',
    ]

    def __init__(self, workspace_path: str, task_id: str = "main", project_name: str = None):
        """初始化所有子系统：Agent 集群、记忆引擎、评估器。"""
        hijack_root_logger()

        self.workspace_path = workspace_path
        self.task_id = task_id
        self.project_name = project_name or os.path.basename(os.path.normpath(workspace_path)) or task_id
        self.logger = logging.getLogger("GSD-Orchestrator")
        self.project_profile = ProjectProfile.detect(workspace_path)
        self.plan_state_store = PlanStateStore(workspace_path)
        self.status_reporter = None
        self.execution_policy_engine = ExecutionPolicyEngine()
        self.builder_plan_runner = BuilderPlanRunner(
            workspace_path=workspace_path,
            project_profile=self.project_profile,
            execution_policy_engine=self.execution_policy_engine,
            logger=self.logger,
        )

        self.project_languages = self.project_profile.as_language_dict()
        self.logger.info(f"\u0001f310 项目语言栈检测结果: {self.project_languages}")
        _lang_constraint = self._build_language_constraint()

        _ENGINEERING_RULES = (
            "\n\n【工程执行规则】\n"
            "1. 先检测后编码：写代码前必须检测项目语言和技术栈（Java项目用mvn，React项目用npm）。"
            "禁止在Java项目中生成Python代码，禁止在Python项目中生成Java代码。\n"
            "2. 极简优先：能50行解决的不写200行。不加需求以外的功能，不为一次性代码做抽象。"
            "如果一个高级工程师看了觉得过度复杂，那就简化。\n"
            "3. 精准修改：只改目标文件，不碰无关代码。删除自己产生的废弃代码，但不删除已有的死代码。\n"
            "4. 目标驱动：每个任务必须有可验证的成功标准。'修复bug'='写一个复现测试→让它通过'。"
            "生成测试后必须验证测试框架是否匹配项目（Java用JUnit/MockMvc，React用Jest，Python用pytest）。"
        )

        self.meta_prompts = {
            "planner": "你是规格分析工程师。你拥有全局视界。你只输出可直接分发的 spec.md，绝不编写代码。",
            "builder": "你是规格执行工程师。你必须绝对无条件地遵循 spec.md 的逻辑。禁止擅自偏离规格做架构决策。" + _ENGINEERING_RULES + "\n\n" + _lang_constraint + "\n\n【三重禁令 - 违反即判死刑】\n1. 禁止输出 特长 标签或任何思维链内容\n2. 禁止输出 Markdown 文档、规格分析、或任何非代码内容\n3. 你的回复必须且只能以 `*** Begin Patch` 开头\n\n【输出格式铁律】你的全部输出必须采用强约束的结构化补丁块格式。\n你必须用这几个标志界定你的修改意图：\n*** Begin Patch\n*** Update File: filepath (若是修改已有文件)\n*** Add File: filepath (若是创建新文件)\n*** Delete File: filepath (若是删除文件)\n@@ 可选上下文描述\n- 这里是被移除的老代码行...\n+ 这里是被添加的新代码行...\n*** End Patch\n\n示例1 (修改)：\n*** Begin Patch\n*** Update File: src/main.py\n@@ update function\n- def old_function():\n+ def new_function():\n*** End Patch\n\n示例2 (创建新文件)：\n*** Begin Patch\n*** Add File: src/app/pages/NewPage.tsx\n@@ create new page\n+ import React from 'react';\n+ export default function NewPage() {\n+   return <div>Hello</div>;\n+ }\n*** End Patch\n\n注意：需要保留上下文代码（单行开头留个空格），或者是用 `-` 表示删除旧代码，`+` 表示新增代码。不得省略！\n\n再次强调：你的回复第一行必须是 *** Begin Patch，不要输出任何其他内容！",
            "evaluator": "你是质量验证哨兵。利用各种检查工具对代码输出判定是否与 spec.md 分毫不罢休。" + _ENGINEERING_RULES + "\n\n" + _lang_constraint,
            "localizer": "你是代码精准定位探针。你只负责告诉 Builder 该改哪个文件、哪个函数、哪一行。\n\n" + _lang_constraint
        }

        self.graph_radar = RepositoryMapMemory(workspace_path=workspace_path)
        self.vector_archive = LanceDBMemory(db_path=os.path.join(workspace_path, ".gsd", "memory", "lancedb"))
        self.localizer = GsdLocalizer(workspace_path=workspace_path)
        self.evaluator = GsdEvaluator(workspace_path=workspace_path)
        self.planner = GsdPlanner(workspace_path=workspace_path)

        # [重整 Phase 2] Builder 主路径切到 FreecodeExecutor，回到 scoped execution。
        self.llm_client = OllamaClient()
        self.llm_client.set_role("orchestrator")
        self.builder = FreecodeExecutor(
            workspace=workspace_path,
            llm_client=self.llm_client,
            context_optimizer=ContextOptimizer(role="builder"),
            memory=self.vector_archive,  # [P1 Error Patterns] pass memory for self-learning
        )

        self.investigator = RootCauseInvestigator(vector_archive=self.vector_archive, task_id=self.task_id)
        self.swarm_supervisor = SwarmSupervisor(workspace_path=workspace_path)

        self.context_optimizers = {
            "planner": ContextOptimizer(role="planner"),
            "evaluator": ContextOptimizer(role="evaluator"),
        }

        self.score_history: list = []
        self.epochs_completed = 0
        self.MAX_SPRINTS_PER_EPOCH = 8
        self._dual_reasoning_policy = self._derive_dual_reasoning_policy("")

    def _detect_project_languages(self) -> dict:
        profile = getattr(self, "project_profile", None) or ProjectProfile.detect(self.workspace_path)
        return profile.as_language_dict()

    def _build_language_constraint(self) -> str:
        lang = self.project_languages
        backend = lang.get("backend", "unknown")
        frontend = lang.get("frontend", "unknown")
        backend_map = {"java": "Java (Spring Boot)", "go": "Go", "rust": "Rust", "python": "Python", "unknown": "项目已有的语言"}
        frontend_map = {"react": "React + TypeScript", "vue": "Vue + TypeScript", "typescript": "TypeScript", "javascript": "JavaScript", "unknown": "项目已有的前端框架"}
        be = backend_map.get(backend, backend)
        fe = frontend_map.get(frontend, frontend)
        return (
            f"【语言铁律 - 最高优先级约束】\n"
            f"本项目是 {be} 后端 + {fe} 前端的全栈项目。\n"
            f"- 后端代码必须使用 {be}，绝对禁止使用 Python 或其他语言编写后端代码。\n"
            f"- 前端代码必须使用 {fe}，禁止混用其他前端框架。\n"
            f"- 新建文件时，后端文件必须以 .java 结尾（放在 src/main/java 下），前端文件必须以 .tsx/.ts 结尾。\n"
            f"- 测试文件：后端用 JUnit 5 + MockMvc，前端用 Jest + React Testing Library。\n"
            f"违反此约束即判定为失败。\n"
            f"{self.project_profile.build_path_rules()}"
        )

    # ============================================================
    # [L4 语法盾] 写入前语法预检
    # ============================================================
    def _pre_write_syntax_check(self, file_path: str, code: str) -> tuple:
        """
        写入文件前的语法预检。返回 (is_ok: bool, error_msg: str)。
        支持 Python (.py), Java (.java), TypeScript/TSX (.ts/.tsx)。
        """
        ext = os.path.splitext(file_path)[1].lower()

        # Python: 使用 compile() 做 AST 级别检查
        if ext == ".py":
            try:
                compile(code, file_path, 'exec')
                return (True, "")
            except SyntaxError as e:
                return (False, f"Python SyntaxError: {e.msg} (line {e.lineno})")

        # Java: 基本的括号平衡 + class/interface 关键字存在性检查
        if ext == ".java":
            braces = 0
            for ch in code:
                if ch == '{': braces += 1
                elif ch == '}': braces -= 1
                if braces < 0:
                    return (False, "Java 语法异常: 出现未匹配的 '}'")
            if braces != 0:
                return (False, f"Java 括号不平衡: 缺失 {abs(braces)} 个 {'{{' if braces > 0 else '}}'}")
            if "class " not in code and "interface " not in code and "enum " not in code and "record " not in code:
                return (False, "Java 文件缺少 class/interface/enum/record 声明")
            return (True, "")

        # TypeScript/TSX: 括号平衡 + 基本 export 存在性
        if ext in (".ts", ".tsx"):
            braces = 0
            parens = 0
            for ch in code:
                if ch == '{': braces += 1
                elif ch == '}': braces -= 1
                elif ch == '(': parens += 1
                elif ch == ')': parens -= 1
            if braces != 0:
                return (False, f"TS/TSX 花括号不平衡: 差值 {braces}")
            if parens != 0:
                return (False, f"TS/TSX 圆括号不平衡: 差值 {parens}")
            # 空文件或只有注释的文件也是不对的
            stripped = code.strip()
            if len(stripped) < 10:
                return (False, "TS/TSX 文件内容过短，疑似截断")
            return (True, "")

        # 其它文件类型：不做检查，直接放行
        return (True, "")

    async def execute_task(self, prompt: str, max_iterations: int = 20):
        trace_id = get_trace_id() or new_trace_id("gsd")
        start_audit_context(trace_id, task_id=getattr(self, "task_id", "main"))
        try:
            if GaiDirectiveRunner.is_gai_directive(prompt):
                self.logger.info("🧭 [GAI] 检测到 GAI directive，进入结构化执行路径")
                gai_wal_writer = None
                if hasattr(self, "plan_state_store"):
                    try:
                        gai_wal_writer = WALWriter(self.workspace_path)
                    except Exception:
                        gai_wal_writer = None
                runner = GaiDirectiveRunner(
                    workspace_path=self.workspace_path,
                    executor=self.builder,
                    project_profile=self.project_profile,
                    task_id=getattr(self, "task_id", "main"),
                    iteration=getattr(self, "_current_iteration", 0),
                    plan_state_store=getattr(self, "plan_state_store", None),
                    wal_writer=gai_wal_writer,
                )
                return await runner.run(prompt, max_turns=min(max_iterations, 20))
            return await self._execute_task_inner(prompt, max_iterations)
        finally:
            self._close_status_reporter()
            reset_audit_context()

    async def _execute_task_inner(self, prompt: str, max_iterations: int = 20):
        self.logger.info(f"开启 GSD 3.0 无限火力任务: {prompt}")

        # 工作区安全由 GateEngine/ExecutionPolicy 决策。这里不再自动 stash，避免隐藏或误伤用户改动。
        if not os.environ.get("GSD_WORKER_MODE"):
            workspace_gate = self.builder_plan_runner.gate_engine.inspect_workspace(self.workspace_path)
            if workspace_gate.dirty:
                self.logger.warning(
                    f"🚦 [WorkspaceGate] {workspace_gate.reason}，本任务后续将强制保守执行。"
                )

        # [P3-4.1] 启动指标采集
        try:
            from utils.metrics_collector import MetricsCollector
            self._metrics = MetricsCollector()
            self._metrics.start(task_id=self.task_id, project=self.project_name, prompt=prompt)
        except Exception:
            self._metrics = None

        await vib_bus.emit(event_type="status", data={"stage": "INITIALIZING"},
                           message=f"正在接入 Vibe 漂移池，目标：{prompt[:20]}...",
                           task_id=self.task_id, project=self.project_name)

        # [P0-1] 断点恢复：检查上次是否有未完成的 epoch
        # [B-1] WAL 优先：先尝试从 WAL 恢复，回退到 state.json
        _wal = WALWriter(self.workspace_path)
        self.status_reporter = TaskStatusReporter(self.plan_state_store, _wal)
        self.status_reporter.start()
        _wal_reader = WALReader(self.workspace_path)
        _wal_resume = _wal_reader.get_resume_state()
        checkpoint = _wal_resume or self._load_checkpoint()
        if checkpoint and checkpoint.get("task_id") not in {None, "", self.task_id}:
            self.logger.info(
                "↪️ [P0-1/B-1] 忽略其他任务的断点记录: "
                f"checkpoint_task={checkpoint.get('task_id')} current_task={self.task_id}"
            )
            checkpoint = None
        resume_from = checkpoint.get("iteration", 0) if checkpoint else 0
        if checkpoint:
            self.logger.info(f"🔄 [P0-1/B-1] 检测到断点记录，从 Epoch {resume_from + 1} 恢复")
            _wal.write_lifecycle_event(self.task_id, "RECOVERING", reason="checkpoint_or_wal_resume")
        else:
            _wal.write_lifecycle_event(self.task_id, "RUNNING", reason="task_started")

        for iteration in range(max_iterations):
            # [P0-1] 跳过已完成的 epoch
            if iteration < resume_from:
                continue
            self._current_iteration = iteration
            spec_file = self._resolve_spec_file(prompt, iteration)
            self._save_checkpoint(iteration, prompt, spec_file)
            _wal.write_checkpoint(self.task_id, iteration, prompt, spec_file)  # [B-1]
            self.status_reporter.mark_step(self.task_id, iteration, "epoch", "running")

            self.logger.info(f"--- GSD Sprint Epoch {iteration+1} ---")
            await vib_bus.emit(event_type="status", data={"stage": "PLANNING"},
                               message=f"正在规划 Phase {iteration+1}...", task_id=self.task_id, project=self.project_name)

            await self._generate_project_artifacts(prompt, iteration, spec_file)
            enhanced_prompt = f"User Task: {prompt}\nIteration: {iteration+1}"

            # Planner
            self.llm_client.set_role("planner")
            self.status_reporter.step_started(self.task_id, iteration, "planner")
            await self.planner.run(enhanced_prompt, spec_file)
            spec_artifact = os.path.relpath(spec_file, self.workspace_path)
            self.status_reporter.step_done(self.task_id, iteration, "planner", artifact=spec_artifact)

            # Localizer (异步包装，防止冻结事件循环)
            self.status_reporter.step_started(self.task_id, iteration, "localizer")
            localization_report = await asyncio.to_thread(self.localizer.run_localization, spec_text=enhanced_prompt)
            self.status_reporter.step_done(self.task_id, iteration, "localizer")

            # Topology
            self.status_reporter.step_started(self.task_id, iteration, "repo_map")
            await vib_bus.emit(
                event_type="status",
                data={"stage": "GRAPHIFY"},
                message="正在扫描仓库结构与符号索引...",
                task_id=self.task_id,
                project=self.project_name,
            )
            topology_context = self.graph_radar.generate_ast_map()
            self.status_reporter.step_done(self.task_id, iteration, "repo_map")

            project_context = self._load_project_context()
            preload_sigs = self._preload_related_signatures(enhanced_prompt)

            builder_context = (
                f"{project_context}\n\n"
                f"{self.project_profile.build_path_rules()}\n\n"
                f"{preload_sigs}\n\n{localization_report}\n\n{topology_context}"
            )

            # [P0-2] spec 范围缩减检测：扫描 spec.md 是否包含缩水关键词
            try:
                with open(spec_file, encoding="utf-8") as _sf:
                    _spec_lower = _sf.read().lower()
                _scope_hits = [p for p in self._SCOPE_REDUCTION_PATTERNS if re.search(p, _spec_lower)]
                if _scope_hits:
                    _warn_msg = (
                        f"⚠️ [P0-2 范围缩减告警] spec 中检测到缩水关键词 {_scope_hits[:5]}，"
                        "Builder 请勿省略任何「待实现」部分，必须完整实现所有功能！"
                    )
                    self.logger.warning(_warn_msg)
                    builder_context += f"\n\n{_warn_msg}"
            except Exception:
                pass

            # [A-1] LanceDB 历史经验召回 — 激活向量记忆主动检索（写多读多）
            try:
                recall = self.vector_archive.semantic_search_ki(prompt, top_k=3)
                if recall and "无相关记录" not in recall and len(recall) > 20:
                    builder_context += f"\n\n[🧠 历史经验召回]\n{recall}"
                    self._dual_reasoning_policy = self._derive_dual_reasoning_policy(recall)
                    self.logger.info(f"🧠 [A-1] 向量记忆已注入 Builder 上下文 ({len(recall)} chars)")
            except Exception as _e:
                self.logger.debug(f"A-1 向量召回跳过: {_e}")

            # [SWARM-OVERLOAD] 架构升维注入点
            if "[SWARM]" in prompt:
                self.logger.warning("🌪️ 检测到 [SWARM] 命令！老旧单线引擎脱离，全蜂群网状并发阵列 (Swarm Overload) 启动！")
                from core.swarm_agency import SwarmSupervisor

                self.llm_client.set_role("swarm")
                supervisor = SwarmSupervisor(self.workspace_path)
                success = await supervisor.execute_swarm(prompt, spec_file)

                if success:
                    self.logger.info("👑 Swarm 集成决战胜利。代码已完全合并且验证无误。")
                    await vib_bus.emit(event_type="status", data={"stage": "DONE"},
                                       message="蜂群并发阵列胜利！多兵线集结完毕。")
                    self._close_status_reporter()
                    return True
                else:
                    self.logger.error("❌ 蜂群协同战役由于部分小队阵亡而失败！")
                    await vib_bus.emit(event_type="status", data={"stage": "FAILED"},
                                       message="部分 Agent 打底崩溃，交叉集成遭到破坏。")
                    self._close_status_reporter()
                    return False

            consecutive_failures = 0
            evaluator_feedback = ""
            terminal_builder_failure = ""
            _c3_best = {"score": 0, "diff": None, "feedback": None, "untracked": {}}  # [C-3]

            while consecutive_failures < 3:
                full_builder_context = f"{builder_context}\n\n{evaluator_feedback}" if evaluator_feedback else builder_context

                self.llm_client.set_role("builder")
                if hasattr(self.builder, "reset_attempt_tracking"):
                    self.builder.reset_attempt_tracking()
                self.status_reporter.step_started(self.task_id, iteration, "builder")
                success = await self._run_builder(spec_file, extra_context=full_builder_context)

                if not success:
                    builder_result = getattr(self, "_last_builder_result", {}) or {}
                    builder_summary = builder_result.get("summary", "") if isinstance(builder_result, dict) else ""
                    reason = builder_summary or "Builder 未能产出有效变更"
                    self.status_reporter.step_failed(self.task_id, iteration, "builder", reason=reason[:300])
                    if self._is_terminal_builder_noop(builder_result):
                        terminal_builder_failure = reason
                        self.logger.error(f"🛑 [BuilderLoopGuard] 终止空转任务: {reason[:300]}")
                        break
                    consecutive_failures += 1
                    evaluator_feedback = "Builder 未能产出有效变更。请确保输出 Aider 风格的 SEARCH/REPLACE 块。"
                    continue
                self.status_reporter.step_done(self.task_id, iteration, "builder")

                compile_ok = self._post_build_compile_check()
                if not compile_ok:
                    self.plan_state_store.save_gate_snapshot(self.task_id, iteration, "compile_gate", "failed", {"reason": "compile failed"})
                    self.status_reporter.wal_writer.write_gate_snapshot(self.task_id, iteration, "compile_gate", "failed")
                    self.status_reporter.step_failed(self.task_id, iteration, "compile_gate", reason="compile failed")
                    self.logger.warning("🔧 [编译守卫] Builder 输出编译失败，精准回滚...")
                    restored = []
                    if hasattr(self.builder, "restore_attempt_files"):
                        restored = self.builder.restore_attempt_files()
                    if restored:
                        self.logger.warning(f"🔧 [编译守卫] 精准回滚了 {len(restored)} 个文件: {restored[:5]}")
                    else:
                        self.logger.warning("🔧 [编译守卫] 本轮无可恢复的 builder 文件快照，跳过代码回滚。")
                    consecutive_failures += 1
                    evaluator_feedback = "Builder 生成的代码编译失败（Java mvn compile），已精准回滚修改的文件。请只修改目标文件，不要覆盖已有代码。不要删除已有的 import。不要生成重复的类定义。"
                    continue
                self.plan_state_store.save_gate_snapshot(self.task_id, iteration, "compile_gate", "passed", {"reason": "compile passed"})
                self.status_reporter.wal_writer.write_gate_snapshot(self.task_id, iteration, "compile_gate", "passed")
                self.status_reporter.step_done(self.task_id, iteration, "compile_gate")

                await vib_bus.emit(event_type="status", data={"stage": "EVALUATING"},
                                   message="Vibe 执行完成，哨兵正在扫描...", task_id=self.task_id, project=self.project_name)
                await self._detect_file_drift(spec_file, localization_report)  # [P1-2]
                self.llm_client.set_role("evaluator")
                self.status_reporter.step_started(self.task_id, iteration, "evaluator")
                feedback = await self._run_evaluator()
                current_score = feedback.get("score", 0)
                if current_score:
                    self.plan_state_store.save_gate_snapshot(self.task_id, iteration, "evaluator", "passed" if current_score >= 90 else "failed", {"score": current_score})
                    self.status_reporter.wal_writer.write_gate_snapshot(self.task_id, iteration, "evaluator", "passed" if current_score >= 90 else "failed")
                    self.status_reporter.step_done(self.task_id, iteration, "evaluator", extra={"score": current_score})
                else:
                    self.plan_state_store.save_gate_snapshot(self.task_id, iteration, "evaluator", "failed", {"score": current_score})
                    self.status_reporter.wal_writer.write_gate_snapshot(self.task_id, iteration, "evaluator", "failed")
                    self.status_reporter.step_failed(self.task_id, iteration, "evaluator", reason=feedback.get("feedback", "")[:300], extra={"score": current_score})

                # [C-3] 多候选重排序：记录本 epoch 得分最高的 patch 状态
                if current_score > _c3_best["score"] and not os.environ.get("GSD_WORKER_MODE"):
                    try:
                        _c3_diff = subprocess.run(
                            ["git", "diff", "HEAD"], cwd=self.workspace_path,
                            capture_output=True, text=True, timeout=5
                        ).stdout
                        _c3_new_raw = subprocess.run(
                            ["git", "ls-files", "--others", "--exclude-standard"],
                            cwd=self.workspace_path, capture_output=True, text=True, timeout=5
                        ).stdout.strip().splitlines()
                        _c3_untracked = {}
                        for _nf in _c3_new_raw:
                            _fp = os.path.join(self.workspace_path, _nf.strip())
                            if os.path.exists(_fp):
                                with open(_fp, "r", errors="ignore") as _ff:
                                    _c3_untracked[_nf.strip()] = _ff.read()
                        _c3_best = {
                            "score": current_score, "diff": _c3_diff,
                            "feedback": feedback, "untracked": _c3_untracked,
                        }
                        self.logger.info(f"🏆 [C-3] 记录最优候选 (得分 {current_score})")
                    except Exception as _c3e:
                        self.logger.debug(f"C-3 候选记录跳过: {_c3e}")

                if self._is_task_done(feedback):
                    await vib_bus.emit(event_type="status", data={"stage": "DONE"},
                                       message=f"通关！得分 {current_score}。", task_id=self.task_id, project=self.project_name)
                    # [P3-4.1] 结束指标采集
                    if hasattr(self, '_metrics') and self._metrics:
                        self._metrics.merge_llm_usage(self.llm_client.get_usage_report())
                        self._metrics.record("evaluator_score", current_score)
                        self._metrics.finish(status="SUCCESS")
                    self._clear_checkpoint()  # [P0-1]
                    self.status_reporter.step_done(self.task_id, iteration, "epoch", extra={"score": current_score})
                    self._persist_task_experience(prompt, feedback, status="success")
                    self._close_status_reporter()
                    _wal.write_epoch_done(self.task_id, iteration, current_score)  # [B-1]
                    _wal.write_lifecycle_event(self.task_id, "STANDBY", reason="task_success")
                    _wal.write_task_done(self.task_id, "success")                  # [B-1]
                    _wal.truncate()                                                 # [B-1]
                    await self._ship_to_github(prompt)  # [C-1] 自动提交 PR
                    return {"status": "success", "score": current_score, "feedback": feedback.get("feedback", "Task completed successfully."), "ac_results": feedback.get("ac_results", [])}
                else:
                    evaluator_feedback = feedback.get("feedback", "")
                    if evaluator_feedback and self._is_invalid_test_feedback(evaluator_feedback):
                        evaluator_feedback = (
                            "[测试基础设施疑似无效] Evaluator 失败来自生成测试自身的 import/框架问题，"
                            "Builder 应优先修复或替换坏测试，而不是围绕错误模块名盲目补业务代码。\n"
                            f"原始反馈：{evaluator_feedback}"
                        )
                    consecutive_failures += 1

                    # [A-2] 连续 2 次失败 → 启动根因诊断并注入疫苗记忆
                    if consecutive_failures >= 2:
                        try:
                            spec_text = open(spec_file, encoding="utf-8").read()[:500] if os.path.exists(spec_file) else prompt
                            root_cause = await self.investigator.investigate_and_vaccinate(
                                current_spec=spec_text,
                                consecutive_failures=consecutive_failures,
                                last_eval_feedback=feedback,
                            )
                            if root_cause:
                                evaluator_feedback += f"\n\n[🔬 根因诊断 — 疫苗注入完成]\n{root_cause}"
                                self.logger.info(f"🔬 [A-2] 根因诊断已注入反馈上下文 ({len(root_cause)} chars)")
                        except Exception as _ie:
                            self.logger.debug(f"A-2 根因诊断跳过: {_ie}")

            if terminal_builder_failure:
                evaluator_feedback = terminal_builder_failure
                break

            # [C-3] 多候选重排序：epoch 所有尝试均失败后，恢复得分最高的候选状态
            if _c3_best["score"] > 0 and _c3_best.get("diff") is not None:
                try:
                    _cand_dir = os.path.join(self.workspace_path, ".gsd", "candidates")
                    os.makedirs(_cand_dir, exist_ok=True)
                    _patch_path = os.path.join(_cand_dir, "best_epoch.diff")
                    with open(_patch_path, "w", encoding="utf-8") as _pf:
                        _pf.write(_c3_best["diff"])
                    _untracked_dir = os.path.join(_cand_dir, "best_epoch_untracked")
                    for _uf, _uc in _c3_best["untracked"].items():
                        _ufp = os.path.join(_untracked_dir, _uf)
                        os.makedirs(os.path.dirname(_ufp), exist_ok=True)
                        with open(_ufp, "w", encoding="utf-8") as _ufw:
                            _ufw.write(_uc)
                    self.logger.info(
                        f"🏆 [C-3] Epoch {iteration+1} 多候选重排序完成，"
                        f"已保留最优候选 artifact (得分 {_c3_best['score']})，不执行 repo 级回滚/重放"
                    )
                except Exception as _c3_re:
                    self.logger.debug(f"C-3 保留最优候选失败: {_c3_re}")

        # [P3-4.1] 失败时也记录指标
        if hasattr(self, '_metrics') and self._metrics:
            self._metrics.merge_llm_usage(self.llm_client.get_usage_report())
            self._metrics.record("evaluator_score", locals().get("current_score", 0))
            self._metrics.finish(status="FAILED", error_message=locals().get("evaluator_feedback", "")[:200])
        self._clear_checkpoint()  # [P0-1]
        self._persist_task_experience(prompt, {"score": locals().get("current_score", 0), "feedback": locals().get("evaluator_feedback", "")}, status="failed")
        self._close_status_reporter()
        await vib_bus.emit(
            event_type="status",
            data={"stage": "INVESTIGATING", "state": "error", "score": locals().get("current_score", 0)},
            message=(locals().get("evaluator_feedback", "任务执行超过最大迭代次数未能收敛，或所有尝试均失败。") or "任务失败")[:500],
            task_id=self.task_id,
            project=self.project_name,
        )
        _wal.write_lifecycle_event(self.task_id, "ERROR", reason="task_failed")
        _wal.write_task_done(self.task_id, "failed")  # [B-1]
        _wal.truncate()                                # [B-1]
        return {"status": "failed", "score": locals().get("current_score", 0), "feedback": locals().get("evaluator_feedback", "任务执行超过最大迭代次数未能收敛，或所有尝试均失败。")}

    # ── [P0-1] 断点存档/恢复 ────────────────────────────────────────────────

    def _save_checkpoint(self, iteration: int, prompt: str, spec_path: str):
        """保存当前 epoch 状态到 .gsd/state.json，供崩溃后恢复。"""
        os.makedirs(os.path.join(self.workspace_path, ".gsd"), exist_ok=True)
        state = {
            "task_id": self.task_id,
            "iteration": iteration,
            "prompt": prompt,
            "spec_path": spec_path,
            "ts": time.time(),
        }
        with open(os.path.join(self.workspace_path, self._CHECKPOINT_FILE), "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)

    def _load_checkpoint(self) -> dict:
        """从 .gsd/state.json 读取上次断点，不存在时返回 None。"""
        path = os.path.join(self.workspace_path, self._CHECKPOINT_FILE)
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                self.logger.warning(f"[P0-1] 读取 checkpoint 失败，忽略: {e}")
        return None

    def _clear_checkpoint(self):
        """任务成功/失败结束后清除 checkpoint 文件。"""
        path = os.path.join(self.workspace_path, self._CHECKPOINT_FILE)
        try:
            os.remove(path)
        except FileNotFoundError:
            pass

    def _persist_task_experience(self, prompt: str, feedback: dict, status: str):
        """将任务结局写入长期记忆，失败疫苗之外也沉淀普通经验。同时记录结构化 error pattern 统计。"""
        try:
            score = feedback.get("score", 0) if isinstance(feedback, dict) else 0
            detail = feedback.get("feedback", "") if isinstance(feedback, dict) else str(feedback)
            self.vector_archive.persist_sprint_experience(
                spec=prompt,
                outcome=f"status={status}; score={score}; feedback={detail[:500]}",
                tags=[status, self.project_name, f"score-{score}"],
            )
        except Exception as exc:
            self.logger.debug(f"长期记忆归档跳过: {exc}")

        # [P1 Error Patterns] Record structured error pattern stats from executor
        try:
            error_stats = self.vector_archive.get_error_pattern_stats()
            if error_stats.get("total_patterns", 0) > 0:
                self.vector_archive.persist_sprint_experience(
                    spec=f"[ERROR-PATTERN-STATS] task={prompt[:80]}",
                    outcome=(
                        f"total_patterns={error_stats['total_patterns']}; "
                        f"overall_success_rate={error_stats.get('overall_success_rate', 0):.1f}%; "
                        f"top_failures={error_stats.get('top_failure_modes', [])[:3]}"
                    ),
                    tags=["error_patterns", status, self.project_name],
                )
                self.logger.info(
                    f"📊 [ErrorPatterns] 任务结束统计: {error_stats['total_patterns']} patterns, "
                    f"success_rate={error_stats.get('overall_success_rate', 0):.1f}%"
                )
        except Exception as exc:
            self.logger.debug(f"Error pattern 统计记录跳过: {exc}")

    def _derive_statistical_policy(self) -> dict | None:
        """
        [P2] Derive dual reasoning policy from error pattern statistics.
        Returns None if insufficient data (<10 samples), signalling keyword fallback.
        """
        vector_archive = getattr(self, "vector_archive", None)
        if not vector_archive or not hasattr(vector_archive, 'get_error_pattern_stats'):
            return None

        try:
            stats = vector_archive.get_error_pattern_stats()
        except Exception as e:
            logger = getattr(self, "logger", None)
            if logger:
                logger.debug(f"[P2] statistical policy stats read failed: {e}")
            return None

        if not isinstance(stats, dict):
            return None

        total_samples = stats.get("total_observations", stats.get("total_patterns", 0))
        if not isinstance(total_samples, (int, float)):
            return None
        if total_samples < 10:
            return None  # Not enough data — use keyword fallback

        policy = {}
        # overall_success_rate is a percentage (0-100)
        success_rate = stats.get("overall_success_rate", 50.0)

        # Cloud budget: if success rate is high, we can be more aggressive with cloud
        if success_rate > 70.0:
            policy["cloud_budget"] = "normal"
        elif success_rate > 40.0:
            policy["cloud_budget"] = "normal"
        else:
            policy["cloud_budget"] = "conserve"

        # Read strategy: based on read_loop error patterns
        rate_by_type = stats.get("success_rate_by_type", {})
        read_success = rate_by_type.get("read_loop", 50.0)
        if read_success < 30.0:
            policy["read_strategy"] = "guarded_local_first"
        else:
            policy["read_strategy"] = "local_first"

        # Write strategy: based on replace_mismatch and syntax_error_loop patterns
        write_error_types = ["replace_mismatch", "syntax_error_loop", "file_edit_loop"]
        write_fail_total = 0
        write_all_total = 0
        # We need raw counts; success_rate_by_type only has percentages.
        # Use top_failure_modes as a proxy for write error severity.
        top_failures = stats.get("top_failure_modes", [])
        write_fail_severity = sum(
            f.get("fail_count", 0) for f in top_failures
            if f.get("error_type") in write_error_types
        )
        overall_fail = stats.get("total_fail", 0)
        overall_total = total_samples

        # If write-related errors dominate the top failures, use guarded mode
        if overall_fail > 0 and write_fail_severity > 0:
            write_fail_ratio = write_fail_severity / max(1, overall_fail)
        else:
            write_fail_ratio = 0.0

        if write_fail_ratio > 0.5:
            policy["write_strategy"] = "cloud_final_guarded"
            policy["mode"] = "cloud_final_guarded"
        else:
            policy["write_strategy"] = "local_first"
            policy["mode"] = "hybrid"

        policy["reasons"] = [
            f"statistical: success_rate={success_rate:.1f}%, samples={total_samples}, "
            f"write_fail_ratio={write_fail_ratio:.2f}"
        ]
        return policy

    def _derive_dual_reasoning_policy(self, memory_recall: str) -> dict:
        """
        [P2] Hybrid policy derivation: statistics layer on top, keyword rules as fallback.

        Merge strategy:
          1. Try _derive_statistical_policy() first — uses error pattern data
          2. Always run keyword rules for edge cases (429, explicit memory warnings)
          3. Stats values take precedence for shared keys, keyword values fill gaps
          4. Log which layer drove each decision
        """
        # ── Layer 1: Statistical policy (data-driven) ──
        stats_policy = self._derive_statistical_policy()
        if stats_policy is not None:
            # Use statistical policy as the base
            policy = {
                "mode": stats_policy.get("mode", "cloud_final_guarded"),
                "read_strategy": stats_policy.get("read_strategy", "local_first"),
                "write_strategy": stats_policy.get("write_strategy", "cloud_final_guarded"),
                "cloud_budget": stats_policy.get("cloud_budget", "normal"),
                "reasons": list(stats_policy.get("reasons", [])),
            }
            logger = getattr(self, "logger", None)
            if logger:
                logger.info(
                    f"📊 [P2] Statistical policy activated: "
                    f"mode={policy['mode']}, read={policy['read_strategy']}, "
                    f"write={policy['write_strategy']}, budget={policy['cloud_budget']}"
                )
        else:
            # ── Layer 2: Keyword fallback (original logic) ──
            policy = {
                "mode": "cloud_final_guarded",
                "read_strategy": "local_first",
                "write_strategy": "cloud_final_guarded",
                "cloud_budget": "normal",
                "reasons": [],
            }

        # ── Keyword overlay: always check for critical signals ──
        # These override stats because they represent real-time conditions
        text = (memory_recall or "").lower()
        keyword_overrides = False

        if any(k in text for k in ["429", "too many requests", "rate limit", "打满", "熔断"]):
            policy["cloud_budget"] = "conserve"
            policy["reasons"].append("memory:cloud-rate-limit")
            keyword_overrides = True
        if any(k in text for k in ["read loop", "只读", "反复读", "stopped repeated read", "stopped read-only"]):
            policy["read_strategy"] = "guarded_local_first"
            policy["reasons"].append("memory:read-loop")
            keyword_overrides = True
        if any(k in text for k in ["vaccine", "dead-end", "失败", "failed", "score=0", "compile failure"]):
            policy["write_strategy"] = "cloud_final_guarded"
            policy["reasons"].append("memory:prior-failure")
            keyword_overrides = True
        if any(k in text for k in ["success", "score=90", "score=100", "成功"]):
            policy["reasons"].append("memory:prior-success")

        if keyword_overrides and stats_policy is not None:
            logger = getattr(self, "logger", None)
            if logger:
                logger.info("📊 [P2] Keyword overrides applied on top of statistical policy")
        elif stats_policy is None:
            logger = getattr(self, "logger", None)
            if logger:
                logger.debug("[P2] No statistical data (<10 samples), using keyword-only policy")

        return policy

    def _close_status_reporter(self):
        reporter = getattr(self, "status_reporter", None)
        if reporter:
            try:
                reporter.flush()
                reporter.stop()
            except Exception as exc:
                self.logger.debug(f"状态 reporter 关闭跳过: {exc}")

    # ── [C-1] GitHub PR 自动提交 ────────────────────────────────────────────

    async def _ship_to_github(self, prompt: str):
        """[C-1] 任务成功后自动 git commit + gh pr create。无 gh CLI 或无变更时静默跳过。"""
        if os.environ.get("GSD_AUTO_SHIP", "").lower() not in {"1", "true", "yes"}:
            self.logger.info("🚢 [C-1] GSD_AUTO_SHIP 未开启，跳过自动 git commit / PR")
            return
        try:
            # 检查是否有变更
            diff = subprocess.run(
                ["git", "diff", "--name-only"],
                cwd=self.workspace_path, capture_output=True, text=True, timeout=5
            )
            untracked = subprocess.run(
                ["git", "ls-files", "--others", "--exclude-standard"],
                cwd=self.workspace_path, capture_output=True, text=True, timeout=5
            )
            changed = (diff.stdout.strip() + "\n" + untracked.stdout.strip()).strip()
            if not changed:
                self.logger.info("🚢 [C-1] 无文件变更，跳过 PR 提交")
                return

            # git add + commit
            subprocess.run(["git", "add", "-A"], cwd=self.workspace_path, timeout=10)
            commit_msg = f"feat(gsd): {prompt[:72]}"
            subprocess.run(
                ["git", "commit", "-m", commit_msg],
                cwd=self.workspace_path, capture_output=True, timeout=15
            )

            # 尝试 gh pr create（无 gh CLI 时静默忽略）
            branch_res = subprocess.run(
                ["git", "branch", "--show-current"],
                cwd=self.workspace_path, capture_output=True, text=True, timeout=5
            )
            current_branch = branch_res.stdout.strip()
            if current_branch in ("main", "master", ""):
                self.logger.info("🚢 [C-1] 当前在主分支，跳过 PR 创建（避免直接推主干）")
                return

            pr_res = subprocess.run(
                ["gh", "pr", "create", "--fill", "--head", current_branch],
                cwd=self.workspace_path, capture_output=True, text=True, timeout=30
            )
            if pr_res.returncode == 0:
                pr_url = pr_res.stdout.strip().splitlines()[-1]
                self.logger.info(f"🚀 [C-1] PR 已创建: {pr_url}")
                await vib_bus.emit("status", {"stage": "SHIPPED"}, f"PR 已创建: {pr_url}",
                                   task_id=self.task_id, project=self.project_name)
            else:
                self.logger.debug(f"[C-1] gh pr create 跳过: {pr_res.stderr[:100]}")
        except FileNotFoundError:
            self.logger.debug("[C-1] gh CLI 未安装，跳过 PR 创建")
        except Exception as e:
            self.logger.debug(f"[C-1] PR 提交跳过: {e}")

    # ── [P1-2] 文件漂移检测 ─────────────────────────────────────────────────
    async def _detect_file_drift(self, spec_file: str, localization_report: str):
        """Builder 执行后检测未声明的新增文件（漂移告警）。"""
        try:
            result = subprocess.run(
                ["git", "ls-files", "--others", "--exclude-standard"],
                cwd=self.workspace_path, capture_output=True, text=True, timeout=5
            )
            new_files = [f.strip() for f in result.stdout.splitlines() if f.strip()]
            if not new_files:
                return

            spec_text = ""
            if os.path.exists(spec_file):
                with open(spec_file, encoding="utf-8") as f:
                    spec_text = f.read().lower()
            declared = spec_text + localization_report.lower()

            drift_files = [f for f in new_files if os.path.basename(f).lower() not in declared]
            if drift_files:
                preview = drift_files[:20]
                suffix = f" ... (+{len(drift_files) - len(preview)} more)" if len(drift_files) > len(preview) else ""
                self.logger.warning(
                    f"⚠️ [P1-2 文件漂移] Builder 新增了未在 spec/localization 中声明的文件: {preview}{suffix}"
                )
        except Exception as e:
            self.logger.debug(f"P1-2 漂移检测跳过: {e}")

    @staticmethod
    def _is_terminal_builder_noop(builder_result: dict) -> bool:
        if not isinstance(builder_result, dict):
            return False
        if builder_result.get("changed_files"):
            return False
        summary = str(builder_result.get("summary") or "").lower()
        terminal_markers = (
            "max turns reached",
            "loop interrupted",
            "stopped read-only",
            "read-only shell loop",
            "read-only tool loop",
            "repeated read loop",
            "stopped final decision turn",
            "final write-or-blocked decision turn",
        )
        return any(marker in summary for marker in terminal_markers) or GsdOrchestrator._is_structured_builder_blocker(summary)

    @staticmethod
    def _is_structured_builder_blocker(summary: str) -> bool:
        return all(
            marker in summary
            for marker in (
                "blocked:",
                "true",
                "reason:",
                "missing_info_or_constraint:",
                "attempted_audit_summary:",
            )
        )

    async def _run_builder(self, spec_file: str, extra_context=None):
        await vib_bus.emit(event_type="status", data={"stage": "BUILDING"},
                           message="🚀 VibeDrive 排队队列启动！正在执行架构降维与路由切割...",
                           task_id=self.task_id, project=self.project_name)
        try:
            with open(spec_file, 'r', encoding='utf-8') as f:
                spec = f.read()
            current_graph_view = self.graph_radar.get_summary_of_impacted_nodes() if hasattr(self.graph_radar, 'get_summary_of_impacted_nodes') else ""
            plan = await self.builder_plan_runner.prepare(
                spec=spec,
                extra_context=extra_context or "No extra context.",
                llm_client=self.llm_client,
                context_optimizer=self.context_optimizers.get("builder") or ContextOptimizer(role="builder"),
                graph_view=current_graph_view,
            )
            if not plan.ok:
                self.logger.error(f"🚫 [BuilderPlan] {plan.error}")
                if getattr(self, "status_reporter", None):
                    self.status_reporter.step_failed(self.task_id, getattr(self, "_current_iteration", 0), "builder_plan", reason=plan.error[:300])
                elif hasattr(self, "plan_state_store"):
                    self.plan_state_store.mark_step(self.task_id, getattr(self, "_current_iteration", 0), "builder_plan", "failed", reason=plan.error[:300])
                return False

            iteration = getattr(self, "_current_iteration", 0)
            if hasattr(self, "plan_state_store"):
                self.plan_state_store.save_builder_plan(self.task_id, iteration, plan)

            mutation_contract = plan.mutation_contract
            execution_policy = plan.execution_policy
            contract_artifact = ""
            if hasattr(self, "plan_state_store"):
                try:
                    contract_artifact = self.plan_state_store.save_contract_snapshot(self.task_id, iteration, mutation_contract)
                except Exception as exc:
                    self.logger.debug(f"contract snapshot skipped: {exc}")
            if getattr(self, "status_reporter", None):
                try:
                    self.status_reporter.wal_writer.write_contract_snapshot(
                        self.task_id,
                        iteration,
                        mutation_contract.contract_id,
                        artifact=contract_artifact,
                    )
                except Exception:
                    pass
            if plan.workspace_gate:
                self.logger.info(
                    f"🚦 [WorkspaceGate] dirty={plan.workspace_gate.dirty} reason={plan.workspace_gate.reason} "
                    f"signals={plan.workspace_gate.signals}"
                )
            self.logger.info(
                f"🧭 [ExecutionPolicy] mode={execution_policy.mode} reason={execution_policy.reason} "
                f"signals={execution_policy.signals}"
            )

            allowed_targets = mutation_contract.allowed_write_paths
            self.logger.info(f"🗂️ 切片侦测完毕，锁定待处理核心: {len(allowed_targets)}， {allowed_targets}")
            await vib_bus.emit(
                event_type="status",
                data={"stage": "BUILDING_QUEUE"},
                message=f"🗂️ 长官指令切割完毕：锁定 {len(allowed_targets)} 个突击目标文件。",
                task_id=self.task_id,
                project=self.project_name,
            )

            builder_context = {
                "spec": spec,
                "localization": plan.safe_context,
                "ast_map": plan.graph_view or plan.workspace_tree,
                "method_signatures": self._preload_related_signatures(spec),
                "project_rules": self._build_language_constraint(),
                "assignment": "只允许修改 MutationContract 明确授权的文件；优先让编译和测试通过。",
                "role_name": "implementer",
                "executor_workflow": "gai-native",
                "freecode_gai": True,
                "file_contents": plan.file_contents,
                "allowed_write_paths": allowed_targets,
                "required_reading_paths": mutation_contract.required_read_paths,
                "path_aliases": mutation_contract.path_aliases,
                "contract_id": mutation_contract.contract_id,
                "trace_id": get_trace_id(),
                "mutation_contract": mutation_contract.render_for_prompt(),
                "test_command": self.builder_plan_runner.get_test_command(),
                "team_mode": execution_policy.mode,
                "team_mode_reason": execution_policy.reason,
                "dual_reasoning_policy": (
                    self._dual_reasoning_policy
                    if hasattr(self, "_dual_reasoning_policy")
                    else self._derive_dual_reasoning_policy("")
                ),
                "status_reporter": getattr(self, "status_reporter", None),
                "task_id": self.task_id,
                "iteration": iteration,
            }

            result = await self.builder.run(builder_context, max_turns=20)
            changed_files = result.get("changed_files", []) if isinstance(result, dict) else []
            success = bool(result.get("success")) if isinstance(result, dict) else False
            summary = result.get("summary", "") if isinstance(result, dict) else ""
            self._last_builder_result = {
                "success": success,
                "changed_files": changed_files,
                "summary": summary,
            }
            self.logger.info(
                f"🧠 [FreecodeBuilder] success={success} changed={changed_files[:6]} summary={summary[:120]}"
            )
            if getattr(self, "status_reporter", None):
                if success:
                    self.status_reporter.step_done(
                        self.task_id, iteration, "builder_result",
                        extra={"changed_files": changed_files, "summary": summary[:500]},
                    )
                else:
                    self.status_reporter.step_failed(
                        self.task_id, iteration, "builder_result",
                        reason=summary[:300], extra={"changed_files": changed_files},
                    )
            elif hasattr(self, "plan_state_store"):
                self.plan_state_store.mark_step(
                    self.task_id, iteration, "builder_result", "done" if success else "failed",
                    extra={"changed_files": changed_files, "summary": summary[:500]},
                )
            return success
        except Exception as e:
            self.logger.error(f"💥 Builder 阶段崩溃: {traceback.format_exc()}")
            return False

    async def _run_evaluator(self):
        return await self.evaluator.run_evaluation()

    def _is_invalid_test_feedback(self, feedback: str) -> bool:
        text = (feedback or "").lower()
        invalid_markers = [
            "testcompile",
            "test-compile",
            "compilation error",
            "src/test/java",
            "找不到符号",
            "cannot find symbol",
            "package com.example",
            "测试基础设施异常",
            "no tests found",
            "zero tests discovered",
            "no module named",
            "modulenotfounderror",
            "importerror",
            "founderror",
        ]
        return any(marker.lower() in text for marker in invalid_markers)

    def _is_task_done(self, feedback: dict) -> bool:
        return feedback.get("score", 0) >= 90

    def _load_project_context(self) -> str:
        context_dir = os.path.join(self.workspace_path, ".gsd", "context")
        if not os.path.isdir(context_dir):
            return ""
        parts = []
        for fn in sorted(os.listdir(context_dir)):
            if fn.endswith(".md"):
                fp = os.path.join(context_dir, fn)
                content = open(fp, encoding="utf-8").read().strip()
                if content:
                    parts.append(f"[Project Context: {fn}]\n{content}")
        if parts:
            self.logger.info(f"📋 [Context] 注入了 {len(parts)} 个项目规范文件")
        return "\n\n".join(parts)

    def _preload_related_signatures(self, task_description: str) -> str:
        requested_classes = set(re.findall(
            r'\b[A-Z][A-Za-z0-9_]*(?:Controller|Service|Mapper|Repository)\b',
            task_description or "",
        ))
        if not requested_classes:
            return ""

        requested_stems = {
            re.sub(r'(Controller|Service|Mapper|Repository)$', '', name)
            for name in requested_classes
        }
        sigs = []
        source_roots = [
            root for root in self.project_profile.source_roots
            if root.replace('\\', '/').endswith('src/main/java')
        ]
        for source_root in source_roots:
            base = os.path.join(self.workspace_path, source_root)
            if not os.path.isdir(base):
                continue
            for root, _, files in os.walk(base):
                for filename in files:
                    if not filename.endswith('.java'):
                        continue
                    class_name = filename[:-5]
                    if class_name not in requested_classes and not any(
                        class_name.startswith(stem) for stem in requested_stems if stem
                    ):
                        continue
                    path = os.path.join(root, filename)
                    with open(path, encoding="utf-8", errors="ignore") as source_file:
                        content = source_file.read()
                    methods = re.findall(r'public\s+\S+\s+\w+\([^)]*\)', content)
                    if methods:
                        rel_path = os.path.relpath(path, self.workspace_path)
                        sigs.append(f"// {rel_path}\n" + "\n".join(f"  {m}" for m in methods[:15]))

        if sigs:
            self.logger.info(f"📋 [P1 PreRead] 预读了 {len(sigs)} 个相关文件的方法签名")
            return "[Related Method Signatures - DO NOT invent methods, only use these]\n" + "\n\n".join(sigs)
        return ""

    def _post_build_compile_check(self) -> bool:
        if self.project_profile.backend_language == "java":
            if self.project_profile.backend_root and self.project_profile.backend_root != ".":
                compile_cmd = f"cd {self.project_profile.backend_root} && mvn compile -q"
            else:
                compile_cmd = "mvn compile -q"
            try:
                r = subprocess.run(
                    ["bash", "-c", compile_cmd],
                    cwd=self.workspace_path, capture_output=True, text=True, timeout=120,
                    env=sanitized_subprocess_env(),
                )
                if r.returncode != 0:
                    errs = (r.stderr or r.stdout or "")[:300]
                    self.logger.error(f"🔧 [编译守卫] mvn compile 失败: {errs}")
                    return False
                self.logger.info("🔧 [编译守卫] mvn compile 通过 ✅")
            except Exception as e:
                self.logger.warning(f"🔧 [编译守卫] 编译检查异常: {e}")
        return True

    def _normalize_builder_path(self, file_path: str, fallback: str = "") -> str:
        candidate = file_path or fallback
        if not candidate or candidate == "核心业务流入口":
            return candidate
        normalized = self.project_profile.normalize_path(candidate)
        if normalized != candidate:
            self.logger.info(f"📍 [路径归一] {candidate} -> {normalized}")
        return normalized

    def _normalize_target_files(self, target_files: list) -> list:
        normalized = []
        seen = set()
        for item in target_files:
            path = self._normalize_builder_path(item)
            if not path or path in seen:
                continue
            seen.add(path)
            normalized.append(path)
        return normalized

    def _extract_file_candidates_from_text(self, text: str, limit: int = 12) -> list:
        if not text:
            return []
        pattern = r'([\w./-]+\.(?:java|xml|yml|yaml|properties|py|ts|tsx|js|jsx|json|md|go|rs))'
        raw = re.findall(pattern, text)
        return self._normalize_target_files(raw)[:limit]

    def _get_builder_test_command(self) -> str:
        if self.project_profile.backend_language == "java":
            if self.project_profile.backend_root and self.project_profile.backend_root != ".":
                return f"cd {self.project_profile.backend_root} && mvn test -q -DskipTests=false 2>&1 | tail -30"
            return "mvn test -q -DskipTests=false 2>&1 | tail -30"
        if self.project_profile.frontend_language in {"react", "vue", "typescript", "javascript"}:
            if self.project_profile.frontend_root and self.project_profile.frontend_root != ".":
                return f"cd {self.project_profile.frontend_root} && npm test -- --watchAll=false 2>&1 | tail -30"
            return "npm test -- --watchAll=false 2>&1 | tail -30"
        return "python3.11 -m pytest tests/ -v 2>&1 | tail -30"

    def _load_builder_file_contents(self, paths: list, limit: int = 8) -> dict:
        loaded = {}
        for rel_path in paths[:limit]:
            full_path = os.path.join(self.workspace_path, rel_path)
            if not os.path.isfile(full_path):
                continue
            try:
                with open(full_path, "r", encoding="utf-8", errors="ignore") as f:
                    loaded[rel_path] = f.read()
            except Exception:
                continue
        return loaded

    def _resolve_spec_file(self, prompt: str, iteration: int) -> str:
        if self._prompt_protects_doc(prompt, "spec.md"):
            safe_task_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", self.task_id or "task")
            return os.path.join(
                self.workspace_path,
                ".gsd",
                "generated_specs",
                f"{safe_task_id}-epoch-{iteration + 1}.md",
            )
        return os.path.join(self.workspace_path, "spec.md")

    @staticmethod
    def _prompt_protects_doc(prompt: str, filename: str) -> bool:
        text = (prompt or "").lower()
        name = filename.lower()
        if name not in text:
            return False
        protect_markers = (
            "不改", "不要改", "禁止", "不要触碰", "不触碰", "不修改", "别改",
            "do not", "don't", "dont", "never", "avoid modifying",
        )
        return any(marker in text for marker in protect_markers)

    async def _generate_project_artifacts(self, prompt: str, iteration: int, spec_file: str):
        """[P5-6.3] 生成项目辅助产物（spec.md 占位、进度日志等）。"""
        if not os.path.exists(spec_file):
            # 如果 spec.md 不存在，创建初始模板
            try:
                os.makedirs(os.path.dirname(spec_file), exist_ok=True)
                with open(spec_file, 'w', encoding='utf-8') as f:
                    f.write(f"# Sprint Spec (Auto-generated)\n\n## Task\n{prompt[:500]}\n\n## Iteration\n{iteration + 1}\n")
                self.logger.info(f"📝 初始 spec 模板已生成: {spec_file}")
            except Exception as e:
                self.logger.warning(f"⚠️ spec 生成失败: {e}")

    def _list_workspace_files(self) -> str:
        """扫描工作区文件列表，注入 Builder prompt 帮助模型精准定位。"""
        files = []
        for root, dirs, filenames in os.walk(self.workspace_path):
            dirs[:] = [d for d in dirs if d not in {"__pycache__", ".git", ".venv", "node_modules", ".lancedb", "graphify-out"}]
            for f in filenames:
                if f.endswith(('.py', '.js', '.html', '.css', '.java', '.go', '.rs', '.ts')):
                    rel = os.path.relpath(os.path.join(root, f), self.workspace_path)
                    files.append(rel)
        return "\n".join(files) if files else "(empty workspace)"
