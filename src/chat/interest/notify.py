"""send_service 发送成功通知的兴趣分享入口（出站单点观测）。

消费确认：通知与在途槽位按流匹配 + 内容锚定（fact 锚点 token ≥2 命中，无锚点
fact 退化为 10 字片段包含）才判定消费成功；锚定失败 → 窗口顺延一次；到窗终
仍无匹配出站由服务 tick 按放弃/直发处理。槽位已终态后的后续通知直接忽略
（planner 多气泡只消费一次）。
"""

from datetime import timedelta
from typing import TYPE_CHECKING

import asyncio

from . import clock
from .constants import CONSUME_WINDOW_EXTEND_LIMIT, CONSUME_WINDOW_EXTEND_MINUTES, LOG_PREFIX
from src.common.logger import get_logger

if TYPE_CHECKING:
    from src.chat.message_receive.message import SessionMessage

logger = get_logger("interest_notify")


async def on_interest_message_sent(message: "SessionMessage") -> None:
    """send_service 发送成功路径调用（_notify_interest_share_on_message_sent）。"""
    from .delivery import check_anchor_match
    from .service import interest_service

    from . import ledger

    service = interest_service
    session_id = message.session_id
    if not session_id:
        return
    # 流级出站共账（设计 §5）：scheduler 等插件发言同汇发送管线，记录最近出站时间
    # 供流级冷却读取（防早安窗 + 分享连击）；即使无在途槽位也记账。
    await asyncio.to_thread(ledger.record_outbound, session_id, clock.now())
    slot = service.inflight.get(session_id)
    if slot is None or slot.terminal is not None:
        return  # 无在途槽位 / 已终态：普通出站，忽略
    sent_text = message.processed_plain_text
    if check_anchor_match(sent_text, slot.anchors, slot.fact_text):
        await service.confirm_consumed(slot, sent_text)
        return
    if slot.extend_count < CONSUME_WINDOW_EXTEND_LIMIT:
        slot.extend_count += 1
        slot.deadline = slot.deadline + timedelta(minutes=CONSUME_WINDOW_EXTEND_MINUTES)
        logger.info(
            f"{LOG_PREFIX} 出站锚定不匹配，消费窗顺延一次: stream={session_id} "
            f"new_deadline={slot.deadline.isoformat(timespec='seconds')}"
        )
