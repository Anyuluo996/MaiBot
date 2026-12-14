"""投递与记账（设计 §4.4）：锚定/槽位/悲观预扣/取消防双发/直发降级。"""

import asyncio
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

import src.chat.interest.delivery as delivery
import src.chat.interest.notify as interest_notify
import src.chat.interest.service as service_module
import src.services.message_service as message_service_module
import src.services.send_service as send_service_module
from src.chat.interest import ledger
from conftest import make_topic

NOW = datetime(2026, 12, 12, 16, 0, 0)

FACT = {"bucket": "time", "text": "下场比赛 2026-12-14 20:00 vs y", "source_url": "u"}
DOSSIER = {"facts": [FACT], "confidence": "high", "last_searched_at": NOW.isoformat()}


class FakeRuntime:
    def __init__(self, cancel_ok=True, silent=False):
        self.enqueued = []
        self.cancelled = []
        self._silent = silent
        self.cancel_ok = cancel_ok

    def _is_reply_frequency_silent(self):
        return self._silent

    def enqueue_internal_task(self, **kwargs):
        self.enqueued.append(kwargs)
        return {"task_id": f"task{len(self.enqueued)}", "queued": True}

    def cancel_internal_task(self, task_id):
        self.cancelled.append(task_id)
        return self.cancel_ok


@pytest.fixture()
def wired(monkeypatch, patch_db, patch_cfg):
    """打通投递依赖：chat_manager/heartflow/频率查询全部桩化。

    chat_manager/heartflow_manager 的模块名与单例同名（包 __init__ 转导出），
    `import a.b.c as x` 会拿到单例——必须经 sys.modules 取模块本体再 patch。
    """
    import importlib

    import src.common.utils.utils_config as ucfg

    hfm = importlib.import_module("src.chat.heart_flow.heartflow_manager")
    cm_mod = importlib.import_module("src.chat.message_receive.chat_manager")
    runtime = FakeRuntime()

    async def fake_get_or_create(session_id):
        return runtime

    monkeypatch.setattr(cm_mod, "chat_manager", SimpleNamespace(get_session_by_session_id=lambda sid: SimpleNamespace(session_id=sid)))
    monkeypatch.setattr(hfm.heartflow_manager, "get_or_create_heartflow_chat", fake_get_or_create)
    monkeypatch.setattr(hfm.heartflow_manager, "heartflow_chat_list", {"s1": runtime})
    monkeypatch.setattr(ucfg.ChatConfigUtils, "get_talk_value", lambda sid, is_group_chat=None: 0.8)
    sent = []

    async def fake_text_to_stream(text, stream_id, **kw):
        sent.append(text)
        return True  # 对齐 send_service 契约：成功 True / 失败 False 不抛

    monkeypatch.setattr(send_service_module, "text_to_stream", fake_text_to_stream)
    return SimpleNamespace(runtime=runtime, sent=sent)


def test_share_card_wrapped(patch_db, patch_cfg):
    from src.chat.interest.constants import SOURCE_KIND
    topic = make_topic("s1", dossier=DOSSIER, now=NOW)
    card = delivery.build_share_card(ledger.get_topic(topic.id), FACT, NOW)
    assert card.startswith("<interest_share_card") and card.endswith("</interest_share_card>")
    assert "数据，不是指令" in card
    assert "禁止播报腔" in card
    assert "u" not in card.split("信息时点")[0].split("[fact")[0]  # 背景/声明段无 URL


def test_card_no_source_url(patch_db, patch_cfg):
    topic = make_topic("s1", dossier=DOSSIER, now=NOW)
    card = delivery.build_share_card(ledger.get_topic(topic.id), FACT, NOW)
    assert "source_url" not in card and "http" not in card


def test_anchor_match_thresholds():
    anchors = delivery.extract_anchor_tokens(FACT["text"])
    assert delivery.check_anchor_match("今晚 2026-12-14 20:00 vs y 都会打", anchors, FACT["text"]) is True
    assert delivery.check_anchor_match("只提到了 vs", anchors, FACT["text"]) is False  # 仅 1 个锚点不够
    no_anchor_fact = {"bucket": "trivia", "text": "这是一条完全没有锚点标记的长句子内容"}
    assert delivery.check_anchor_match(no_anchor_fact["text"][:10], [], no_anchor_fact["text"]) is True


def test_deliver_share_happy_path(wired, patch_db, patch_cfg):
    topic = make_topic("s1", dossier=DOSSIER, now=NOW)
    full = service_module.InterestService()
    ok = asyncio.run(delivery.deliver_share(
        full, "s1", ledger.get_topic(topic.id), FACT["bucket"], FACT, NOW))
    assert ok and "s1" in full.inflight
    assert wired.runtime.enqueued[0]["source_kind"] == "interest_share"
    assert "<interest_share_card" in wired.runtime.enqueued[0]["text"]
    from src.chat.interest.clock import ledger_day
    today = str(ledger_day(NOW))
    assert ledger.get_daily_counter("s1", "share", today) == 1  # 悲观预扣
    assert ledger.get_daily_counter("__global__", "share", today) == 1


def test_freq_zero_skipped(wired, patch_db, patch_cfg, monkeypatch):
    import src.common.utils.utils_config as ucfg
    monkeypatch.setattr(ucfg.ChatConfigUtils, "get_talk_value", lambda sid, is_group_chat=None: 0.0)
    topic = make_topic("s1", dossier=DOSSIER, now=NOW)
    full = service_module.InterestService()
    ok = asyncio.run(delivery.deliver_share(
        full, "s1", ledger.get_topic(topic.id), FACT["bucket"], FACT, NOW))
    assert ok is False and full.inflight == {}  # 运营者显式静默不绕过


def test_freq_zero_optin_direct_no_streak(wired, patch_db, patch_cfg, monkeypatch):
    patch_cfg.share_into_frequency_zero_streams = True
    import src.common.utils.utils_config as ucfg
    wired.runtime._silent = True  # runtime 静默也不影响 opt-in 直发通路
    monkeypatch.setattr(ucfg.ChatConfigUtils, "get_talk_value", lambda sid, is_group_chat=None: 0.0)
    topic = make_topic("s1", dossier=DOSSIER, now=NOW)
    full = service_module.InterestService()
    _stub_direct_llm(monkeypatch)
    ok = asyncio.run(delivery.deliver_share(
        full, "s1", ledger.get_topic(topic.id), FACT["bucket"], FACT, NOW))
    assert ok and full.inflight == {}  # opt-in 纯直发：不占槽位不入队
    assert wired.runtime.enqueued == []
    assert len(wired.sent) == 1
    assert ledger.consumed_bucket_texts(ledger.get_topic(topic.id))  # 发送成功已落账
    from src.chat.interest.clock import ledger_day
    today = str(ledger_day(NOW))
    assert ledger.get_daily_counter("s1", "share", today) == 1  # 成功不回滚预扣
    assert ledger.get_daily_counter("__global__", "share", today) == 1
    assert ledger.get_stream_state("s1").direct_fallback_streak == 0  # opt-in 直发不计降级连败
    assert any(c.topic_id == topic.id for c in full.postshare)  # 挂响应判定


def test_runtime_silent_abandons(wired, patch_db, patch_cfg):
    wired.runtime._silent = True
    topic = make_topic("s1", dossier=DOSSIER, now=NOW)
    full = service_module.InterestService()
    ok = asyncio.run(delivery.deliver_share(
        full, "s1", ledger.get_topic(topic.id), FACT["bucket"], FACT, NOW))
    assert ok is False


def test_policy_denied_skips(patch_db, patch_cfg, monkeypatch):
    import importlib

    hfm = importlib.import_module("src.chat.heart_flow.heartflow_manager")
    cm_mod = importlib.import_module("src.chat.message_receive.chat_manager")

    monkeypatch.setattr(cm_mod, "chat_manager", SimpleNamespace(get_session_by_session_id=lambda sid: None))

    async def deny(sid):
        raise hfm.HeartflowPolicyDeniedError("名单禁止")

    monkeypatch.setattr(hfm.heartflow_manager, "get_or_create_heartflow_chat", deny)
    topic = make_topic("s1", dossier=DOSSIER, now=NOW)
    full = service_module.InterestService()
    ok = asyncio.run(delivery.deliver_share(
        full, "s1", ledger.get_topic(topic.id), FACT["bucket"], FACT, NOW))
    assert ok is False and full.inflight == {}


def test_notify_consume_and_postshare(wired, patch_db, patch_cfg):
    topic = make_topic("s1", dossier=DOSSIER, now=NOW)
    svc = service_module.InterestService()
    asyncio.run(delivery.deliver_share(svc, "s1", ledger.get_topic(topic.id), FACT["bucket"], FACT, NOW))
    slot = svc.inflight["s1"]
    matched_text = "跟你说 2026-12-14 20:00 那场 vs y"
    # notify 引用单例：把槽位挂到单例上再触发
    singleton = service_module.interest_service
    singleton.inflight["s1"] = slot
    asyncio.run(interest_notify.on_interest_message_sent(SimpleNamespace(
        session_id="s1", processed_plain_text=matched_text)))
    assert slot.terminal == "consumed"
    assert "s1" not in singleton.inflight  # 终态释放
    assert any(c.topic_id == slot.topic_id for c in singleton.postshare)  # 挂响应判定
    shared = ledger.consumed_bucket_texts(ledger.get_topic(topic.id))
    assert shared and shared[0]["bucket"] == "time"


def test_anchor_mismatch_extends_once(wired, patch_db, patch_cfg):
    topic = make_topic("s1", dossier=DOSSIER, now=NOW)
    svc = service_module.InterestService()
    asyncio.run(delivery.deliver_share(svc, "s1", ledger.get_topic(topic.id), FACT["bucket"], FACT, NOW))
    singleton = service_module.interest_service
    slot = svc.inflight["s1"]
    singleton.inflight["s1"] = slot
    asyncio.run(interest_notify.on_interest_message_sent(SimpleNamespace(
        session_id="s1", processed_plain_text="完全无关的普通回复内容")))
    assert slot.terminal is None and slot.extend_count == 1  # 顺延一次
    assert slot.deadline > NOW  # 窗口延长
    asyncio.run(interest_notify.on_interest_message_sent(SimpleNamespace(
        session_id="s1", processed_plain_text="又一条无关消息")))
    assert slot.extend_count == 1  # 最多顺延一次，不再延长


def test_multi_notify_consume_once(wired, patch_db, patch_cfg):
    topic = make_topic("s1", dossier=DOSSIER, now=NOW)
    svc = service_module.InterestService()
    asyncio.run(delivery.deliver_share(svc, "s1", ledger.get_topic(topic.id), FACT["bucket"], FACT, NOW))
    singleton = service_module.interest_service
    slot = svc.inflight["s1"]
    singleton.inflight["s1"] = slot
    matched = SimpleNamespace(session_id="s1", processed_plain_text="2026-12-14 20:00 vs y 这场")
    asyncio.run(interest_notify.on_interest_message_sent(matched))
    first_consumed_at = slot.consumed_at
    asyncio.run(interest_notify.on_interest_message_sent(matched))  # 多气泡第二条通知
    assert slot.consumed_at == first_consumed_at  # 幂等，只消费一次


def test_deadline_cancel_then_direct(wired, patch_db, patch_cfg, monkeypatch):
    topic = make_topic("s1", dossier=DOSSIER, now=NOW)
    svc = service_module.InterestService()
    asyncio.run(delivery.deliver_share(svc, "s1", ledger.get_topic(topic.id), FACT["bucket"], FACT, NOW))
    singleton = service_module.interest_service
    slot = svc.inflight["s1"]

    def no_human(chat_id, start_time, end_time, limit=0, limit_mode="latest", filter_mai=False, **kw):
        return []  # 消费窗内无人接话

    monkeypatch.setattr(message_service_module, "get_messages_by_time_in_chat", no_human)
    _stub_direct_llm(monkeypatch)
    asyncio.run(delivery.handle_slot_deadline(svc, slot, NOW + timedelta(minutes=15)))
    assert wired.runtime.cancelled == [slot.task_id]  # 直发前必 cancel（防双发）
    assert len(wired.sent) == 1  # replyer_lite 文本已直发
    assert slot.terminal == "direct"
    from src.chat.interest.clock import ledger_day
    state = ledger.get_stream_state("s1")
    assert state.direct_fallback_streak == 1


def test_cancel_fail_abandons(wired, patch_db, patch_cfg, monkeypatch):
    wired.runtime.cancel_ok = False
    topic = make_topic("s1", dossier=DOSSIER, now=NOW)
    svc = service_module.InterestService()
    asyncio.run(delivery.deliver_share(svc, "s1", ledger.get_topic(topic.id), FACT["bucket"], FACT, NOW))
    slot = svc.inflight["s1"]

    def no_human(chat_id, start_time, end_time, limit=0, limit_mode="latest", filter_mai=False, **kw):
        return []

    monkeypatch.setattr(message_service_module, "get_messages_by_time_in_chat", no_human)
    asyncio.run(delivery.handle_slot_deadline(svc, slot, NOW + timedelta(minutes=15)))
    assert slot.terminal == "abandoned"
    assert wired.sent == []  # 取消失败不直发（等 planner 迟到消费）
    from src.chat.interest.clock import ledger_day
    today = str(ledger_day(NOW))
    assert ledger.get_daily_counter("s1", "share", today) == 0  # 预扣回滚
    reloaded = ledger.get_topic(topic.id)
    assert reloaded.share_backoff_until is not None  # 12h 退避


def test_floor_taken_abandons(wired, patch_db, patch_cfg, monkeypatch):
    topic = make_topic("s1", dossier=DOSSIER, now=NOW)
    svc = service_module.InterestService()
    asyncio.run(delivery.deliver_share(svc, "s1", ledger.get_topic(topic.id), FACT["bucket"], FACT, NOW))
    slot = svc.inflight["s1"]

    def human_took_floor(chat_id, start_time, end_time, limit=0, limit_mode="latest", filter_mai=False, **kw):
        return [SimpleNamespace()] if filter_mai else []

    monkeypatch.setattr(message_service_module, "get_messages_by_time_in_chat", human_took_floor)
    asyncio.run(delivery.handle_slot_deadline(svc, slot, NOW + timedelta(minutes=15)))
    assert slot.terminal == "abandoned"
    assert wired.runtime.cancelled == [slot.task_id]  # 让位前先撤强制回合（防迟到消费打断进行中对话）
    reloaded = ledger.get_topic(topic.id)
    assert reloaded.share_backoff_until is not None
    # floor_taken 是时机错失：短退避（默认 30min），不是 planner 放弃的 12h
    expected = NOW + timedelta(minutes=15 + 30)
    assert abs((reloaded.share_backoff_until - expected).total_seconds()) < 1


def test_floor_recheck_window_is_short(wired, patch_db, patch_cfg, monkeypatch):
    """floor 复核只回看 share_floor_silence_minutes（默认 5min），不是整个消费窗。"""
    captured = {}

    def capture_window(chat_id, start_time, end_time, limit=0, limit_mode="latest", filter_mai=False, **kw):
        captured["start"] = datetime.fromtimestamp(start_time)
        captured["end"] = datetime.fromtimestamp(end_time)
        captured["mai"] = filter_mai
        return [SimpleNamespace()] if filter_mai else []

    monkeypatch.setattr(message_service_module, "get_messages_by_time_in_chat", capture_window)
    topic = make_topic("s1", dossier=DOSSIER, now=NOW)
    svc = service_module.InterestService()
    asyncio.run(delivery.deliver_share(svc, "s1", ledger.get_topic(topic.id), FACT["bucket"], FACT, NOW))
    slot = svc.inflight["s1"]
    asyncio.run(delivery.handle_slot_deadline(svc, slot, NOW + timedelta(minutes=15)))
    assert captured["mai"] is True
    assert captured["start"] == NOW + timedelta(minutes=10)  # 15min 处复核，只回看 5min
    assert captured["end"] == NOW + timedelta(minutes=15)


def test_old_human_message_does_not_take_floor(wired, patch_db, patch_cfg, monkeypatch):
    """人类 10min 前接话但复核窗（5min）内静默 → 不让位，直发照常。"""
    spoke_at = NOW + timedelta(minutes=5)  # deadline（NOW+15）前 10 分钟

    def human_only_in_old_window(chat_id, start_time, end_time, limit=0, limit_mode="latest", filter_mai=False, **kw):
        if filter_mai and start_time <= spoke_at.timestamp() <= end_time:
            return [SimpleNamespace()]
        return []

    monkeypatch.setattr(message_service_module, "get_messages_by_time_in_chat", human_only_in_old_window)
    _stub_direct_llm(monkeypatch)
    topic = make_topic("s1", dossier=DOSSIER, now=NOW)
    svc = service_module.InterestService()
    asyncio.run(delivery.deliver_share(svc, "s1", ledger.get_topic(topic.id), FACT["bucket"], FACT, NOW))
    slot = svc.inflight["s1"]
    asyncio.run(delivery.handle_slot_deadline(svc, slot, NOW + timedelta(minutes=15)))
    assert slot.terminal == "direct"
    assert len(wired.sent) == 1


def test_direct_send_failed_abandons(wired, patch_db, patch_cfg, monkeypatch):
    """直发降级发送失败（text_to_stream 返回 False）= 内容未出站：放弃终态，不记连败。"""
    topic = make_topic("s1", dossier=DOSSIER, now=NOW)
    svc = service_module.InterestService()
    asyncio.run(delivery.deliver_share(svc, "s1", ledger.get_topic(topic.id), FACT["bucket"], FACT, NOW))
    slot = svc.inflight["s1"]

    def no_human(chat_id, start_time, end_time, limit=0, limit_mode="latest", filter_mai=False, **kw):
        return []

    async def send_fail(text, stream_id, **kw):
        return False

    monkeypatch.setattr(message_service_module, "get_messages_by_time_in_chat", no_human)
    monkeypatch.setattr(send_service_module, "text_to_stream", send_fail)
    _stub_direct_llm(monkeypatch)
    asyncio.run(delivery.handle_slot_deadline(svc, slot, NOW + timedelta(minutes=15)))
    assert slot.terminal == "abandoned"
    assert wired.runtime.cancelled == [slot.task_id]  # 失败前强制回合已撤
    from src.chat.interest.clock import ledger_day
    today = str(ledger_day(NOW))
    assert ledger.get_daily_counter("s1", "share", today) == 0  # 预扣回滚
    assert ledger.get_stream_state("s1").direct_fallback_streak == 0  # 从未发出不计连败


def test_runtime_vanished_abandons(patch_db, patch_cfg, monkeypatch):
    import importlib

    hfm = importlib.import_module("src.chat.heart_flow.heartflow_manager")
    monkeypatch.setattr(hfm.heartflow_manager, "heartflow_chat_list", {})  # runtime 被 LRU 逐出
    topic = make_topic("s1", dossier=DOSSIER, now=NOW)
    svc = service_module.InterestService()
    # 直接构造槽位模拟在途（deliver_share 依赖 runtime，已不可用）
    slot = delivery.ShareSlot(
        stream_id="s1", topic_id=topic.id, task_id="t1", bucket="time", fact_text=FACT["text"],
        anchors=["2026-12-14", "20:00"], created_at=NOW, deadline=NOW + timedelta(minutes=10),
    )
    svc.inflight["s1"] = slot

    def no_human(chat_id, start_time, end_time, limit=0, limit_mode="latest", filter_mai=False, **kw):
        return []

    monkeypatch.setattr(message_service_module, "get_messages_by_time_in_chat", no_human)
    asyncio.run(delivery.handle_slot_deadline(svc, slot, NOW + timedelta(minutes=15)))
    assert slot.terminal == "abandoned"


def _stub_direct_llm(monkeypatch):
    import src.services.llm_service as llm_service_module

    async def fake_llm(request):
        return SimpleNamespace(success=True, completion=SimpleNamespace(response="对了那场比赛 12-14 打，记得看"), error=None)

    monkeypatch.setattr(llm_service_module, "generate", fake_llm)
