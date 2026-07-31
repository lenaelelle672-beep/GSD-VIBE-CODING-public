"""
VIB Coding Harness — Repository Map Memory (M-1 升级版)

借鉴 Aider 的 repomap + Moatless Tools 的精准代码上下文检索。
使用正则表达式进行符号提取（Tree-sitter 备选，需额外安装 tree-sitter 包）。

核心能力：
  1. 动态扫描整个工作区，生成轻量正则符号图
  2. 为 Planner/Builder 提供"项目骨架全貌"，防止 Agent 迷路
  3. 支持局部子图查询（只看特定模块的结构）
"""

import os
import re
import logging
from typing import List, Dict, Optional


class RepositoryMapMemory:
    """
    真实的仓库地图引擎 (Repository Map Memory)。
    动态扫描工作区源码，生成类似 Aider repomap 的轻量正则符号图。
    """

    def __init__(self, workspace_path: str = "."):
        self.workspace_path = workspace_path
        self.logger = logging.getLogger("RepoMap")
        self._cache: Dict[str, List[Dict]] = {}

        self.SOURCE_EXTENSIONS = {".py", ".js", ".ts", ".tsx", ".jsx", ".java"}
        self.EXCLUDE_DIRS = {
            "node_modules", ".git", "__pycache__", ".venv",
            "venv", "dist", "build", ".next", ".cache"
        }

    def _extract_symbols_from_file(self, file_path: str) -> List[Dict]:
        """从单个文件中提取所有类名、函数名、方法名。"""
        symbols = []
        try:
            with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
                lines = f.readlines()
        except Exception:
            return symbols

        for i, line in enumerate(lines, start=1):
            # Python: class / def
            match = re.match(r'^(\s*)(class|def)\s+(\w+)', line)
            if match:
                symbols.append({
                    "line": i,
                    "kind": match.group(2),
                    "name": match.group(3),
                    "indent": len(match.group(1))
                })
                continue

            # JS/TS: function / export function / const = =>
            match = re.match(r'^\s*(export\s+)?(async\s+)?function\s+(\w+)', line)
            if match:
                symbols.append({
                    "line": i, "kind": "function", "name": match.group(3), "indent": 0
                })
                continue

            match = re.match(r'^\s*(export\s+)?(const|let)\s+(\w+)\s*=\s*(async\s+)?\(', line)
            if match:
                symbols.append({
                    "line": i, "kind": "arrow_fn", "name": match.group(3), "indent": 0
                })

            # Java: class / interface / enum / record
            match = re.match(
                r'^\s*(?:(?:public|private|protected|abstract|final|static|sealed|non-sealed)\s+)*'
                r'(class|interface|enum|record)\s+(\w+)',
                line,
            )
            if match:
                symbols.append({
                    "line": i,
                    "kind": match.group(1),
                    "name": match.group(2),
                    "indent": len(line) - len(line.lstrip()),
                })
                continue

            # Java methods, including constructors and annotated/controller methods.
            match = re.match(
                r'^\s*(?:public|private|protected|static|final|abstract|synchronized|native|default\s+)*'
                r'(?:[\w<>\[\],.?]+\s+)+(\w+)\s*\([^;]*\)\s*(?:throws\s+[\w.,\s]+)?\{?\s*$',
                line,
            )
            if match and not line.strip().startswith(("if", "for", "while", "switch", "catch")):
                symbols.append({
                    "line": i,
                    "kind": "method",
                    "name": match.group(1),
                    "indent": len(line) - len(line.lstrip()),
                })

        return symbols

    def generate_ast_map(self) -> str:
        """
        遍历整个工作区，生成轻量正则符号图。
        输出格式类似 Aider 的 repomap：
          src/core/orchestrator.py:
             class GsdOrchestrator:
                def execute_task(self, prompt)
                def _rollback_state(self)
        """
        self.logger.info(f"🔍 开始扫描工作区 '{self.workspace_path}' 生成 Regex Symbol Map...")
        ast_lines = ["[REGEX SYMBOL MAP — 动态生成]\n"]
        file_count = 0
        symbol_count = 0

        for root, dirs, files in os.walk(self.workspace_path):
            dirs[:] = [d for d in dirs if d not in self.EXCLUDE_DIRS]

            for fname in sorted(files):
                ext = os.path.splitext(fname)[1]
                if ext not in self.SOURCE_EXTENSIONS:
                    continue

                full_path = os.path.join(root, fname)
                rel_path = os.path.relpath(full_path, self.workspace_path)
                symbols = self._extract_symbols_from_file(full_path)

                if symbols:
                    file_count += 1
                    ast_lines.append(f"{rel_path}:")
                    for sym in symbols:
                        prefix = "   " * (1 + sym["indent"] // 4)
                        ast_lines.append(f"{prefix}{sym['kind']} {sym['name']} (L{sym['line']})")
                        symbol_count += 1
                    ast_lines.append("")

                    # 缓存用于子图查询
                    self._cache[rel_path] = symbols

        self.logger.info(f"✅ Regex Symbol Map 生成完毕：{file_count} 个文件，{symbol_count} 个符号。")
        return "\n".join(ast_lines)

    def query_subgraph(self, target_node: str, depth: int = 2) -> str:
        """
        查询与 target_node 相关的局部符号图。
        如果缓存为空，先运行一次全量扫描。
        """
        if not self._cache:
            self.generate_ast_map()

        # 在缓存中查找包含 target_node 关键词的文件
        matching_files = []
        for file_path, symbols in self._cache.items():
            if target_node.lower() in file_path.lower():
                matching_files.append((file_path, symbols))
                continue
            for sym in symbols:
                if target_node.lower() in sym["name"].lower():
                    matching_files.append((file_path, symbols))
                    break

        if not matching_files:
            self.logger.info(f"[子图查询] 未找到与 '{target_node}' 匹配的符号，返回全量 Map。")
            return self.generate_ast_map()

        subgraph_lines = [f"[REGEX SYMBOL SUBGRAPH — 查询: '{target_node}']\n"]
        for file_path, symbols in matching_files[:depth * 3]:
            subgraph_lines.append(f"{file_path}:")
            for sym in symbols:
                prefix = "   " * (1 + sym["indent"] // 4)
                subgraph_lines.append(f"{prefix}{sym['kind']} {sym['name']} (L{sym['line']})")
            subgraph_lines.append("")

        return "\n".join(subgraph_lines)

    def get_file_symbols(self, file_path: str) -> List[Dict]:
        """获取指定文件的所有符号列表。"""
        if file_path in self._cache:
            return self._cache[file_path]
        abs_path = os.path.join(self.workspace_path, file_path)
        symbols = self._extract_symbols_from_file(abs_path)
        self._cache[file_path] = symbols
        return symbols


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s:%(name)s:%(message)s")
    repo = RepositoryMapMemory(workspace_path="./src")
    print(repo.generate_ast_map())
    print("---")
    print(repo.query_subgraph("evaluator"))
