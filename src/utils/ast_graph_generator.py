import os
import ast

class GraphifyASTGenerator:
    """
    轻量级的物理知识图谱雷达。
    用于在缺少第三方 Graphify 插件的环境下，亲自爬取现存所有 Python 的关联与调用并编制出 HTML 视觉关系网 (Mermaid)。
    借此帮指挥官洞悉架构“孤岛”和“断连”。
    """
    def __init__(self, root_dir: str):
        self.root_dir = root_dir

    def generate_mermaid_graph(self) -> str:
        nodes = []
        edges = []

        for root, _, files in os.walk(self.root_dir):
            # 过滤不需要的沙盒和缓存
            if "sandbox" in root or "__pycache__" in root or "raw" in root or "static" in root:
                continue

            for file in files:
                if not file.endswith(".py"):
                    continue

                path = os.path.join(root, file)
                # module_name 类似于 agents.evaluator
                rel_path = os.path.relpath(path, self.root_dir)
                module_name = rel_path.replace(os.sep, ".")[:-3]

                # 记录节点信息
                nodes.append(f'    {module_name.replace(".", "_")}["{module_name}"]')

                try:
                    with open(path, "r", encoding="utf-8") as f:
                        tree = ast.parse(f.read())
                except:
                    continue

                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom):
                        if node.module: # 类似于 from agents.aider_executor import X
                            target_mod = node.module
                            edges.append(f'    {module_name.replace(".", "_")} -->|引入| {target_mod.replace(".", "_")}')
                    elif isinstance(node, ast.Import):
                        for n in node.names:
                            target_mod = n.name
                            if "agents." in target_mod or "core." in target_mod or "memory." in target_mod or "utils." in target_mod:
                                edges.append(f'    {module_name.replace(".", "_")} -->|引入| {target_mod.replace(".", "_")}')

        # 去重并组装
        edges = list(set(edges))

        mermaid_code = "graph TD\n" + "\n".join(nodes) + "\n\n" + "\n".join(edges)
        return mermaid_code
