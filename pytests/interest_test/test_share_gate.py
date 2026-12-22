"""分享调度硬规则（设计 §4.3）：活跃度门/冷却/配额/quiet hours/新鲜度/价值判定。

8.17.3 起不再做群聊静默判断：发送时机由价值判定（_timing_judge_ok）按内容相关性与
插入时机自主决定，近期有消息不再阻断调度。
"""

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

import src.chat.interest.service as service_module
import src.services.message_service as message_service_module
from src.chat.interest import ledger
from conftest import make_topic

NOW = datetime(2026, 12, 12, 16, 0, 0)

DOSSIER = {
    "facts": [
        {"bucket": "time", "text": "下场比赛 2026-12-14 20:00 vs y", "source_url": "u", "as_of": "2026-12-12"},
        {"bucket": "result", "text": "上一场 2:1 胜", "source_url": "u", "as_of": "2026-12-11"},
        {"bucket": "performance", "text": "选手 zz 近 3 场场均 25 分", "source_url": "u", "as_of": "2026-12-12"},
        {"bucket": "trivia", "text": "队内趣事一则", "source_url": "u"},  # 无日期常青知识
    ],
    "confidence": "high",
    "last_searched_at": NOW.isoformat(),
}


@pytest.fixture()
def svc(patch_db, patch_cfg):
    return service_module.InterestService()


def _patch_msgs(monkeypatch, human_in_3d=True):
    """活跃门（filter_mai，3 天窗）桩定；静默窗已移除，调度期仅此一处查消息。"""
    def fake_by_time(chat_id, start_time, end_time, limit=0, limit_mode="latest", filter_mai=False, **kw):
        return [SimpleNamespace()] if human_in_3d else []

    monkeypatch.setattr(message_service_module, "get_messages_by_time_in_chat", fake_by_time)


def test_recent_activity_not_blocking(svc, monkeypatch, patch_db, patch_cfg):
    """流内刚有消息（对话进行中）不再阻断调度——静默门已移除，时机交价值判定。"""
    make_topic("s1", dossier=DOSSIER, now=NOW)
    _patch_msgs(monkeypatch, human_in_3d=True)
    assert asyncio.run(svc._stream_share_blocked("s1", patch_cfg, NOW, str(NOW.date()))) is False


def test_dead_stream_still_blocked(svc, monkeypatch, patch_db, patch_cfg):
    make_topic("s1", dossier=DOSSIER, now=NOW)
    _patch_msgs(monkeypatch, human_in_3d=False)  # 死群门：3 天无群友消息仍阻断
    assert asyncio.run(svc._stream_share_blocked("s1", patch_cfg, NOW, str(NOW.date()))) is True


def test_no_dossier_blocks(patch_db, patch_cfg):
    make_topic("s1", dossier={}, now=NOW)
    assert ledger.pick_share_candidate("s1", patch_cfg, NOW) is None


def test_low_confidence_blocks(patch_db, patch_cfg):
    make_topic("s1", dossier={**DOSSIER, "confidence": "low"}, now=NOW)
    assert ledger.pick_share_candidate("s1", patch_cfg, NOW) is None


def test_stale_fact_skipped(patch_db, patch_cfg):
    """as_of 超 fact_max_age_days 的新闻类 fact 不参与轮换（12-17 分享 11-11 旧闻的生产实锤）。"""
    dossier = {
        "facts": [
            {"bucket": "time", "text": "旧赛程", "source_url": "", "as_of": "2026-11-11"},
            {"bucket": "result", "text": "旧赛果 2:1", "source_url": "", "as_of": "2026-11-11"},
            {"bucket": "trivia", "text": "常青趣事", "source_url": ""},
        ],
        "confidence": "high",
    }
    make_topic("s1", dossier=dossier, now=NOW)
    picked = ledger.pick_share_candidate("s1", patch_cfg, NOW)
    assert picked is not None and picked[1] == "trivia"  # 旧闻跳过，常青 bucket 保留


def test_news_fact_missing_as_of_not_picked(patch_db, patch_cfg):
    """新闻类 fact 缺可判定 as_of 按 fail-closed 跳过，不阻断常青 bucket。"""
    dossier = {
        "facts": [
            {"bucket": "result", "text": "无时点赛果", "source_url": ""},
            {"bucket": "trivia", "text": "常青趣事", "source_url": ""},
        ],
        "confidence": "high",
    }
    make_topic("s1", dossier=dossier, now=NOW)
    picked = ledger.pick_share_candidate("s1", patch_cfg, NOW)
    assert picked is not None and picked[1] == "trivia"


def test_all_facts_stale_blocks(patch_db, patch_cfg):
    dossier = {
        "facts": [
            {"bucket": "result", "text": "旧赛果", "source_url": "", "as_of": "2026-11-01"},
            {"bucket": "trivia", "text": "旧闻趣事", "source_url": "", "as_of": "2026-11-01"},
        ],
        "confidence": "high",
    }
    make_topic("s1", dossier=dossier, now=NOW)
    assert ledger.pick_share_candidate("s1", patch_cfg, NOW) is None  # 全过时 → 不分享，等例行刷新


def test_fact_max_age_days_knob(patch_db, patch_cfg):
    dossier = {
        "facts": [{"bucket": "result", "text": "赛果", "source_url": "", "as_of": "2026-11-22"}],
        "confidence": "high",
    }
    make_topic("s1", dossier=dossier, now=NOW)
    assert ledger.pick_share_candidate("s1", patch_cfg, NOW) is None  # 20 天 > 默认 14
    patch_cfg.fact_max_age_days = 30.0
    picked = ledger.pick_share_candidate("s1", patch_cfg, NOW)
    assert picked is not None and picked[1] == "result"  # 上限放宽后可分享


def test_bucket_rotation(patch_db, patch_cfg):
    consumed = [{"bucket": "time", "hash": __import__("hashlib").sha1(b"hash-x").hexdigest(), "at": NOW.isoformat()}]
    dossier = {
        "facts": [
            {"bucket": "time", "text": "hash-x", "source_url": "", "as_of": "2026-12-12"},
            {"bucket": "result", "text": "2:1", "source_url": "", "as_of": "2026-12-11"},
        ],
        "confidence": "high",
    }
    make_topic("s1", dossier=dossier, shared_buckets=consumed, now=NOW)
    picked = ledger.pick_share_candidate("s1", patch_cfg, NOW)
    assert picked is not None and picked[1] == "result"  # time 已消费 → 轮换到 result


def test_all_buckets_consumed_freezes(patch_db, patch_cfg):
    import hashlib
    facts = [
        {"bucket": "time", "text": "a时间"},
        {"bucket": "result", "text": "b结果"},
        {"bucket": "performance", "text": "c表现"},
        {"bucket": "trivia", "text": "d趣事"},
    ]
    consumed = [
        {"bucket": f["bucket"], "hash": hashlib.sha1(f["text"].encode()).hexdigest(), "at": NOW.isoformat()}
        for f in facts
    ]
    make_topic("s1", dossier={"facts": facts, "confidence": "high"}, shared_buckets=consumed, now=NOW)
    assert ledger.pick_share_candidate("s1", patch_cfg, NOW) is None  # 全消费 → 冻结


def test_stream_cooldown(svc, monkeypatch, patch_db, patch_cfg):
    make_topic("s1", dossier=DOSSIER, now=NOW)
    row = ledger.pick_share_candidate("s1", patch_cfg, NOW)
    ledger.commit_share(row[0].id, row[1], row[2]["text"], NOW - timedelta(hours=2))
    _patch_msgs(monkeypatch)
    assert asyncio.run(svc._stream_share_blocked("s1", patch_cfg, NOW, str(NOW.date()))) is True  # 2h < 6h 冷却


def test_daily_cap_per_stream(svc, monkeypatch, patch_db, patch_cfg):
    from src.chat.interest.clock import ledger_day
    today = str(ledger_day(NOW))
    ledger.add_daily_counter("s1", "share", today, patch_cfg.daily_share_cap_per_stream)
    _patch_msgs(monkeypatch)
    assert asyncio.run(svc._stream_share_blocked("s1", patch_cfg, NOW, today)) is True


def test_global_quota(svc, monkeypatch, patch_db, patch_cfg):
    from src.chat.interest.clock import ledger_day
    from src.chat.interest.constants import GLOBAL_STATE_KEY
    today = str(ledger_day(NOW))
    ledger.add_daily_counter(GLOBAL_STATE_KEY, "share", today, patch_cfg.daily_share_cap_global)
    _patch_msgs(monkeypatch)
    assert asyncio.run(svc._stream_share_blocked("s1", patch_cfg, NOW, today)) is True


def test_global_soft_fairness(svc, monkeypatch, patch_db, patch_cfg):
    from src.chat.interest.clock import ledger_day
    today = str(ledger_day(NOW))
    ledger.add_daily_counter("s1", "share", today, patch_cfg.daily_share_global_per_stream_max)
    _patch_msgs(monkeypatch)
    assert asyncio.run(svc._stream_share_blocked("s1", patch_cfg, NOW, today)) is True


def test_quiet_hours_in_window(svc, patch_db, patch_cfg):
    deep_night = NOW.replace(hour=2)
    assert service_module._in_quiet_hours(patch_cfg, deep_night) is True
    assert service_module._in_quiet_hours(patch_cfg, NOW) is False


def test_quiet_jitter_spread(patch_db, patch_cfg):
    values = {service_module._quiet_jitter_seconds(f"stream{i}") for i in range(20)}
    assert all(0 <= v <= service_module.QUIET_JITTER_MAX_MINUTES * 60 for v in values)
    assert len(values) > 5  # 按流散列分布（非扎堆同值）


def test_stream_active_gate(svc, monkeypatch, patch_db, patch_cfg):
    make_topic("s1", dossier=DOSSIER, now=NOW)

    def dead_stream(chat_id, start_time, end_time, limit=0, limit_mode="latest", filter_mai=False, **kw):
        return []  # 最近 3 天无群友消息

    monkeypatch.setattr(message_service_module, "get_messages_by_time_in_chat", dead_stream)
    assert asyncio.run(svc._stream_share_blocked("s1", patch_cfg, NOW, str(NOW.date()))) is True


def test_topic_freshness_and_backoff(patch_db, patch_cfg):
    make_topic("s1", now=NOW, last_seen_offset_days=3, dossier=DOSSIER)
    assert ledger.pick_share_candidate("s1", patch_cfg, NOW) is None  # 超 48h 新鲜度
    fresh = make_topic("s2", now=NOW, dossier=DOSSIER)
    ledger.set_share_backoff(fresh.id, NOW + timedelta(hours=1), "planner_abandon", NOW)
    assert ledger.pick_share_candidate("s2", patch_cfg, NOW) is None  # 退避期


def test_timing_judge_off_bypass(svc, monkeypatch, patch_db, patch_cfg):
    patch_cfg.timing_judge_enabled = False  # 8.17.3 起默认 True，关态须显式设
    called = {"n": 0}

    async def fake_llm(request):
        called["n"] += 1
        return SimpleNamespace(success=True, completion=SimpleNamespace(response='{"share": false}'))

    import src.services.llm_service as llm_service_module
    monkeypatch.setattr(llm_service_module, "generate", fake_llm)
    topic = make_topic("s1", dossier=DOSSIER, now=NOW)
    fact = {"bucket": "time", "text": "x", "as_of": "2026-12-12"}
    assert asyncio.run(svc._timing_judge_ok("s1", ledger.get_topic(topic.id), fact, NOW)) is True  # 关态旁路
    assert called["n"] == 0


def test_timing_judge_on_called(svc, monkeypatch, patch_db, patch_cfg):
    patch_cfg.timing_judge_enabled = True

    async def fake_llm(request):
        return SimpleNamespace(success=True, completion=SimpleNamespace(response='{"share": false, "reason": "r"}'))

    import src.services.llm_service as llm_service_module
    monkeypatch.setattr(llm_service_module, "generate", fake_llm)
    topic = make_topic("s1", dossier=DOSSIER, now=NOW)
    fact = {"bucket": "time", "text": "x", "as_of": "2026-12-12"}
    assert asyncio.run(svc._timing_judge_ok("s1", ledger.get_topic(topic.id), fact, NOW)) is False


def test_multi_topic_priority_order(patch_db, patch_cfg):
    cand = make_topic("s1", title="候选", dossier=DOSSIER, now=NOW)
    longterm = make_topic("s1", title="长期", status="longterm", dossier=DOSSIER, now=NOW)
    picked = ledger.pick_share_candidate("s1", patch_cfg, NOW)
    assert picked[0].id == longterm.id > cand.id or picked[0].id == longterm.id  # longterm 优先


def test_direct_streak_limit_blocks(svc, monkeypatch, patch_db, patch_cfg):
    from src.chat.interest.clock import ledger_day
    today = str(ledger_day(NOW))
    state = ledger.get_stream_state("s1")
    state.direct_fallback_streak = patch_cfg.direct_fallback_streak_limit
    state.share_date = today
    ledger.save_stream_state(state)
    _patch_msgs(monkeypatch)
    assert asyncio.run(svc._stream_share_blocked("s1", patch_cfg, NOW, today)) is True
