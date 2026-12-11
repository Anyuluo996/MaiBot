"""兴趣挖掘与主动分享（内容驱动主动消息，docs/内容驱动主动消息-设计方案.md）。

从群聊提取兴趣话题 → 搜索增强档案 → 群静默时主动分享 → 多天重复提取转长期。
默认关闭（interest_share.enabled 灰度 opt-in）；后台任务经 main.py 启动期挂载。
"""

from .service import interest_service, start_background_tasks

__all__ = ["interest_service", "start_background_tasks"]
