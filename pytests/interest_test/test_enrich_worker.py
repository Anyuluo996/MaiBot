"""增强 worker（设计 §4.2/§4.2.1）：校验/预约/退避/选序/互斥/预算。"""

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace


import src.chat.interest.enrich as enrich
import src.services.llm_service as llm_service_module
from src.chat.interest import ledger
from conftest import make_topic, read_journal

NOW = datetime(2026, 12, 12, 10, 0, 0)

GOOD_DIGEST = (
    '{"facts": ['
    '{"bucket": "time", "text": "下场比赛 2026-12-14 20:00 vs yyy", "source_url": "u", "as_of": "2026-12-12"},'
    '{"bucket": "result", "text": "上一场 2:1 胜", "source_url": "u2", "as_of": "2026-12-11"}], '
    '"upcoming_events": [{"at": "2026-12-14 20:00", "kind": "match_start", "note": "vs y"}], '
    '"confidence": "high"}'
)


def _make_service(cfg):
    return SimpleNamespace(get_config=lambda: cfg, enrich_inflight=set())


def _stub_llm(monkeypatch, response=GOOD_DIGEST, counter=None, fail=False):
    async def fake_llm(request):
        if counter is not None:
            counter["n"] += 1
        if fail:
            return SimpleNamespace(success=False, completion=SimpleNamespace(response=""), error="boom")
        return SimpleNamespace(success=True, completion=SimpleNamespace(response=response), error=None)

    monkeypatch.setattr(llm_service_module, "generate", fake_llm)


def _stub_backend(monkeypatch, ok=True, search_calls=None):
    class FakeBackend:
        async def search(self, query, max_results, timeout):
            if search_calls is not None:
                search_calls.append(query)
            if not ok:
                raise enrich.SearchError("boom")
            return SimpleNamespace(results_text="trace header\n1. hit", hit_count=1, meta={"backend": "plugin"})

        async def fetch(self, url, timeout):
            return "page"

    monkeypatch.setattr(enrich, "build_backend", lambda name: FakeBackend())


# --- validate_digest ---

def test_digest_parses_facts():
    facts, events, confidence, warnings = enrich.validate_digest(GOOD_DIGEST)
    assert [f["bucket"] for f in facts] == ["time", "result"]
    assert facts[0]["source_url"] == "u"
    assert confidence == "high" and events and not warnings


def test_digest_bucket_enum_drop():
    raw = '{"facts": [{"bucket": "alien", "text": "x"}, {"bucket": "result", "text": "2:1", "as_of": "2026-12-11"}], "confidence": "high"}'
    facts, _, _, warnings = enrich.validate_digest(raw)
    assert [f["bucket"] for f in facts] == ["result"]
    assert any("非法 bucket" in w for w in warnings)


def test_digest_text_truncated_and_url_stripped():
    import json as _json

    raw = _json.dumps(
        {"facts": [{"bucket": "trivia", "text": "看 https://evil.com/pw " + "长" * 100}], "confidence": "high"},
        ensure_ascii=False,
    )
    facts, _, _, _ = enrich.validate_digest(raw)
    assert facts and "http" not in facts[0]["text"] and len(facts[0]["text"]) <= 60


def test_confidence_missing_is_low():
    raw = '{"facts": [{"bucket": "result", "text": "2:1"}]}'
    _, _, confidence, warnings = enrich.validate_digest(raw)
    assert confidence == "low" and warnings  # fail-closed 分享侧


def test_digest_news_fact_without_as_of_dropped():
    # 新闻类 bucket 缺可判定时点 fail-closed 不收录；trivia 无日期属常青知识保留
    raw = (
        '{"facts": ['
        '{"bucket": "result", "text": "旧赛果 2:1"},'
        '{"bucket": "trivia", "text": "常青趣事"}], "confidence": "high"}'
    )
    facts, _, _, warnings = enrich.validate_digest(raw)
    assert [f["bucket"] for f in facts] == ["trivia"]
    assert any("无可判定时点" in w for w in warnings)


def test_digest_as_of_normalized():
    raw = (
        '{"facts": ['
        '{"bucket": "trivia", "text": "带时间戳的趣事", "as_of": "2026-12-11T08:00:00Z"},'
        '{"bucket": "trivia", "text": "日期非法的趣事", "as_of": "未知"}], "confidence": "high"}'
    )
    facts, _, _, warnings = enrich.validate_digest(raw)
    assert facts[0]["as_of"] == "2026-12-11"  # 前 10 字符规整为严格日期
    assert facts[1]["as_of"] == "" and any("as_of 非日期" in w for w in warnings)


def test_digest_invalid_json_no_commit(patch_db, cfg, monkeypatch):
    row = make_topic("s1", now=NOW)
    _stub_llm(monkeypatch, response="完全不是 JSON")
    _stub_backend(monkeypatch, ok=True)
    asyncio.run(enrich.run_enrich_stage(_make_service(cfg), NOW))
    assert ledger.parse_dossier(ledger.get_topic(row.id)).get("facts") is None  # 不落半截数据


# --- 事件预约校验 ---

def test_upcoming_event_parsed(patch_db, cfg):
    events, warnings = enrich.validate_events(
        [{"at": "2026-12-14 20:00", "kind": "match_start", "note": "vs y"}],
        [{"bucket": "time", "text": "下场比赛 2026-12-14 20:00 vs yyy"}],
        [], NOW, 2,
    )
    assert events and events[0]["status"] == "pending" and not warnings


def test_upcoming_event_unparsable():
    events, warnings = enrich.validate_events(
        [{"at": "明天晚上八点", "kind": "match_start"}],
        [{"bucket": "time", "text": "明天有比赛"}], [], NOW, 2,
    )
    assert events == [] and any("格式非法" in w for w in warnings)


def test_upcoming_event_cross_validate():
    events, warnings = enrich.validate_events(
        [{"at": "2026-12-20 20:00", "kind": "match_start"}],  # 幻觉日期（time fact 只含 12-14）
        [{"bucket": "time", "text": "下场比赛 2026-12-14 20:00"}], [], NOW, 2,
    )
    assert events == [] and any("交叉验证" in w for w in warnings)


def test_upcoming_event_stale_dropped():
    events, _ = enrich.validate_events(
        [{"at": "2026-12-01 20:00", "kind": "match_start"}],
        [{"bucket": "time", "text": "2026-12-01 有比赛"}], [], NOW, 2,
    )
    assert events == []


def test_upcoming_event_limit_and_dedup():
    base = [{"bucket": "time", "text": "2026-12-14 a"}, {"bucket": "time", "text": "2026-12-16 b"},
            {"bucket": "time", "text": "2026-12-18 c"}]
    events, warnings = enrich.validate_events(
        [{"at": "2026-12-14 20:00", "kind": "k1"}, {"at": "2026-12-16 20:00", "kind": "k2"},
         {"at": "2026-12-18 20:00", "kind": "k3"}],
        base, [], NOW, 2,
    )
    assert len(events) == 2 and events[0]["at"] < events[1]["at"]  # 取最早保留
    # 同 kind：<30min 忽略；≥30min 替换
    existing = [{"at": "2026-12-14 20:00", "kind": "match_start", "status": "pending"}]
    same, _ = enrich.validate_events(
        [{"at": "2026-12-14 20:10", "kind": "match_start"}], base, existing, NOW, 2)
    assert same[0]["at"] == "2026-12-14 20:00"  # 忽略新事件（保留旧预约原文）
    moved, warnings = enrich.validate_events(
        [{"at": "2026-12-14 23:00", "kind": "match_start"}], base, existing, NOW, 2)
    assert moved[0]["at"] == "2026-12-14T23:00:00" and any("预约替换" in w for w in warnings)


def test_timezone_unregistered_event():
    # digest 层面：无 at 字段/非法来源不登记 —— 由 validate_events 的格式校验兜住（见 unparsable 用例）
    facts, events, _, warnings = enrich.validate_digest(
        '{"facts": [{"bucket": "time", "text": "开赛时间未定", "as_of": "2026-12-12"}], '
        '"upcoming_events": [], "confidence": "high"}'
    )
    assert events == [] and facts


# --- worker 运行面 ---

def test_search_invocation_and_budget(patch_db, cfg, monkeypatch):
    row = make_topic("s1", now=NOW, dossier={})  # dossier 空 → 首次建档
    search_calls = []
    _stub_backend(monkeypatch, ok=True, search_calls=search_calls)
    _stub_llm(monkeypatch)
    asyncio.run(enrich.run_enrich_stage(_make_service(cfg), NOW))
    assert search_calls and "某比赛" in search_calls[0] and "赛程" in search_calls[0]
    dossier = ledger.parse_dossier(ledger.get_topic(row.id))
    assert dossier["confidence"] == "high" and dossier["last_searched_at"]


def test_search_fail_backoff(patch_db, cfg, monkeypatch):
    row = make_topic("s1", now=NOW, dossier={})
    _stub_backend(monkeypatch, ok=False)
    _stub_llm(monkeypatch)
    asyncio.run(enrich.run_enrich_stage(_make_service(cfg), NOW))
    backoff = ledger.parse_dossier(ledger.get_topic(row.id))["backoff"]
    assert backoff["count"] == 1 and backoff["next_at"]  # 30min 退避


def test_consecutive_fail_day_stop(patch_db, cfg, monkeypatch):
    row = make_topic("s1", now=NOW, dossier={"backoff": {"count": 2, "next_at": ""}})
    print("DEBUG seeded:", ledger.get_topic(row.id).dossier)
    cands = ledger.select_enrich_candidates(cfg, NOW)
    print("DEBUG cands:", [(t.id, p) for t, p in cands])
    _stub_backend(monkeypatch, ok=False)
    _stub_llm(monkeypatch)
    asyncio.run(enrich.run_enrich_stage(_make_service(cfg), NOW))
    print("DEBUG final:", ledger.get_topic(row.id).dossier)
    backoff = ledger.parse_dossier(ledger.get_topic(row.id))["backoff"]
    assert backoff["count"] >= 3 and backoff["next_at"] == ""  # 当日停（next_at 空）


def test_search_mutex_shortcircuit(patch_db, cfg, monkeypatch):
    dossier = {"last_searched_at": (NOW - timedelta(minutes=2)).isoformat()}
    make_topic("s1", now=NOW, dossier=dossier)
    candidates = ledger.select_enrich_candidates(cfg, NOW)
    assert candidates == []  # <5min 刚刷过 → 复用短路


def test_search_budget_exhausted(patch_db, cfg, monkeypatch):
    from src.chat.interest.clock import ledger_day
    from src.chat.interest.constants import GLOBAL_STATE_KEY
    today = str(ledger_day(NOW))
    ledger.add_daily_counter(GLOBAL_STATE_KEY, "search", today, cfg.search_daily_budget)
    search_calls = []
    _stub_backend(monkeypatch, ok=True, search_calls=search_calls)
    make_topic("s1", now=NOW, dossier={})
    asyncio.run(enrich.run_enrich_stage(_make_service(cfg), NOW))
    assert search_calls == []  # 预算耗尽零搜索


def test_digest_daily_budget(patch_db, cfg, monkeypatch):
    from src.chat.interest.clock import ledger_day
    from src.chat.interest.constants import GLOBAL_STATE_KEY
    today = str(ledger_day(NOW))
    ledger.add_daily_counter(GLOBAL_STATE_KEY, "digest", today, cfg.digest_daily_budget)
    llm_counter = {"n": 0}
    _stub_backend(monkeypatch, ok=True)
    _stub_llm(monkeypatch, counter=llm_counter)
    make_topic("s1", now=NOW, dossier={})
    asyncio.run(enrich.run_enrich_stage(_make_service(cfg), NOW))
    assert llm_counter["n"] == 0  # 消化预算独立计数


def test_budget_exhausted_midloop_journal_event(patch_db, cfg, monkeypatch, journal_path):
    """回归（生产 478 期实锤）：循环中途预算耗尽 → budget_exhausted 账本事件。

    旧实现 record_async("budget_exhausted", kind=limited, ...) 与位置参数 kind 撞名，
    TypeError 炸掉整个 tick 的增强阶段（护栏兜住但当轮零消化）。
    """

    from src.chat.interest.clock import ledger_day
    from src.chat.interest.constants import GLOBAL_STATE_KEY
    today = str(ledger_day(NOW))
    ledger.add_daily_counter(GLOBAL_STATE_KEY, "search", today, cfg.search_daily_budget - 1)
    _stub_backend(monkeypatch, ok=True)
    _stub_llm(monkeypatch)
    make_topic("s1", "话题甲", now=NOW, dossier={})
    make_topic("s1", "话题乙", now=NOW, dossier={})
    asyncio.run(enrich.run_enrich_stage(_make_service(cfg), NOW))
    events = [e for e in read_journal(journal_path) if e["kind"] == "budget_exhausted"]
    assert events and events[0]["budget"] == "search" and events[0]["remaining"] == 2


def test_refresh_schedule(patch_db, cfg):
    stale_search = (NOW - timedelta(hours=13)).isoformat()
    cand = make_topic("s1", now=NOW, dossier={"last_searched_at": stale_search})
    longterm_fresh = make_topic(
        "s2", status="longterm", now=NOW,
        dossier={"last_searched_at": (NOW - timedelta(hours=25)).isoformat()},
    )
    longterm_stale_seen = make_topic(
        "s3", status="longterm", now=NOW, last_seen_offset_days=3,
        dossier={"last_searched_at": (NOW - timedelta(hours=25)).isoformat()},
    )
    picked = {t.id for t, _ in ledger.select_enrich_candidates(cfg, NOW)}
    assert cand.id in picked          # candidate 12h 到期
    assert longterm_fresh.id in picked  # longterm 24h 到期（可分享期）
    assert longterm_stale_seen.id not in picked  # last_seen >48h 不例行刷新（三档活跃度门）


def test_selection_order_and_boost(patch_db, cfg):
    fresh_unbuilt = make_topic("s1", title="新鲜未建档", now=NOW, dossier={})
    old_unbuilt = make_topic("s2", title="陈旧未建档", now=NOW, last_seen_offset_days=3, dossier={})
    built = make_topic(
        "s3", title="已建档待刷新", now=NOW,
        dossier={"last_searched_at": (NOW - timedelta(hours=30)).isoformat(),
                 "facts": [{"bucket": "trivia", "text": "该话题已有档案事实"}]},
    )
    picked = ledger.select_enrich_candidates(cfg, NOW)
    ids = [t.id for t, _ in picked]
    assert ids[0] == old_unbuilt.id  # >48h 未建档保底插队（0 档最优先）
    assert set(ids) == {fresh_unbuilt.id, old_unbuilt.id, built.id}
    priorities = {t.id: p for t, p in picked}
    assert priorities[old_unbuilt.id] == 0
    assert priorities[fresh_unbuilt.id] == 1
    assert priorities[built.id] == 4  # 例行刷新垫底
