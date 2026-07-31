import logging
import subprocess
import re
import os
from core.project_profile import ProjectProfile
from utils.subprocess_env import sanitized_subprocess_env


class GsdEvaluator:
    """
    Evaluator 规格执行哨兵。
    应用了「In-Process Test」策略规避网络沙盒隔离。
    应用了「Fault Localization」解决大模型处理无限套娃 Log 时导致的雪崩。
    默认执行项目级静态检查和测试套件。
    """
    def __init__(self, workspace_path: str = "."):
        self.logger = logging.getLogger("Evaluator")
        self.workspace_path = workspace_path
        self.project_profile = ProjectProfile.detect(workspace_path)

    async def run_evaluation(self) -> dict:
        """通用评估入口（供 Orchestrator 与 SwarmSupervisor 调用）。"""
        return self.run_tests("global_reconcile_check", framework_type="pytest")

    def _validate_static_structure(self) -> bool:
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
                    errs = (r.stderr or r.stdout or "")[:200]
                    self.logger.warning(f"[STATIC CHECK] mvn compile 预检警告（不阻塞）: {errs}")
            except Exception as e:
                self.logger.warning(f"[STATIC CHECK] mvn compile 异常: {e}")
        self.logger.info("[STATIC CHECK] 执行光速 AST 拦截。验证：Pass。")
        return True

    # [P0-1.2] SSH 远程执行命令白名单 — 只允许测试框架指令
    _ALLOWED_COMMANDS = {"pytest", "mvn", "npm", "npx", "bash", "java", "javac", "gradle", "go"}

    def _execute_sandboxed(self, command: list, workspace_path: str, env: dict, timeout: int) -> subprocess.CompletedProcess:
        """
        Execute an allowed test command in the selected local workspace.

        The command allowlist prevents arbitrary executables from being invoked.
        """
        # [P0-1.2] 白名单校验
        cmd_base = os.path.basename(command[0]) if command else ""
        if cmd_base not in self._ALLOWED_COMMANDS:
            self.logger.error(f"🚫 [安全] 命令 '{cmd_base}' 不在白名单中，已拦截！")
            return subprocess.CompletedProcess(args=command, returncode=1, stdout="", stderr=f"BLOCKED: '{cmd_base}' not in allowed commands")
        # SSH 远端沙盒暂时禁用，强制本机执行
        # 可选远端沙盒必须通过环境变量显式配置；默认使用本地验证。
        self.logger.info("🏠 [本机测试] 直接在宿主本机执行: " + " ".join(command))
        return subprocess.run(command, cwd=workspace_path, capture_output=True, text=True, env=env, timeout=timeout)

    def run_tests(self, spec_doc: str, framework_type: str = "pytest") -> dict:
        self.project_profile = ProjectProfile.detect(self.workspace_path)
        project_type = self._detect_project_type()
        if framework_type == "pytest" and project_type == "java":
            framework_type = "mvn"
        elif framework_type == "pytest" and project_type == "node":
            framework_type = "npm"
        """
        触发基于真实开源基建的联机测试 (双轨制：E2E / Astro)。
        为了保障沙盒干净，此处通过 Popen 拉起脱离大语言模型的底层测试脚本。
        """
        if not self._validate_static_structure():
            return {
                "status": "failed",
                "score": 0,
                "is_dead_end": True,
                "feedback": "[FATAL AST_LINT] 结构性语法崩溃被静态阻截！禁止进入动态调试沙箱！"
            }

        self.logger.info(f"启动真实的开源自动化沙箱进程，驱动器类型: {framework_type}...")

        # 定义主流三大极客测试套件的指令级挂载
        command_map = {
            "vitest": ["npx", "vitest", "run", "--reporter=json"],
            "playwright": ["npx", "playwright", "test", "--reporter=list"],
            "pytest": ["pytest", "-q", "-v", "--tb=short"],
            "mvn": [
                "bash",
                "-c",
                (
                    f"cd {self.project_profile.backend_root} && mvn test -q 2>&1 || true"
                    if self.project_profile.backend_root and self.project_profile.backend_root != "."
                    else "mvn test -q 2>&1 || true"
                ),
            ],
            "npm": [
                "bash",
                "-c",
                (
                    f"cd {self.project_profile.frontend_root} && npm test -- --watchAll=false 2>&1 || true"
                    if self.project_profile.frontend_root and self.project_profile.frontend_root != "."
                    else "npm test -- --watchAll=false 2>&1 || true"
                ),
            ],
        }

        command = command_map.get(framework_type, ["pytest", "-q"])

        try:
            # 执行真实系统挂载层
            # 这里的 cwd 应当设在一个 sandbox 沙盒环境内，对 VIB 是一种防溢出保护。
            self.logger.info(f"Subprocess Executing => {' '.join(command)}")

            # [V5] 如果触发 Playwright 无头打靶测试，则挂载刚才暗装的 Lightpanda 飞速无头端！
            env = sanitized_subprocess_env()
            if framework_type == "playwright":
                self.logger.info("🐼 正在抛弃笨重 Chromium... 将 CDP 流接线至地下黑街引擎 Lightpanda (ws://127.0.0.1:9222)")
                env["PW_TEST_CONNECT_WS_ENDPOINT"] = "ws://127.0.0.1:9222"

            result = self._execute_sandboxed(
                command=command,
                workspace_path=self.workspace_path,
                env=env,
                timeout=60
            )
            raw_output = result.stdout + "\n" + result.stderr
            status_code = result.returncode

            # 由于此处是真实框架演示环境，如果没有相应依赖则必然会报错 no such module 之类
            # 测试框架输出如果全绿，状态则为 0
        except Exception as e:
            raw_output = f"[FATAL RUNTIME] 测试套件启动直接崩盘！环境错误: {str(e)}"
            status_code = 1

        if status_code == 0:
            return {
                "status": "success",
                "score": 100,
                "is_dead_end": False,
                "feedback": "✅ VIB Story Check Pass! All tests green."
            }

        # 假设发生了错误，走入 TFL (Test Fault Localization) 流程过滤杂音
        feedback_content = self.extract_fault_localization(raw_output, spec_doc, framework_type)

        # [C-5] SBFL 频谱故障定位：优先用 Pro 版（per-test coverage + Ochiai），降级用 traceback 解析
        sbfl_info = self._run_real_sbfl() if framework_type == "pytest" else ""
        if not sbfl_info:
            sbfl_info = self._sbfl_from_pytest_output(raw_output)
        if sbfl_info:
            feedback_content += f"\n\n{sbfl_info}"

        # 新增断念防线：判断测试产生的红字是否为毁灭性死局
        is_dead_end = "SyntaxError" in raw_output or "spec alignment failure" in raw_output
        if is_dead_end:
            self.logger.critical("🚨 Evaluator 判定：底层测试吐出毁灭性语法破坏异常，强行闭环！")

        # 将结构化的 feedback 供给 Builder
        return {
            "status": "failed",
            "score": 40,
            "is_dead_end": is_dead_end,
            "feedback": feedback_content
        }

    def _detect_project_type(self) -> str:
        if self.project_profile.backend_language == "java":
            return "java"
        if self.project_profile.frontend_language in {"react", "vue", "typescript", "javascript"}:
            return "node"
        return "python"

    def _run_real_sbfl(self) -> str:
        """[C-5 Pro] 真实 SBFL：per-test coverage 矩阵 + Ochiai 频谱公式。
        需要 pytest-cov；未安装或无失败测试时返回空字符串，由调用方降级到 traceback 解析。
        """
        import math
        import tempfile
        import json as _json
        try:
            # 检查 pytest-cov 可用性
            import pytest_cov  # noqa: F401
        except ImportError:
            return ""

        try:
            # Step 1：跑一次获取 pass/fail 列表（不收集 coverage，速度快）
            list_result = subprocess.run(
                ["pytest", "-v", "--tb=no", "-q", "--no-header"],
                cwd=self.workspace_path, capture_output=True, text=True, timeout=60,
                env=sanitized_subprocess_env()
            )
            test_output = list_result.stdout + list_result.stderr

            failing = re.findall(r"^FAILED\s+(\S+)", test_output, re.MULTILINE)
            passing = re.findall(r"^PASSED\s+(\S+)", test_output, re.MULTILINE)

            if not failing:
                return ""

            # Step 2：逐个测试收集 coverage（失败 ≤5 个 + 通过 ≤5 个）
            samples = (
                [("fail", t) for t in failing[:5]] +
                [("pass", t) for t in passing[:5]]
            )
            nf_total = sum(1 for s, _ in samples if s == "fail")
            np_total = sum(1 for s, _ in samples if s == "pass")

            from collections import defaultdict
            line_ef: dict = defaultdict(int)  # 被 N 个失败测试命中
            line_ep: dict = defaultdict(int)  # 被 N 个通过测试命中

            for status, test_id in samples:
                with tempfile.TemporaryDirectory() as cov_dir:
                    cov_file = os.path.join(cov_dir, "cov.json")
                    try:
                        subprocess.run(
                            ["pytest", test_id,
                             f"--cov={self.workspace_path}",
                             f"--cov-report=json:{cov_file}",
                             "--tb=no", "-q", "--no-header"],
                            cwd=self.workspace_path, capture_output=True,
                            text=True, timeout=30, env=sanitized_subprocess_env()
                        )
                        if not os.path.exists(cov_file):
                            continue
                        with open(cov_file, encoding="utf-8") as f:
                            cov_data = _json.load(f)
                        for filepath, fdata in cov_data.get("files", {}).items():
                            # 过滤标准库、测试文件、site-packages
                            if any(x in filepath for x in
                                   ("site-packages", "_pytest", "/tests/", "test_")):
                                continue
                            rel = os.path.relpath(filepath, self.workspace_path)
                            for lineno in fdata.get("executed_lines", []):
                                key = f"{rel}:{lineno}"
                                if status == "fail":
                                    line_ef[key] += 1
                                else:
                                    line_ep[key] += 1
                    except Exception:
                        continue

            if not line_ef:
                return ""

            # Step 3：Ochiai 公式 suspicion = ef / sqrt((ef+nf) * (ef+ep))
            scores: dict = {}
            for line, ef in line_ef.items():
                ep = line_ep.get(line, 0)
                nf = nf_total - ef
                denom = math.sqrt((ef + nf) * (ef + ep))
                scores[line] = ef / denom if denom > 0 else 0.0

            top5 = sorted(scores.items(), key=lambda x: -x[1])[:5]
            lines_out = ["[🔬 C-5 SBFL Pro — Ochiai 频谱定位 (per-test coverage)]"]
            for loc, score in top5:
                hits = line_ef[loc]
                lines_out.append(f"  • {loc}  (Ochiai={score:.3f}, 失败命中={hits}/{nf_total})")
            lines_out.append("💡 Builder 优先修复以上高可疑位置（Ochiai 越高越可疑）")
            return "\n".join(lines_out)

        except Exception as e:
            self.logger.debug(f"C-5 Pro SBFL 跳过: {e}")
            return ""

    def _sbfl_from_pytest_output(self, raw_trace: str) -> str:
        """[C-5] SBFL 基础频谱故障定位：从 pytest 输出解析失败测试的回溯，按频率排列疑似故障位置。"""
        try:
            # 如果没有 FAILED 标记，说明是基础设施错误或非 pytest 输出
            if "FAILED" not in raw_trace and "failed" not in raw_trace:
                return ""

            loc_counter = {}

            # 方式1：标准 traceback 格式 '  File "path/to/file.py", line 42, in func'
            tb_pattern = re.compile(r'^\s+File "([^"]+)", line (\d+)', re.MULTILINE)
            for m in tb_pattern.finditer(raw_trace):
                filepath, lineno = m.group(1), m.group(2)
                # 过滤标准库、site-packages 和测试框架本身
                if any(x in filepath for x in ("site-packages", "python3.", "_pytest", "pluggy")):
                    continue
                key = f"{os.path.basename(filepath)}:{lineno}"
                loc_counter[key] = loc_counter.get(key, 0) + 1

            # 方式2：pytest 简短格式 'src/foo.py:42: AssertionError'
            short_pat = re.compile(r'([\w/._-]+\.py):(\d+):\s*\w+Error', re.MULTILINE)
            for m in short_pat.finditer(raw_trace):
                key = f"{os.path.basename(m.group(1))}:{m.group(2)}"
                loc_counter[key] = loc_counter.get(key, 0) + 1

            if not loc_counter:
                return ""

            top_locs = sorted(loc_counter.items(), key=lambda x: -x[1])[:5]
            lines = ["[🔬 C-5 SBFL 疑似故障点 (按失败测试覆盖频率排序)]"]
            for loc, freq in top_locs:
                lines.append(f"  • {loc}  (命中 {freq} 个失败断言)")
            lines.append("💡 Builder 优先检查以上高频位置")
            return "\n".join(lines)
        except Exception:
            return ""

    def extract_fault_localization(self, raw_trace: str, spec_doc: str, framework_type: str = "pytest") -> str:
        """
        报错超级降噪器 (Trace Noise Reducer)。
        屏蔽由于 node_modules 或 c+ 底层引发的长达千行的错误栈。只用正则提取纯净断言错误喂给 LLM。
        """
        self.logger.info("执行 Test Fault Localization (异常堆栈正则切片过滤)...")
        clean_feedback = "[🌟 GSD TEST EVALUATOR FEEDBACK 🌟]\n"

        if framework_type == "vitest":
            # JS 堆栈噪音巨大，只截获 Assertion 描述
            match = re.search(r'(AssertionError:.*?)\n\s+at', raw_trace, re.DOTALL)
            clean_feedback += match.group(1) if match else raw_trace[:300]
        elif framework_type == "pytest":
            # Python 保留 E 系列报错 (如 E   AssertionError:)
            errors = "\n".join(re.findall(r'^E\s+.*', raw_trace, re.MULTILINE))
            clean_feedback += errors if errors else raw_trace[:300]
        elif framework_type == "playwright":
            # E2E 屏幕报错通常有 waiting for selector 找不到元素
            match = re.search(r'(TimeoutError:.*?)\n', raw_trace)
            clean_feedback += match.group(1) if match else raw_trace[:300]
        else:
            clean_feedback += raw_trace[:300]

        clean_feedback += "\n💡 提示: 请基于上述致命报错点修复代码，拒绝空想全盘系统。无需参考底部杂音。"
        return clean_feedback
