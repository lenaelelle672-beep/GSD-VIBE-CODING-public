"""
VIB Coding Harness — Localizer Agent (L-1)

受 Agentless (OpenAutoCoder) 的分层定位思想启发，本实现采用独立的正则扫描 Pipeline：
  阶段 1: 文件级定位 — 从整个仓库中筛选出最可能需要修改的文件
  阶段 2: 函数级定位 — 在候选文件中锁定具体的类/函数
  阶段 3: 行号级定位 — 精确到需要修改的代码行范围

核心理念：不要把整个仓库丢给 Builder。
精准定位后，只将"手术台上的器官"送去 Builder，极大地节省 Token 并提升修改准确率。
"""

import os
import re
import logging
from typing import List, Dict, Optional
from core.project_profile import ProjectProfile


class GsdLocalizer:
    """
    精准代码定位器 (Fault/Feature Localizer)。
    接收 spec.md 中的需求描述，输出精确的代码位置清单 localization.md。
    """

    def __init__(self, workspace_path: str):
        self.workspace_path = workspace_path
        self.logger = logging.getLogger("Localizer")
        self.project_profile = ProjectProfile.detect(workspace_path)

        # 支持的源码文件后缀（可扩展）
        self.SOURCE_EXTENSIONS = {
            ".py", ".js", ".ts", ".tsx", ".jsx",
            ".java", ".go", ".rs", ".rb", ".css", ".html"
        }

        # 文件级排除名单（噪音目录）
        self.EXCLUDE_DIRS = {
            "node_modules", ".git", "__pycache__", ".venv",
            "venv", "dist", "build", ".next", ".cache",
            "vendor", ".tox", "eggs", "*.egg-info", "coverage",
            ".gsd", "target", ".idea", ".pytest_cache", "playwright-report",
        }

        self.EXCLUDE_FILE_PATTERNS = (
            "/coverage/", "coverage/", ".min.js", ".bundle.js",
            "generated_specs/", "manifest.jsonl",
        )

    # ──────────────────────────────────────────────
    # 阶段 1: 文件级定位 (File-Level Localization)
    # ──────────────────────────────────────────────
    def scan_workspace_files(self) -> List[Dict[str, str]]:
        """
        遍历工作区，收集所有源码文件的路径与首行摘要（docstring / class 声明）。
        返回 [{path, summary, size_lines}] 的清单。
        """
        file_inventory = []
        for root, dirs, files in os.walk(self.workspace_path):
            # 过滤噪音目录
            dirs[:] = [d for d in dirs if d not in self.EXCLUDE_DIRS]

            for fname in files:
                ext = os.path.splitext(fname)[1]
                if ext not in self.SOURCE_EXTENSIONS:
                    continue

                full_path = os.path.join(root, fname)
                rel_path = os.path.relpath(full_path, self.workspace_path)
                rel_norm = rel_path.replace(os.sep, "/")

                if self._is_excluded_file(rel_norm):
                    continue

                source_roots = getattr(self.project_profile, "source_roots", []) or []
                if (
                    source_roots
                    and not self._is_under_source_roots(rel_norm, source_roots)
                    and not self._is_top_level_source_file(rel_norm)
                ):
                    continue

                try:
                    with open(full_path, "r", encoding="utf-8", errors="ignore") as f:
                        lines = f.readlines()
                        # 摘取前 5 行作为文件级摘要
                        summary = "".join(lines[:5]).strip()
                        file_inventory.append({
                            "path": rel_path,
                            "summary": summary[:200],  # 截断防溢出
                            "size_lines": len(lines)
                        })
                except Exception:
                    continue

        self.logger.info(f"[文件扫描] 工作区共发现 {len(file_inventory)} 个源码文件。")
        return file_inventory

    def _is_excluded_file(self, rel_path: str) -> bool:
        lowered = rel_path.lower()
        return any(pattern in lowered for pattern in self.EXCLUDE_FILE_PATTERNS)

    def _is_under_source_roots(self, rel_path: str, source_roots: List[str]) -> bool:
        for root in source_roots:
            root_norm = root.replace(os.sep, "/").rstrip("/")
            if root_norm in {"", "."}:
                return True
            if rel_path == root_norm or rel_path.startswith(root_norm + "/"):
                return True
        return False

    def _is_top_level_source_file(self, rel_path: str) -> bool:
        if "/" in rel_path:
            return False
        return os.path.splitext(rel_path)[1] in self.SOURCE_EXTENSIONS

    def filter_candidate_files(self, file_inventory: List[Dict], spec_keywords: List[str]) -> List[Dict]:
        """
        阶段 1 核心：基于 spec 中提取的关键词，过滤出最可能需要修改的候选文件。
        使用简单的关键词匹配（未来可替换为向量语义搜索 M-2）。
        """
        candidates = []
        for file_info in file_inventory:
            score = 0
            content_lower = (file_info["path"] + " " + file_info["summary"]).lower()
            for kw in spec_keywords:
                if kw.lower() in content_lower:
                    score += 1
            if score > 0:
                file_info["relevance_score"] = score
                candidates.append(file_info)

        # 按相关度降序排列
        candidates.sort(key=lambda x: x["relevance_score"], reverse=True)
        top_candidates = candidates[:10]  # 最多取前 10 个
        self.logger.info(f"[文件级定位] 从 {len(file_inventory)} 个文件中筛选出 {len(top_candidates)} 个候选。")
        return top_candidates

    # ──────────────────────────────────────────────
    # 阶段 2: 函数级定位 (Function-Level Localization)
    # ──────────────────────────────────────────────
    def extract_symbols(self, file_path: str) -> List[Dict[str, str]]:
        """
        从单个源文件中提取所有的类和函数声明。
        使用正则表达式作为简版解析器（未来替换为 Tree-sitter L-3）。
        """
        symbols = []
        abs_path = os.path.join(self.workspace_path, file_path)

        try:
            with open(abs_path, "r", encoding="utf-8", errors="ignore") as f:
                lines = f.readlines()
        except Exception:
            return symbols

        for i, line in enumerate(lines, start=1):
            # Python: class / def
            match = re.match(r'^(\s*)(class|def)\s+(\w+)', line)
            if match:
                indent = len(match.group(1))
                kind = match.group(2)
                name = match.group(3)
                symbols.append({
                    "file": file_path,
                    "line": i,
                    "kind": kind,
                    "name": name,
                    "indent": indent
                })
                continue

            # JS/TS: function / const ... = / export
            match = re.match(r'^\s*(export\s+)?(async\s+)?function\s+(\w+)', line)
            if match:
                symbols.append({
                    "file": file_path,
                    "line": i,
                    "kind": "function",
                    "name": match.group(3),
                    "indent": 0
                })
                continue

            match = re.match(r'^\s*(export\s+)?(const|let|var)\s+(\w+)\s*=\s*(async\s+)?\(', line)
            if match:
                symbols.append({
                    "file": file_path,
                    "line": i,
                    "kind": "arrow_fn",
                    "name": match.group(3),
                    "indent": 0
                })

            # Java: class / interface / enum / record
            match = re.match(r'^\s*(?:public\s+)?(class|interface|enum|record)\s+(\w+)', line)
            if match:
                symbols.append({
                    "file": file_path,
                    "line": i,
                    "kind": match.group(1),
                    "name": match.group(2),
                    "indent": 0
                })
                continue

            # Java: method signature (avoid matching control flow keywords)
            match = re.match(
                r'^\s*(?:public|protected|private)?\s*(?:static\s+)?(?:final\s+)?[\w<>,\[\]\.?\s]+\s+(\w+)\s*\([^;{}]*\)\s*(?:throws\s+[\w.,\s]+)?\s*\{?\s*$',
                line
            )
            if match:
                method_name = match.group(1)
                if method_name not in {"if", "for", "while", "switch", "catch", "return", "new"}:
                    symbols.append({
                        "file": file_path,
                        "line": i,
                        "kind": "method",
                        "name": method_name,
                        "indent": 0
                    })

        return symbols

    def locate_functions(self, candidates: List[Dict], spec_keywords: List[str]) -> List[Dict]:
        """
        阶段 2 核心：在候选文件中提取所有函数/类符号，并以关键词匹配找到最相关的。
        """
        all_symbols = []
        for file_info in candidates:
            symbols = self.extract_symbols(file_info["path"])
            for sym in symbols:
                # 简单关键词匹配打分
                sym_score = sum(1 for kw in spec_keywords if kw.lower() in sym["name"].lower())
                sym["relevance_score"] = sym_score
                all_symbols.append(sym)

        # 排序：先按相关度，再按文件名
        all_symbols.sort(key=lambda x: (-x["relevance_score"], x["file"]))
        top_symbols = [s for s in all_symbols if s["relevance_score"] > 0][:15]

        self.logger.info(f"[函数级定位] 共发现 {len(all_symbols)} 个符号，其中 {len(top_symbols)} 个与 spec 高度相关。")
        return top_symbols

    # ──────────────────────────────────────────────
    # 阶段 3: 行号级定位 (Line-Level Localization)
    # ──────────────────────────────────────────────
    def extract_code_snippet(self, file_path: str, start_line: int, context_lines: int = 30) -> str:
        """
        从文件中提取指定行号周围的代码片段，供 Builder 做精准手术。
        """
        abs_path = os.path.join(self.workspace_path, file_path)
        try:
            with open(abs_path, "r", encoding="utf-8", errors="ignore") as f:
                lines = f.readlines()
        except Exception:
            return ""

        begin = max(0, start_line - 5)
        end = min(len(lines), start_line + context_lines)
        snippet_lines = []
        for i in range(begin, end):
            snippet_lines.append(f"{i + 1}: {lines[i].rstrip()}")

        return "\n".join(snippet_lines)

    # ──────────────────────────────────────────────
    # 主入口：运行完整的三阶段定位 Pipeline
    # ──────────────────────────────────────────────
    def run_localization(self, spec_text: str) -> str:
        """
        执行三阶段分层定位流程。
        输入：spec.md 的文本内容
        输出：localization.md 的文本内容（供 Builder 消费）
        """
        self.logger.info("=" * 60)
        self.logger.info("🔎 Localizer Pipeline 启动 — 三阶段分层定位")
        self.logger.info("=" * 60)

        # 从 spec 中提取关键词（简版：按空格分词 + 去停用词）
        stop_words = {"的", "了", "是", "在", "和", "与", "或", "a", "the", "is", "to", "and", "of", "for", "in"}
        raw_words = re.findall(r'\b\w{3,}\b', spec_text)
        spec_keywords = list(set(w for w in raw_words if w.lower() not in stop_words))[:20]
        self.logger.info(f"[关键词提取] 从 spec 中提取了 {len(spec_keywords)} 个关键词: {spec_keywords[:8]}...")

        # 阶段 1: 文件级定位
        file_inventory = self.scan_workspace_files()
        candidates = self.filter_candidate_files(file_inventory, spec_keywords)

        if not candidates:
            self.logger.warning("⚠️ 未找到任何候选文件！将返回全量文件清单。")
            candidates = file_inventory[:5]

        # 阶段 2: 函数级定位
        relevant_symbols = self.locate_functions(candidates, spec_keywords)

        # 阶段 3: 行号级定位 + 生成 localization.md
        localization_doc = "# 📍 Localization Report (自动生成)\n\n"
        localization_doc += "## 候选修改文件\n\n"
        for c in candidates[:5]:
            localization_doc += f"- `{c['path']}` (相关度: {c.get('relevance_score', 0)}, {c['size_lines']} 行)\n"

        localization_doc += "\n## 精准定位的函数/类\n\n"
        if relevant_symbols:
            for sym in relevant_symbols[:10]:
                localization_doc += f"### `{sym['file']}` → `{sym['kind']} {sym['name']}` (L{sym['line']})\n"
                snippet = self.extract_code_snippet(sym["file"], sym["line"], context_lines=20)
                if snippet:
                    localization_doc += f"```\n{snippet}\n```\n\n"
        else:
            localization_doc += "_未找到与 spec 匹配的具体函数。Builder 应自行扫描候选文件。_\n"

        localization_doc += "\n## 定位策略说明\n"
        localization_doc += "本报告由项目内置的三阶段分层定位 Pipeline 生成。\n"
        localization_doc += "Builder 应**仅关注以上列出的文件和函数**，禁止全仓库扫描浪费 Token。\n"

        self.logger.info(f"✅ Localization Pipeline 完成。输出了 {len(candidates)} 个候选文件，{len(relevant_symbols)} 个精准符号。")
        return localization_doc


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s:%(name)s:%(message)s")
    localizer = GsdLocalizer(workspace_path="./src")
    result = localizer.run_localization("重构 evaluator 的测试沙盒机制，增加 Docker 隔离层")
    print(result)
