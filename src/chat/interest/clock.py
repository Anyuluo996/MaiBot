"""兴趣分享模块的可控时钟入口。

全模块经本文件取时（禁散落 datetime.now()），测试注入替换本模块函数即可控制
静默阈值/冷却/配额/跨日计数等全部时间语义。
"""

from datetime import date, datetime, timedelta

from .constants import DAY_BOUNDARY_SHIFT_HOURS


def now() -> datetime:
    """当前本地时间（naive，对齐全库 datetime.now() 惯例）。"""
    return datetime.now()


def timestamp(dt: datetime) -> float:
    """datetime 转秒级时间戳（消息查询接口口径）。"""
    return dt.timestamp()


def ledger_day(dt: datetime) -> date:
    """自然日（05:00 切日）：seen_days/日配额/日预算重置的统一边界。"""
    return (dt - timedelta(hours=DAY_BOUNDARY_SHIFT_HOURS)).date()
