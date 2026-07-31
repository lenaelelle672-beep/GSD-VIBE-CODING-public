import asyncio
import json
import logging
from datetime import datetime

logger = logging.getLogger("EventBus")

class AsyncEventBus:
    """
    轻量级的异步事件总线。
    作为 Orchestrator 与 FastAPI 网页大屏通讯的数据桥梁。
    """
    def __init__(self):
        self.subscribers = []
        self.listeners = []
        # 用于承载消息的历史记录，以便刚打开页面的用户能看到这之前的进展
        self.history = []

    def subscribe(self, replay: bool = True) -> asyncio.Queue:
        """注册一个新的订阅频道，用于推向网页端的 SSE"""
        queue = asyncio.Queue()
        if replay:
            for msg in self.history:
                queue.put_nowait(msg)
        self.subscribers.append(queue)
        return queue

    def add_listener(self, listener):
        """注册同步事件监听器，用于维护服务端任务快照等派生状态。"""
        self.listeners.append(listener)

    def unsubscribe(self, queue: asyncio.Queue):
        if queue in self.subscribers:
            self.subscribers.remove(queue)

    def clear_history(self) -> int:
        """清空会在新 SSE 订阅时重放的历史消息。"""
        count = len(self.history)
        self.history.clear()
        return count

    async def emit(self, event_type: str, data: dict, message: str = "", task_id: str = "main", project: str = "独立进程"):
        """
        向总线发报 (增加 task_id 与 project 用于前端辨认自己属于哪个泳道)
        """
        payload = {
            "type": event_type,
            "task_id": task_id,
            "project": project,
            "data": data,
            "message": message,
            "timestamp": datetime.now().strftime("%H:%M:%S")
        }

        for listener in list(self.listeners):
            try:
                listener(payload)
            except Exception as exc:
                logger.warning("event listener failed: %s", exc)

        # 序列化后存储与派发
        json_data = json.dumps(payload, ensure_ascii=False)
        self.history.append(json_data)

        for queue in self.subscribers:
            await queue.put(json_data)

# 单例总线实例
vib_bus = AsyncEventBus()
