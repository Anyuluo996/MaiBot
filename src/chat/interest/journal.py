"""兴趣分享事件账本（JSONL 落盘持久化）：为后续优化提供决策与链路数据。

全部事件一行一条 JSON 追加写 data/interest_events.jsonl（随 data 目录持久化），
超 JOURNAL_ROTATE_BYTES 轮转一代（.1 覆盖旧 .1）。同步 record 供 to_thread 工作
线程内直接调用；async 上下文经 record_async 走 to_thread 不阻塞事件循环。
账本为旁路：写入失败仅 WARNING，不得影响分享主链路。
"""

import asyncio
import json
import os
import threading
from datetime import datetime
from typing import Any, Dict

from src.common.logger import get_logger

logger = get_logger("interest_journal")

JOURNAL_PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "data", "interest_events.jsonl"))
"""账本文件路径（项目根 data/ 目录，随 bind-mount 持久化）。"""

JOURNAL_ROTATE_BYTES = 10 * 1024 * 1024
"""单文件上限：超过后轮转为 .1（保留一代，再满覆盖）。"""

_APPEND_LOCK = threading.Lock()
"""追加/轮转互斥：record 在多个 to_thread 工作线程并发执行，Windows 下 os.replace
遇他线程 append 句柄会 PermissionError，加锁保证轮转原子且写入不互踩。"""


def _rotate_if_needed(path: str) -> None:
    try:
        if os.path.getsize(path) < JOURNAL_ROTATE_BYTES:
            return
        os.replace(path, path + ".1")
    except OSError:
        pass  # 文件不存在/轮转失败不阻断写入


def record(kind: str, stream_id: str = "", **fields: Any) -> None:
    """同步追加一条事件（仅限 to_thread 工作线程内调用；async 上下文用 record_async）。

    事件行：{"ts": ISO时间, "kind": 类型, "stream": 流ID, ...fields}；
    解析失败的字段值经 default 兜底转字符串，写入异常仅 WARNING。
    """
    payload: Dict[str, Any] = {"ts": datetime.now().isoformat(timespec="milliseconds"), "kind": kind}
    if stream_id:
        payload["stream"] = stream_id
    payload.update(fields)
    try:
        line = json.dumps(payload, ensure_ascii=False, default=str)
        with _APPEND_LOCK:
            _rotate_if_needed(JOURNAL_PATH)
            with open(JOURNAL_PATH, "a", encoding="utf-8", newline="\n") as f:
                f.write(line + "\n")
    except Exception as exc:
        logger.warning(f"[interest] 账本写入失败（kind={kind}）: {exc}")


async def record_async(kind: str, stream_id: str = "", **fields: Any) -> None:
    """async 上下文的账本入口：写盘放 to_thread，不占事件循环。"""
    await asyncio.to_thread(record, kind, stream_id, **fields)
