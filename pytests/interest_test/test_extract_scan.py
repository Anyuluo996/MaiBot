"""提取扫描（设计 §4.1）：解析/水位/预算/洗牌/配额。"""

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

import src.chat.interest.extractor as extractor
import src.services.llm_service as llm_service_module
import src.services.message_service as message_service_module
from src.chat.interest import ledger
from conftest import make_stream

NOW = datetime(2026, 12, 12, 10, 0, 0)


def _stub_llm(monkeypatch, response='{"topics": []}', counter=None):
    async def fake_llm(request):
        if counter is not None:
            counter["n"] = counter.get("n", 0) + 1
        return SimpleNamespace(success=True, completion=SimpleNamespace(response=response), error=None)

    monkeypatch.setattr(llm_service_module, "generate", fake_llm)


def _stub_chat(monkeypatch, messages=None, text="fake chat"):
    monkeypatch.setattr(extractor, "_fetch_window", lambda *a, **k: list(messages or []))
    monkeypatch.setattr(message_service_module, "build_readable_messages", lambda *a, **k: text)


def test_parse_topics_formats():
    plain = '{"topics": [{"title": "a"}]}'
    assert extractor._parse_topics(plain) == [{"title": "a"}]
    assert extractor._parse_topics("```json\n" + plain + "\n```") == [{"title": "a"}]
    assert extractor._parse_topics("不是json") is None
    assert extractor._parse_topics('{"topics": "oops"}') is None
    assert extractor._parse_topics("") is None


def test_delta_new_topics(patch_db, cfg, monkeypatch):
    make_stream("s1")
    captured = {}
    _stub_llm(monkeypatch, response=(
        '{"topics": [{"title": "xxx比赛", "category": "match", "keywords": ["x", "y"], "context_summary": "s"}]}'
    ), counter=captured)
    _stub_chat(monkeypatch, messages=[SimpleNamespace(timestamp=NOW - timedelta(minutes=5))])
    service = SimpleNamespace(get_config=lambda: cfg)
    asyncio.run(extractor.run_extract_stage(service, NOW))
    from sqlmodel import select
    with ledger.get_db_session() as session:
        rows = session.exec(select(ledger.InterestTopic)).all()
    assert len(rows) == 1 and rows[0].title == "xxx比赛"
    assert captured["n"] == 1


def test_delta_invalid_json_skips(patch_db, cfg, monkeypatch):
    make_stream("s1")
    counter = {"n": 0}
    _stub_llm(monkeypatch, response="完全不是 JSON", counter=counter)
    _stub_chat(monkeypatch, messages=[SimpleNamespace(timestamp=NOW)])
    service = SimpleNamespace(get_config=lambda: cfg)
    asyncio.run(extractor.run_extract_stage(service, NOW))
    assert counter["n"] == 1
    from sqlmodel import select
    with ledger.get_db_session() as session:
        assert session.exec(select(ledger.InterestTopic)).all() == []


def test_incremental_watermark(patch_db, cfg, monkeypatch):
    make_stream("s1")
    seen_windows = []

    def fake_fetch(sid, start, end):
        seen_windows.append((start, end))
        return [SimpleNamespace(timestamp=datetime.fromtimestamp(start) + timedelta(minutes=5))]

    monkeypatch.setattr(extractor, "_fetch_window", fake_fetch)
    _stub_llm(monkeypatch)
    monkeypatch.setattr(message_service_module, "build_readable_messages", lambda *a, **k: "x")
    service = SimpleNamespace(get_config=lambda: cfg)
    asyncio.run(extractor.run_extract_stage(service, NOW))
    asyncio.run(extractor.run_extract_stage(service, NOW + timedelta(minutes=65)))
    assert len(seen_windows) == 2
    assert seen_windows[1][0] > seen_windows[0][0]  # 水位推进，下轮只取增量


def test_watermark_cap_200(patch_db, cfg, monkeypatch):
    make_stream("s1")
    oldest = NOW - timedelta(hours=2)
    batch = [SimpleNamespace(timestamp=oldest + timedelta(seconds=i)) for i in range(200)]
    monkeypatch.setattr(extractor, "_fetch_window", lambda *a, **k: batch)
    _stub_llm(monkeypatch)
    monkeypatch.setattr(message_service_module, "build_readable_messages", lambda *a, **k: "x")
    service = SimpleNamespace(get_config=lambda: cfg)
    asyncio.run(extractor.run_extract_stage(service, NOW))
    state = ledger.get_stream_state("s1")
    # 水位单调推进取 max：截断窗回退到陈旧地板（now-1h），窗内已取消息靠合并去重幂等
    assert state.last_covered_time == pytest.approx(NOW.timestamp() - 3600)


def test_budget_gate(patch_db, cfg, monkeypatch):
    from src.chat.interest.clock import ledger_day
    from src.chat.interest.constants import GLOBAL_STATE_KEY
    today = str(ledger_day(NOW))
    ledger.add_daily_counter(GLOBAL_STATE_KEY, "extract", today, cfg.extract_daily_budget)
    counter = {"n": 0}
    _stub_llm(monkeypatch, counter=counter)
    service = SimpleNamespace(get_config=lambda: cfg)
    asyncio.run(extractor.run_extract_stage(service, NOW))
    assert counter["n"] == 0  # 预算耗尽零 LLM 调用


def test_min_interval_per_stream(patch_db, cfg, monkeypatch):
    make_stream("s1")
    state = ledger.get_stream_state("s1")
    state.last_extract_at = NOW - timedelta(minutes=10)
    ledger.save_stream_state(state)
    counter = {"n": 0}
    _stub_llm(monkeypatch, counter=counter)
    service = SimpleNamespace(get_config=lambda: cfg)
    asyncio.run(extractor.run_extract_stage(service, NOW))
    assert counter["n"] == 0


def test_per_stream_extract_quota(patch_db, cfg, monkeypatch):
    make_stream("s1")
    from src.chat.interest.clock import ledger_day
    today = str(ledger_day(NOW))
    ledger.add_daily_counter("s1", "extract", today, cfg.extract_per_stream_daily_quota)
    counter = {"n": 0}
    _stub_llm(monkeypatch, counter=counter)
    service = SimpleNamespace(get_config=lambda: cfg)
    asyncio.run(extractor.run_extract_stage(service, NOW))
    assert counter["n"] == 0


def test_stream_enum_daily_rotation(patch_db, cfg):
    from src.common.database.database_model import ChatSession
    with ledger.get_db_session() as session:
        for i in range(5):
            session.add(ChatSession(session_id=f"g{i}", platform="qq", group_id=f"g{i}"))
    streams_a = extractor.select_streams(cfg, NOW)
    streams_b = extractor.select_streams(cfg, NOW + timedelta(hours=3))
    assert sorted(streams_a) == [f"g{i}" for i in range(5)]
    assert streams_a == streams_b  # 同日确定性洗牌


def test_whitelist_filter(patch_db, cfg):
    from src.common.database.database_model import ChatSession
    with ledger.get_db_session() as session:
        session.add(ChatSession(session_id="in_group", platform="qq", group_id="in_group"))
        session.add(ChatSession(session_id="out_group", platform="qq", group_id="out_group"))
    cfg.groups = ["in_group"]
    assert extractor.select_streams(cfg, NOW) == ["in_group"]


def test_no_signal_no_extract(patch_db, cfg, monkeypatch):
    make_stream("s1")
    _stub_llm(monkeypatch)
    _stub_chat(monkeypatch, text="寒暄内容")
    service = SimpleNamespace(get_config=lambda: cfg)
    asyncio.run(extractor.run_extract_stage(service, NOW))
    from sqlmodel import select
    with ledger.get_db_session() as session:
        assert session.exec(select(ledger.InterestTopic)).all() == []
