import os
import json
import logging
import asyncio
import shutil
import subprocess
import time
import re
from typing import List, Dict, Optional
from utils.llm_client import OllamaClient
from agents.freecode_executor import FreecodeExecutor
from agents.evaluator import GsdEvaluator
from memory.context_optimizer import ContextOptimizer
from utils.event_bus import vib_bus
from core.mutation_contract import MutationContract
from core.project_profile import ProjectProfile
from core.swarm_scheduler import FilePartitionScheduler

class SwarmRoleProxy:
    """
    单个动态生成的蜂群角色。
    所有代码执行统一走 FreecodeExecutor，Swarm 只做分工和隔离。
    """
    def __init__(self, role_name: str, assignment: str, workspace_path: str, target_files: Optional[List[str]] = None):
        self.role_name = role_name
        self.assignment = assignment
        self.workspace_path = workspace_path
        self.target_files = target_files or []
        self.logger = logging.getLogger(f"Role-{role_name}")
        self.llm = OllamaClient()
        self.project_profile = ProjectProfile.detect(workspace_path)
        self.executor = FreecodeExecutor(
            workspace=workspace_path,
            llm_client=self.llm,
            context_optimizer=ContextOptimizer(role="builder"),
        )

    def _guess_executor_role(self) -> str:
        lowered = self.role_name.lower()
        if any(k in lowered for k in ("test", "qa", "quality", "assurance", "unittest", "tdd")):
            return "test_writer"
        return "implementer"

    def _extract_candidate_files(self, text: str, limit: int = 12) -> List[str]:
        pattern = r'([\w./-]+\.(?:java|xml|yml|yaml|properties|py|ts|tsx|js|jsx|json|md|go|rs))'
        raw = re.findall(pattern, text or "")
        seen = set()
        out = []
        for item in raw:
            normalized = self.project_profile.normalize_path(item)
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            out.append(normalized)
            if len(out) >= limit:
                break
        return out

    def _load_file_contents(self, paths: List[str], limit: int = 8) -> Dict[str, str]:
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

    def _get_test_command(self) -> str:
        if self.project_profile.backend_language == "java":
            if self.project_profile.backend_root and self.project_profile.backend_root != ".":
                return f"cd {self.project_profile.backend_root} && mvn test -q -DskipTests=false 2>&1 | tail -30"
            return "mvn test -q -DskipTests=false 2>&1 | tail -30"
        if self.project_profile.frontend_language in {"react", "vue", "typescript", "javascript"}:
            if self.project_profile.frontend_root and self.project_profile.frontend_root != ".":
                return f"cd {self.project_profile.frontend_root} && npm test -- --watchAll=false 2>&1 | tail -30"
            return "npm test -- --watchAll=false 2>&1 | tail -30"
        return "python3.11 -m pytest tests/ -v 2>&1 | tail -30"

    async def operate(self, global_spec_path: str) -> bool:
        """开始在该岗位上执行作业"""
        self.logger.info(f"🦾 [{self.role_name}] 特种 Agent 醒来！准备着手：{self.assignment}")
        # 通过 event_bus 广播上线
        await vib_bus.emit(event_type="status", data={"role": self.role_name, "state": "acting"}, message=f"[{self.role_name}] 正在针对局部职责进行猛烈突击...")

        try:
            with open(global_spec_path, "r", encoding="utf-8") as f:
                spec_content = f.read()
        except (IOError, OSError) as e:
            spec_content = f"Failed to load specific spec ({e}), proceed with prompt."
        role = self._guess_executor_role()
        candidate_files = self.target_files or self._extract_candidate_files(spec_content + "\n" + self.assignment)
        mutation_contract = MutationContract.build(
            spec_text=spec_content + "\n" + self.assignment,
            target_files=candidate_files,
            project_profile=self.project_profile,
            localization_report=self.assignment,
        )

        allowed_write_paths = mutation_contract.allowed_write_paths
        required_reads = mutation_contract.required_read_paths
        path_aliases = mutation_contract.path_aliases

        if not allowed_write_paths:
            self.logger.warning(
                f"⚠️ [{self.role_name}] 未能从分工中提取明确文件边界，降级为无白名单执行。"
            )

        file_contents = self._load_file_contents(required_reads or allowed_write_paths)
        context = {
            "spec": spec_content,
            "localization": self.assignment,
            "assignment": self.assignment,
            "role_name": role,
            "_worker_mode": True,
            "team_mode": "force_solo",
            "team_mode_reason": "Swarm 已在控制平面并发分工，单个角色内部禁止再次蜂群分裂",
            "file_contents": file_contents,
            "allowed_write_paths": allowed_write_paths,
            "required_reading_paths": required_reads,
            "path_aliases": path_aliases,
            "mutation_contract": mutation_contract.render_for_prompt(),
            "project_rules": self.project_profile.build_path_rules(),
            "test_command": self._get_test_command(),
        }

        self.logger.info(f"⚡ [{self.role_name}] 进入 FreecodeExecutor 单核执行路径...")
        result = await self.executor.run(context, max_turns=20)
        success = bool(result.get("success"))

        if success:
            changed = result.get("changed_files", [])
            self.logger.info(f"✅ [{self.role_name}] 局部破袭成功。changed={changed}")
            await vib_bus.emit(event_type="event", data={"role": self.role_name, "state": "done"}, message=f"[{self.role_name}] 回报：我已经搞定本职防线。")
        else:
            self.logger.error(f"❌ [{self.role_name}] 战线崩溃 (FreecodeExecutor 执行失败)！")
        return success

class SwarmSupervisor:
    """
    动态多 Agent 调度枢纽。
    不再依赖固定流水线。它会：
    1. 研判原始命题，利用 LLM 列出需要的兵种名单。
    2. 即时召唤 (spawn) 对应职业的 RoleProxy 并分发特制任务卡。
    3. 并发打响所有 Agent。
    4. 执行终期兵种会师（Reconcile/Merge）。
    """
    # [P2-3.3] 并发控制信号量 — 限制同时执行的文件级构建数
    MAX_CONCURRENT_AGENTS = int(os.environ.get("SWARM_MAX_CONCURRENT", "3"))

    def __init__(self, workspace_path: str):
        self.workspace_path = workspace_path
        self.logger = logging.getLogger("SwarmSupervisor")
        self.llm = OllamaClient()
        self._semaphore = asyncio.Semaphore(self.MAX_CONCURRENT_AGENTS)
        self.file_scheduler = FilePartitionScheduler()

    @staticmethod
    def _safe_agent_slug(role_name: str) -> str:
        slug = re.sub(r'[^a-zA-Z0-9._-]+', '-', (role_name or "agent").strip().lower())
        slug = slug.strip("-._")
        return slug[:48] or "agent"

    async def _draft_agency_manifest(self, user_prompt: str, formatted_spec: str) -> List[Dict]:
        """
        核心智能分发：让模型根据 Spec 自主“创造”并行的岗哨。
        """
        sys_prompt = (
            "You are an elite Software Architecture Supervisor. "
            "Your task is to analyze the user's project request and the overall Spec. "
            "Then, you must dynamically DECIDE how many specific AI coding agents we need to spawn in parallel. "
            "Provide exactly a JSON array of objects. Each object should have 'role_name' and 'specific_assignment'. "
            "Limit to maximum 3 agents to avoid overloading local capacity.\n\n"
            "Example:\n[\n"
            "   {\"role_name\": \"Core_API_Engineer\", \"specific_assignment\": \"Implement the core calculation handlers without UI.\"},\n"
            "   {\"role_name\": \"UnitTest_Expert\", \"specific_assignment\": \"Write strictly bounded pure unit tests in tests/ corresponding to the API.\"}\n"
            "]\n"
        )
        query = f"Based on this goal:\n{user_prompt}\n\nAnd this Spec:\n{formatted_spec}\n\nOutput only the JSON schema as requested."

        self.logger.info("🧠 正在请示高维度意识架构，动态评估需要什么职衔的 Agent...")
        raw_out = self.llm._sync_generate(prompt=query, system_prompt=sys_prompt)

        # 宽容型提取 JSON 拦截
        import re
        match = re.search(r'\[\s*\{.*?\}\s*\]', raw_out, re.DOTALL)
        if match:
            try:
                manifest = json.loads(match.group(0))
                return manifest
            except (json.JSONDecodeError, ValueError) as e:
                self.logger.warning(f"⚠️ Agent 清单 JSON 解析失败: {e}")

        # 退化（防崩溃兜底）：当场派生两个基础角色
        self.logger.warning("Agent 职级配平失败！强制派发基础配置组合：一明一暗！")
        return [
            {"role_name": "LoneWolf_Coder", "specific_assignment": "Focus on main functional logic realization entirely."},
            {"role_name": "Quality_Assurance", "specific_assignment": "Create tests for the main functional logic and ensure reliability."}
        ]

    async def execute_swarm(self, user_prompt: str, spec_file_path: str):
        """
        动态并联爆发现有的全蜂群架构！
        """
        # 读取早已被 Planner 生成出来的神圣 Spec 法典
        try:
            with open(spec_file_path, "r", encoding="utf-8") as f:
                spec_content = f.read()
        except (IOError, OSError) as e:
            spec_content = f"Failed to load specific spec ({e}), proceed with prompt."

        # 1. 向大盘征集职级清单
        roles_manifest = await self._draft_agency_manifest(user_prompt, spec_content)

        self.logger.info(f"✨ 决定瞬间从虚空中创造 {len(roles_manifest)} 员大将!")
        await vib_bus.emit(event_type="status", data={"stage": "SWARM_FORGE"}, message=f"主频大脑下达作战图：发现战线需要 {len(roles_manifest)} 种工种！系统正在即时凭空造人！")

        # 2. 实例召唤
        agent_squad = []
        for rm in roles_manifest[:3]: # 本地机器限制最大 3 并发
            r_name = rm.get("role_name", "UnknownAgent")
            r_assign = rm.get("specific_assignment", "Help the team out.")
            target_files = self._extract_candidate_files(spec_content + "\n" + r_assign)
            proxy = SwarmRoleProxy(
                role_name=r_name,
                assignment=r_assign,
                workspace_path=self.workspace_path,
                target_files=target_files,
            )
            agent_squad.append(proxy)

        await vib_bus.emit(event_type="status", data={"stage": "SWARM_RUSH"}, message=f"🔥 {len(agent_squad)} 名专门兵种被唤醒！")

        # 3. [TDD 两波执行] 先测试后编码，遵循 TDD 铁律
        # [P2-3.3] 使用信号量控制并发度
        # [P1-3] Worker 期间设置 GSD_WORKER_MODE，防止 pre-commit hooks 拦截
        async def _guarded_operate(agent):
            async with self._semaphore:
                os.environ["GSD_WORKER_MODE"] = "1"
                try:
                    return await agent.operate(global_spec_path=spec_file_path)
                finally:
                    os.environ.pop("GSD_WORKER_MODE", None)

        async def _guarded_operate_with_worktree(agent) -> dict:
            """[C-4] 每个 Worker 在独立 git worktree 中运行，收集变更但不立即合并（供行级冲突检测）。"""
            ts = int(time.time() * 1000) % 100000
            safe_role = self._safe_agent_slug(agent.role_name)
            branch_name = f"gsd-worker-{safe_role}-{ts}"
            worktree_path = os.path.join(self.workspace_path, ".gsd", "worktrees", safe_role)

            # 清理残留的旧 worktree
            if os.path.exists(worktree_path):
                subprocess.run(
                    ["git", "worktree", "remove", "--force", worktree_path],
                    cwd=self.workspace_path, capture_output=True, timeout=10
                )

            # 尝试创建 worktree；失败则降级到直接执行
            wt_result = subprocess.run(
                ["git", "worktree", "add", worktree_path, "-b", branch_name],
                cwd=self.workspace_path, capture_output=True, text=True, timeout=15
            )
            if wt_result.returncode != 0:
                self.logger.warning(
                    f"⚠️ [C-4] worktree 创建失败 ({agent.role_name})，降级直接执行: "
                    f"{wt_result.stderr[:80]}"
                )
                fallback_ok = await _guarded_operate(agent)
                return {"success": fallback_ok, "changes": {}, "agent_name": agent.role_name, "fallback": True}

            # 在 worktree 路径下运行 Agent（spec 文件仍指向主工作区）
            worktree_proxy = SwarmRoleProxy(
                role_name=agent.role_name,
                assignment=agent.assignment,
                workspace_path=worktree_path,
                target_files=agent.target_files,
            )
            async with self._semaphore:
                os.environ["GSD_WORKER_MODE"] = "1"
                try:
                    success = await worktree_proxy.operate(
                        global_spec_path=os.path.join(self.workspace_path, "spec.md")
                    )
                finally:
                    os.environ.pop("GSD_WORKER_MODE", None)

            # 收集 worktree 变更的文件内容（不立即写入主工作区）
            changes: dict = {}
            if success:
                try:
                    changed = subprocess.run(
                        ["git", "diff", "--name-only", "HEAD"],
                        cwd=worktree_path, capture_output=True, text=True, timeout=5
                    ).stdout.strip().splitlines()
                    new_files = subprocess.run(
                        ["git", "ls-files", "--others", "--exclude-standard"],
                        cwd=worktree_path, capture_output=True, text=True, timeout=5
                    ).stdout.strip().splitlines()
                    for rel_path in (changed + new_files):
                        rel_path = rel_path.strip()
                        if not rel_path:
                            continue
                        src = os.path.join(worktree_path, rel_path)
                        if os.path.exists(src):
                            try:
                                with open(src, "r", encoding="utf-8", errors="ignore") as f:
                                    changes[rel_path] = f.read()
                            except Exception:
                                pass
                except Exception as _ce:
                    self.logger.warning(f"⚠️ [C-4] [{agent.role_name}] 收集变更失败: {_ce}")

            # 清理 worktree 和分支
            try:
                subprocess.run(
                    ["git", "worktree", "remove", "--force", worktree_path],
                    cwd=self.workspace_path, capture_output=True, timeout=10
                )
                subprocess.run(
                    ["git", "branch", "-D", branch_name],
                    cwd=self.workspace_path, capture_output=True, timeout=5
                )
            except Exception:
                pass

            return {"success": success, "changes": changes, "agent_name": agent.role_name, "fallback": False}

        # 分流：将 Agent 按角色分为「测试波」和「编码波」
        _TEST_KEYWORDS = {"test", "qa", "quality", "assurance", "unittest", "tdd"}
        wave_1_test = []  # 第一波：写测试的 Agent
        wave_2_build = []  # 第二波：写业务代码的 Agent

        for agent in agent_squad:
            name_lower = agent.role_name.lower().replace("_", "")
            if any(kw in name_lower for kw in _TEST_KEYWORDS):
                wave_1_test.append(agent)
            else:
                wave_2_build.append(agent)

        # 第一波：测试角色先行
        if wave_1_test:
            self.logger.info(f"🧪 [TDD 第一波] {len(wave_1_test)} 个测试角色先行出发...")
            await vib_bus.emit(event_type="status", data={"stage": "SWARM_WAVE1_TEST"},
                               message=f"🧪 TDD 第一波：{len(wave_1_test)} 个测试专家先行写弹药...")
            wave1_results = await self._run_partitioned_wave(wave_1_test, _guarded_operate_with_worktree)
            for i, res in enumerate(wave1_results):
                if isinstance(res, Exception) or (isinstance(res, dict) and not res.get("success")) or res is False:
                    self.logger.warning(f"⚠️ 测试角色 {wave_1_test[i].role_name} 未能产出测试代码: {res}")
            wave1_merge = self._apply_wave_changes(wave1_results)
            if wave1_merge.get("conflicts"):
                self.logger.error(f"🚨 [C-4] 测试波合并冲突: {wave1_merge['conflicts']}")
                return False

        # 第二波：编码角色并发上场
        self.logger.info(f"🚀 [TDD 第二波] {len(wave_2_build)} 个编码角色并发突击 (并发上限: {self.MAX_CONCURRENT_AGENTS})")
        await vib_bus.emit(event_type="status", data={"stage": "SWARM_WAVE2_BUILD"},
                           message=f"🚀 TDD 第二波：{len(wave_2_build)} 个编码角色在测试保护下并发写码！")
        results = await self._run_partitioned_wave(wave_2_build, _guarded_operate_with_worktree)

        # 4. 应用变更（行级冲突检测）并判断统归全局战果
        merge_result = self._apply_wave_changes(results)
        if merge_result.get("conflicts"):
            self.logger.error(f"🚨 [C-4] 编码波合并冲突: {merge_result['conflicts']}")
            return False
        failures = 0
        for i, res in enumerate(results):
            if isinstance(res, Exception) or (isinstance(res, dict) and not res.get("success")) or res is False:
                failures += 1
                agent_label = wave_2_build[i].role_name if i < len(wave_2_build) else "未知"
                self.logger.error(f"❌ 侧翼队列 {agent_label} 覆灭: {res}")

        if failures == 0:
            self.logger.info("🏆 所有侧翼全部安全打穿任务防线。合并检查完成。")
            await vib_bus.emit(event_type="status", data={"stage": "RECONCILE"}, message="聚合沙盒层... 全局集成验收机制 (Global Reconciler) 启动检测！")

            # 使用 Evaluator 进行全局粗扫
            global_evaluator = GsdEvaluator(workspace_path=self.workspace_path)
            # 运行项目级静态检查与测试套件。
            eval_res = await global_evaluator.run_evaluation()

            if eval_res.get("is_dead_end", False):
                self.logger.error("🚨 侧翼 Agent 组合后的代码存在集成故障！")
                await vib_bus.emit(event_type="status", data={"stage": "SWARM_FAILED"}, message="⚠️ 合并出现严重污染异常。")
                return False

            await vib_bus.emit(event_type="status", data={"stage": "SWARM_END"}, message="💯 全建制蜂群兵锋所向无敌！全局合并检验通过落地！")
            return True
        else:
            self.logger.critical(f"⚠️ 战役惨胜（或者惨败），有 {failures}/{len(agent_squad)} 支队伍阵亡，未完成分工目标。黑板上抛出了异常！")
            return False

    def _extract_candidate_files(self, text: str, limit: int = 12) -> List[str]:
        profile = ProjectProfile.detect(self.workspace_path)
        pattern = r'([\w./-]+\.(?:java|xml|yml|yaml|properties|py|ts|tsx|js|jsx|json|md|go|rs))'
        raw = re.findall(pattern, text or "")
        seen = set()
        out = []
        for item in raw:
            normalized = profile.normalize_path(item)
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            out.append(normalized)
            if len(out) >= limit:
                break
        return out

    async def _run_partitioned_wave(self, agents: List[SwarmRoleProxy], operate_func) -> list:
        batches = self.file_scheduler.partition(agents, lambda agent: agent.target_files)
        results = []
        for idx, batch in enumerate(batches, 1):
            self.logger.info(
                f"🧩 [FilePartition] wave batch {idx}/{len(batches)}: "
                f"{[agent.role_name for agent in batch]}"
            )
            batch_results = await asyncio.gather(
                *(operate_func(agent) for agent in batch),
                return_exceptions=True,
            )
            results.extend(batch_results)
        return results

    def _apply_wave_changes(self, results: list) -> dict:
        """[C-4 行级冲突检测] 将各 Worker 收集的变更合并写入主工作区。

        - 单一 Agent 修改的文件：直接写入
        - 多 Agent 都修改了同一文件：git merge-file -p 三方合并，写入结果（含冲突标记）
        返回 {applied, conflicts}；冲突文件不会把 conflict markers 写入主工作区。
        """
        # 聚合：rel_path → [(agent_name, content), ...]
        file_authors: dict = {}
        applied = 0
        conflicts = []

        for res in results:
            if isinstance(res, Exception) or not isinstance(res, dict):
                continue
            if res.get("fallback"):
                # fallback 模式下 Worker 已直接在主工作区运行，无需再次写入
                applied += 1
                continue
            if not res.get("success"):
                continue
            applied += 1
            for rel_path, content in res.get("changes", {}).items():
                if rel_path not in file_authors:
                    file_authors[rel_path] = []
                file_authors[rel_path].append((res["agent_name"], content))

        for rel_path, authors in file_authors.items():
            dst = os.path.join(self.workspace_path, rel_path)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if len(authors) == 1:
                try:
                    with open(dst, "w", encoding="utf-8") as f:
                        f.write(authors[0][1])
                    self.logger.debug(f"[C-4 Merge] {rel_path} ← {authors[0][0]}")
                except Exception as e:
                    self.logger.error(f"❌ [C-4] 写入失败 {rel_path}: {e}")
            else:
                if not self._three_way_merge_file(rel_path, dst, authors):
                    conflicts.append(rel_path)

        return {"applied": applied, "conflicts": conflicts}

    def _three_way_merge_file(self, rel_path: str, dst: str, agent_changes: list):
        """[C-4 行级冲突检测] 对多个 Agent 都修改了的文件执行 git merge-file 三方合并。

        agent_changes: [(agent_name, content), ...]
        base 为当前主工作区文件内容（合并前的共同祖先）。
        冲突时写入 .gsd/conflicts artifact，主工作区不落 conflict markers。
        """
        import tempfile

        agent_names = [a[0] for a in agent_changes]
        self.logger.warning(
            f"⚠️ [C-4 行级冲突] {rel_path} 被 {len(agent_changes)} 个 Agent 同时修改: "
            f"{agent_names} — 执行三方合并..."
        )

        # 读取当前主工作区文件作为三方合并的 base（共同祖先）
        base_content = ""
        if os.path.exists(dst):
            try:
                with open(dst, "r", encoding="utf-8", errors="ignore") as f:
                    base_content = f.read()
            except Exception:
                pass

        # 从第一个作者版本开始，依次与其他作者做三方合并
        merged = agent_changes[0][1]
        base_path = ours_path = theirs_path = None

        had_conflict = False
        for agent_name, content in agent_changes[1:]:
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w", suffix=".txt", delete=False, encoding="utf-8"
                ) as fb:
                    fb.write(base_content)
                    base_path = fb.name
                with tempfile.NamedTemporaryFile(
                    mode="w", suffix=".txt", delete=False, encoding="utf-8"
                ) as fo:
                    fo.write(merged)
                    ours_path = fo.name
                with tempfile.NamedTemporaryFile(
                    mode="w", suffix=".txt", delete=False, encoding="utf-8"
                ) as ft:
                    ft.write(content)
                    theirs_path = ft.name

                result = subprocess.run(
                    ["git", "merge-file", "-p", "--diff3",
                     ours_path, base_path, theirs_path],
                    capture_output=True, text=True, timeout=10
                )
                # returncode: 0 = clean, 1 = conflicts present, >1 = error
                if result.returncode <= 1:
                    merged = result.stdout
                    if result.returncode == 1:
                        had_conflict = True
                        self.logger.warning(
                            f"⚠️ [C-4 冲突标记] {rel_path} ← {agent_name} 存在冲突，已注入 <<<<<<< 标记"
                        )
                else:
                    self.logger.warning(
                        f"⚠️ [C-4] git merge-file 出错 (rc={result.returncode})，保留先前版本"
                    )
            except Exception as e:
                self.logger.warning(f"⚠️ [C-4] 三方合并异常 ({rel_path} ← {agent_name}): {e}")
            finally:
                for p in [base_path, ours_path, theirs_path]:
                    if p:
                        try:
                            os.unlink(p)
                        except Exception:
                            pass
                base_path = ours_path = theirs_path = None

        if had_conflict or self._has_conflict_markers(merged):
            conflict_path = self._write_conflict_artifact(rel_path, merged, agent_names)
            self.logger.error(
                f"🚨 [C-4] {rel_path} 合并存在冲突，已写入 artifact: {conflict_path}；主工作区保持不变"
            )
            return False

        try:
            with open(dst, "w", encoding="utf-8") as f:
                f.write(merged)
            self.logger.info(
                f"✅ [C-4 Merge] {rel_path} 三方合并写入完成（{len(agent_names)} 个 Agent）"
            )
            return True
        except Exception as e:
            self.logger.error(f"❌ [C-4] 写入合并结果失败 {rel_path}: {e}")
            return False

    @staticmethod
    def _has_conflict_markers(content: str) -> bool:
        return any(marker in (content or "") for marker in ("<<<<<<<", "=======", ">>>>>>>"))

    def _write_conflict_artifact(self, rel_path: str, merged: str, agent_names: list) -> str:
        safe_name = rel_path.replace("/", "__").replace("\\", "__")
        conflict_dir = os.path.join(self.workspace_path, ".gsd", "conflicts")
        os.makedirs(conflict_dir, exist_ok=True)
        artifact = os.path.join(conflict_dir, f"{safe_name}.conflict")
        header = (
            f"# GSD Swarm merge conflict\n"
            f"# file: {rel_path}\n"
            f"# agents: {', '.join(agent_names)}\n\n"
        )
        with open(artifact, "w", encoding="utf-8") as f:
            f.write(header + merged)
        return artifact
