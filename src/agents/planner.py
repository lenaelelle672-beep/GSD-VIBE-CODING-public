import logging
import os
import re
from utils.llm_client import OllamaClient

class GsdPlanner:
    """
    GSD 2.0 Planner Agent.
    真正的架构大脑，连接本地的大语言模型进行重度推理。
    """
    def __init__(self, workspace_path: str):
        self.workspace_path = workspace_path
        self.logger = logging.getLogger("GsdPlanner")
        self.system_prompt = "你是规格分析工程师。你拥有全局视界。你只输出可直接分发的 spec.md，必须格式化为纯净的 Markdown，极度遵循边界约束条件，绝不发散闲聊。"
        self.llm = OllamaClient()

    async def run(self, user_prompt: str, spec_file: str = None) -> str:
        """Alias for generate_spec() — keeps backward compatibility with orchestrator calls."""
        return await self.generate_spec(user_prompt, spec_file=spec_file)

    async def generate_spec(self, user_prompt: str, spec_file: str = None) -> str:
        """
        抛弃 Mock 路线，真正将自然语言需求抛入本地模型获取生成
        """
        self.logger.info("Planner 收到增强 Prompt，开始推入大模型接口进行深度沉思...")

        prompt_instruction = f"""
以下是最新的外部信息输入（需求/历史指导经验）：
{user_prompt}

请撰写严谨的 Specifications 规格指导文档。请输出纯净的 Markdown 格式，不要包含任何自我阐述的寒暄语。
格式要求必须涵盖：
## 需求与背景
## 边界约束
## 验收测试基准 (ATB) - **必须说明每一步功能对应的物理测试期待(如pytest或playwright)**
## 开发切入层级序列
"""

        response_text = await self.llm.generate(prompt_instruction, self.system_prompt)

        if not response_text:
            self.logger.error("☠️ Planner 等待结果异常超时或拿到空返回！")
            return ""

        response_text = self._sanitize_spec_response(response_text, user_prompt)

        spec_file_path = spec_file or f"{self.workspace_path}/spec.md"

        try:
            parent = os.path.dirname(spec_file_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(spec_file_path, 'w', encoding='utf-8') as f:
                f.write(response_text)
            self.logger.info(f"✅ 大模型推演结果已被固化为真实业务规格书: {spec_file_path}")
            return spec_file_path
        except Exception as e:
            self.logger.error(f"Planner 写入崩溃: {str(e)}")
            return ""

    def _sanitize_spec_response(self, response_text: str, user_prompt: str) -> str:
        """Reject placeholder/structured-blocked planner output before it poisons localization."""
        text = (response_text or "").strip()
        placeholder_signals = (
            "<一句话定性>",
            "<具体缺失项>",
            "<已执行的审计动作与结论>",
            "<missing",
            "<todo",
            "<placeholder",
        )
        looks_like_placeholder = any(signal.lower() in text.lower() for signal in placeholder_signals)
        looks_like_structured_block = bool(re.search(r'"blocked"\s*:\s*true', text, re.IGNORECASE))

        if looks_like_placeholder or looks_like_structured_block:
            self.logger.warning("⚠️ Planner 返回占位/blocked JSON，改写为可定位的阻塞规格，避免误导 Builder。")
            preview = user_prompt.strip().replace("\n", " ")[:300]
            return (
                "## 需求与背景\n"
                f"Planner 未能从原始指令生成可执行规格。原始指令摘要：{preview}\n\n"
                "## 边界约束\n"
                "- 当前规格被标记为 `blocked: true`，禁止 Builder 猜测业务文件或修改自动生成产物。\n"
                "- 需要人工补充明确的应修点、目标文件、失败日志或验收标准后再执行。\n\n"
                "## 验收测试基准 (ATB)\n"
                "- ATB-001: 若缺少应修点清单，Builder 必须输出 structured blocked closeout，不得修改业务代码。\n"
                "- ATB-002: 不得把 coverage、node_modules、.gsd 生成物当成业务修改目标。\n\n"
                "## 开发切入层级序列\n"
                "1. 补充缺失的 V14 应修点来源。\n"
                "2. 重新运行定位与执行。\n"
            )

        return text
