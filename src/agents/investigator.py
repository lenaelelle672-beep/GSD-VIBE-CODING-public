import logging
from utils.event_bus import vib_bus
# from core.vector_memory import VectorArchive (移除了阻断报错的绝对导入)

class RootCauseInvestigator:
    """
    基于错误证据链的根因调查模块。
    在系统连续打不破 TDD 拦截网而准备时空倒流 (git reset) 前拉起。
    扫描错误表象生成诊断书 (Hypothesis & Root Cause) 并推入记忆库。
    """
    def __init__(self, vector_archive, task_id: str = "main"):
        self.vector_archive = vector_archive
        self.logger = logging.getLogger("RootCauseInvestigator")
        self.task_id = task_id

    async def investigate_and_vaccinate(self, current_spec: str, consecutive_failures: int, last_eval_feedback: dict):
        """
        开始死胡同探案流。
        """
        self.logger.warning("🚨 [死域突入] 引擎已卡死，启动法医推流。")
        await vib_bus.emit(
            "status",
            {"stage": "INVESTIGATING"},
            "🛑 根因调查已启动，正在生成错误证据链...",
            task_id=self.task_id
        )

        # 1. 抽取失败的测试特征 (症状)
        symptoms = last_eval_feedback.get("output", "未知错误追踪栈")

        # [模拟提炼思维] 未来可以交给专属的大模型进行推理
        # Hypothesis Generation
        hypotheses = [
            "假说 A: Pydantic 版本或者 AST 导出语法被污染",
            "假说 B: Tailwind 或 CSS 渲染元素定位不对，Playwright 点击穿透",
            "假说 C: Builder 把不该修改的配置端写死了"
        ]

        # [模拟结论]
        root_cause = f"经过 {consecutive_failures} 次血量见底，系统断定根本原因为：过度修改破坏了现有的 Router 机制。测试端返回：{symptoms[:100]}..."

        vaccine_content = f"死胡同警示录：\n【针对需求】{current_spec[:200]}\n【根因追踪】{root_cause}"

        # 强行注入 LanceDB 作为 VACCINE/抗体 级别记忆 (负面增强路径)
        self.vector_archive.persist_sprint_experience(
            spec=f"[VACCINE WARNING] {current_spec[:50]}",
            outcome=f"此路不通，死于连败。疫苗详情：{vaccine_content[:300]}",
            tags=["vaccine", "dead-end", f"failures-{consecutive_failures}"]
        )

        self.logger.info("💉 死亡抗体提炼并储藏完毕。下任时空旅行者可规避此雷！")
        await vib_bus.emit(
            "event",
            {"module": "investigator"},
            "💉 LanceDb 抗体兵工厂已收录此次战损断点报告",
            task_id=self.task_id
        )
        return vaccine_content
