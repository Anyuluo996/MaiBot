"""循环与开关（设计 §4.7/§4.3）：禁用零成本/tick 串接/槽位隔离/每 tick 投递上限。"""

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

import src.chat.interest.delivery as delivery
import src.chat.interest.ledger as ledger
import src.chat.interest.service as service_module
import src.services.llm_service as llm_service_module
import src.services.message_service as message_service_module
from conftest import make_topic

NOW = datetime(2026, 12, 12, 16, 0, 0)

DOSSIER = {"facts": [{"bucket": "time", "text": "2026-12-14 20:00 开赛", "source_url": "u", "as_of": "2026-12-12"}],
           "confidence": "high", "last_searched_at": NOW.isoformat()}


def test_disabled_zero_cost(patch_db, patch_cfg, monkeypatch):
    patch_cfg.enabled = False
    called = {"promote": 0}

    def spy_promote(c, n):
        called["promote"] += 1

    monkeypatch.setattr(ledger, "promote_and_decay", spy_promote)
    svc = service_module.InterestService()
    asyncio.run(svc._tick(NOW))
    assert called["promote"] == 0  # 关闭时 tick 空转，零 DB/LLM 成本


def test_tick_stage_order(patch_db, patch_cfg, monkeypatch):
    order = []
    monkeypatch.setattr(ledger, "promote_and_decay", lambda c, n: order.append("decay"))
    monkeypatch.setattr(service_module.extractor, "run_extract_stage", lambda s, n: order.append("extract") or asyncio.sleep(0))
    monkeypatch.setattr(service_module.enrich, "run_enrich_stage", lambda s, n: order.append("enrich") or asyncio.sleep(0))
    monkeypatch.setattr(service_module.InterestService, "_share_stage",
                        lambda self, n: order.append("share") or asyncio.sleep(0))
    monkeypatch.setattr(service_module.InterestService, "_handle_deadline_slots",
                        lambda self, n: order.append("deadline") or asyncio.sleep(0))
    monkeypatch.setattr(service_module.InterestService, "_check_postshare",
                        lambda self, n: order.append("postshare") or asyncio.sleep(0))
    svc = service_module.InterestService()
    asyncio.run(svc._tick(NOW))
    assert order == ["decay", "extract", "enrich", "share", "deadline", "postshare"]


def test_tick_exception_swallowed(patch_db, patch_cfg, monkeypatch):
    def boom(c, n):
        raise RuntimeError("stage exploded")

    monkeypatch.setattr(ledger, "promote_and_decay", boom)
    svc = service_module.InterestService()
    # 异常吞点在 run() 主循环（单拍 _tick 允许外抛；run 里 try/except 保证下一拍继续）
    with pytest.raises(RuntimeError):
        asyncio.run(svc._tick(NOW))


def test_inflight_blocks_same_stream(patch_db, patch_cfg, monkeypatch):
    """槽位隔离：流已在途 → 该流分享调度跳过。"""
    picked = {"n": 0}

    def spy_pick(sid, c, n):
        picked["n"] += 1
        return None

    monkeypatch.setattr(ledger, "pick_share_candidate", spy_pick)
    svc = service_module.InterestService()
    svc.inflight["s1"] = delivery.ShareSlot(
        stream_id="s1", topic_id="t", task_id="k", bucket="time", fact_text="x",
        anchors=["1"], created_at=NOW, deadline=NOW + timedelta(minutes=5),
    )
    asyncio.run(svc._share_stage(NOW))
    assert picked["n"] == 0  # 槽位被占，本 tick 跳过该流


def test_max_deliveries_per_tick(patch_db, patch_cfg, monkeypatch):
    """每 tick 全局最多 2 次投递（防批量建 runtime）。"""
    make_topic("s1", dossier=DOSSIER, now=NOW)
    make_topic("s2", title="话题二", dossier=DOSSIER, now=NOW)
    make_topic("s3", title="话题三", dossier=DOSSIER, now=NOW)
    monkeypatch.setattr(service_module.extractor, "select_streams", lambda c, n: ["s1", "s2", "s3"])

    # 价值判定默认开（v2.8）：判定链的近期消息查询与 LLM 必须桩掉——套件密闭性
    # （不触真实库/真实 LLM，_timing_judge_ok 为调用点局部导入，桩打在源模块）
    monkeypatch.setattr(message_service_module, "get_messages_before_time_in_chat", lambda *a, **k: [])

    async def fake_judge_llm(request):
        return SimpleNamespace(success=True, completion=SimpleNamespace(response='{"share": true, "reason": "ok"}'), error=None)

    monkeypatch.setattr(llm_service_module, "generate", fake_judge_llm)

    # 活跃门（filter_mai=True，3 天窗）返回有群友消息；静默窗已移除，无其他查消息调用方
    def smart_window(chat_id, start_time, end_time, limit=0, limit_mode="latest", filter_mai=False, **kw):
        window_days = (end_time - start_time) / 86400
        if filter_mai:
            return [SimpleNamespace()] if window_days >= 1 else []
        return []

    monkeypatch.setattr(message_service_module, "get_messages_by_time_in_chat", smart_window)
    delivered = []

    async def fake_deliver(service, sid, topic, bucket, fact, now):
        delivered.append(sid)
        return True

    monkeypatch.setattr(service_module.delivery, "deliver_share", fake_deliver)
    svc = service_module.InterestService()
    asyncio.run(svc._share_stage(NOW))
    assert len(delivered) == service_module.MAX_DELIVERIES_PER_TICK == 2


def test_judge_cooldown_skips_stream(patch_db, patch_cfg, monkeypatch):
    """流级判定冷却：share=false 后的冷却窗内该流不再 pick/判定/投递。"""
    make_topic("s1", dossier=DOSSIER, now=NOW)
    monkeypatch.setattr(service_module.extractor, "select_streams", lambda c, n: ["s1"])
    monkeypatch.setattr(message_service_module, "get_messages_by_time_in_chat",
                        lambda *a, **kw: [SimpleNamespace()])
    picked = {"n": 0}

    def spy_pick(sid, c, n):
        picked["n"] += 1
        return None

    monkeypatch.setattr(ledger, "pick_share_candidate", spy_pick)
    svc = service_module.InterestService()
    svc.judge_cooldown["s1"] = NOW + timedelta(minutes=30)
    asyncio.run(svc._share_stage(NOW))
    assert picked["n"] == 0  # 冷却窗内直接跳过，不打判定
    asyncio.run(svc._share_stage(NOW + timedelta(minutes=31)))
    assert picked["n"] == 1  # 冷却过期恢复


def test_quiet_jitter_deterministic():
    v1 = service_module._quiet_jitter_seconds("stream-a")
    v2 = service_module._quiet_jitter_seconds("stream-a")
    assert v1 == v2  # 同流确定性
    assert 0 <= v1 <= service_module.QUIET_JITTER_MAX_MINUTES * 60


def test_deliver_fail_sets_judge_cooldown(patch_db, patch_cfg, monkeypatch):
    """判定放行但投递被挡（频率=0/策略门）→ 流级判定短冷却，防空转重判（v2.9 评审补）。"""
    make_topic("s1", dossier=DOSSIER, now=NOW)
    monkeypatch.setattr(service_module.extractor, "select_streams", lambda c, n: ["s1"])

    def smart_window(chat_id, start_time, end_time, limit=0, limit_mode="latest", filter_mai=False, **kw):
        return [SimpleNamespace()] if filter_mai else []

    monkeypatch.setattr(message_service_module, "get_messages_by_time_in_chat", smart_window)
    monkeypatch.setattr(message_service_module, "get_messages_before_time_in_chat", lambda *a, **k: [])

    async def fake_judge_llm(request):
        return SimpleNamespace(success=True, completion=SimpleNamespace(response='{"share": true, "reason": "ok"}'), error=None)

    monkeypatch.setattr(llm_service_module, "generate", fake_judge_llm)
    deliver_calls = []

    async def fake_deliver(service, sid, topic, bucket, fact, now):
        deliver_calls.append(sid)
        return False

    monkeypatch.setattr(service_module.delivery, "deliver_share", fake_deliver)
    svc = service_module.InterestService()
    asyncio.run(svc._share_stage(NOW))
    assert len(deliver_calls) == 1  # 判定放行，投递被挡
    assert NOW < svc.judge_cooldown["s1"]  # 流级判定冷却已挂

    spy = {"pick": 0}

    def spy_pick(sid, c, n):
        spy["pick"] += 1
        return None

    monkeypatch.setattr(ledger, "pick_share_candidate", spy_pick)
    asyncio.run(svc._share_stage(NOW + timedelta(minutes=1)))
    assert spy["pick"] == 0  # 冷却内下一拍不进 pick，不重打判定
