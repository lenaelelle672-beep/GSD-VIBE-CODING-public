import re
from typing import List, Dict

class ContextOptimizer:
    """
    映射 Layer 3: context.py 里的焦虑探测与 Compaction。
    实现长任务的短期记忆防护。
    """

    # Repetition and uncertainty patterns used to detect context drift.
    _ANXIETY_PATTERNS = [
        r"(?i)let me wrap up",
        r"(?i)i('ll| will) finalize",
        r"(?i)that should be (enough|sufficient)",
        r"(?i)i('ll| will) stop here",
        r"(?i)due to (context |token )?limit",
        r"(?i)running (low on|out of) (context|space|tokens)",
        r"(?i)to (save|conserve) (context|space|tokens)",
        # 中文等价物
        r"我先总结一下吧",
        r"基本上差不多了",
        r"由于篇幅限制",
        r"由于上下文限制",
        r"先到这里，后续.*",
        r"主要的部分已经覆盖了"
    ]

    RESET_THRESHOLD = 150000
    COMPACT_THRESHOLD = 80000

    # [P1-1] 百分比预警阈值（与 llm_client.tpm_limit=30000 对齐）
    TOKEN_BUDGET = 30000        # tokens
    CHARS_PER_TOKEN = 4         # 估算系数：4 chars ≈ 1 token
    _BUDGET_CHARS = TOKEN_BUDGET * CHARS_PER_TOKEN  # 120000 chars

    WARN_RATIO = 0.65           # 已用 65% → WARN（剩余 35% 时预警）
    COMPACT_RATIO = 0.75        # 已用 75% → COMPACT（剩余 25% 时强制压缩）

    def __init__(self, role: str):
        self.role = role # planner, builder, evaluator

    def detect_anxiety(self, messages: List[Dict[str, str]]) -> bool:
        """扫描最近 3 条 assistant 的回复来确认是否产生了 Context Anxiety 缩略现象。"""
        recent_assistant_msgs = [msg['content'] for msg in messages[-5:] if msg.get('role') == 'assistant']
        match_count = 0

        for msg in recent_assistant_msgs[-3:]: # 只看最近3轮
            for pattern in self._ANXIETY_PATTERNS:
                if re.search(pattern, msg):
                    match_count += 1

        return match_count >= 1 # 严格模式：匹配到一条即触发焦虑状态警告

    def get_context_usage_ratio(self, messages: List[Dict]) -> float:
        """[P1-1] 计算当前消息列表的上下文使用百分比（基于字符数估算）。"""
        total_chars = sum(len(m.get("content", "")) for m in messages)
        return total_chars / self._BUDGET_CHARS

    def should_compact_or_reset(self, messages: List[Dict], current_tokens: int) -> str:
        ratio = self.get_context_usage_ratio(messages)
        if self.detect_anxiety(messages) or current_tokens > self.RESET_THRESHOLD:
            return "RESET"
        elif ratio >= self.COMPACT_RATIO or current_tokens > self.COMPACT_THRESHOLD:
            return "COMPACT"
        elif ratio >= self.WARN_RATIO:
            return "WARN"  # [P1-1] 新增：65% 时预警，调用方记 log 后继续
        return "NONE"

    async def extract_checkpoint_summary(self, llm_client, long_context: str) -> str:
        """
        使用 LLM 生成对于庞大上下文的有损压缩小卡片（Memory checkpoint），
        这样大模型重启后仍然记得自己经历了哪些雷点。
        """
        prompt = (
            "你是一个专业的上下文整理引擎。\n"
            "下面的文本在长时任务中发生了过度胀存。请你提炼出最关键的 3~5 个状态信息：\n"
            "这可能包含：1. 做到一半的特性 2. 刚刚碰到的致命错误 3. 需要下一次尝试的线索。\n"
            "保持精简和高度技术化，不需要问候。\n\n"
            f"[RAW CONTEXT]\n{long_context[-10000:]}" # 只取最后1w字以防模型撑爆
        )
        try:
            summary = await llm_client.generate(prompt, "你是冷血的提炼机器。")
            return f"\n\n# ⚠️ [上下文风暴折叠快照 (COMPACTED)]\n{summary}\n"
        except Exception as e:
            return f"\n\n# ⚠️ [上下文风暴强行折叠 (未能提炼摘要)]\n"

    async def optimize_context_if_needed(self, llm_client, extra_context: str, **kwargs) -> str:
        """
        对长传入流进行裁剪检查。
        """
        if len(extra_context) > self.COMPACT_THRESHOLD:
            # 截取头部核心定义
            head = extra_context[:20000]
            # 中间做摘要
            summary = await self.extract_checkpoint_summary(llm_client, extra_context)
            # 拼装
            return head + summary + "\n...[后续明细已被截断]..."
        return extra_context
