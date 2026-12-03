"""识别宿主定时派发事件，仅使用核心提供的来源信息。"""

from astrbot.core.platform.agent_wakeup_event import AgentWakeupEvent


def is_cron_event(event: object) -> bool:
    """区分定时任务、插件自主心跳和普通聊天。"""
    return isinstance(event, AgentWakeupEvent) and event.source == "cron"
