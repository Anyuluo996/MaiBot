"""事件账本 journal（设计 §4.9 观测面）：落盘格式/轮转/旁路容错/async 入口。

账本是旁路设施：任何写入失败都不得向主链路抛异常。
"""

import asyncio
import json
import os
from datetime import datetime

import src.chat.interest.journal as journal
from conftest import read_journal


def test_record_line_format(journal_path):
    journal.record("extract_done", "s1", messages=12, created=1, merged=0)
    lines = read_journal(journal_path)
    assert len(lines) == 1
    event = lines[0]
    datetime.fromisoformat(event["ts"])  # ts 可解析
    assert event["kind"] == "extract_done"
    assert event["stream"] == "s1"
    assert event["messages"] == 12 and event["created"] == 1 and event["merged"] == 0


def test_record_no_stream_omits_key(journal_path):
    journal.record("global_event")
    event = read_journal(journal_path)[0]
    assert event["kind"] == "global_event"
    assert "stream" not in event


def test_record_non_serializable_fallback(journal_path):
    journal.record("odd", "s1", payload=object())  # default=str 兜底
    event = read_journal(journal_path)[0]
    assert isinstance(event["payload"], str) and event["payload"]


def test_record_failure_no_raise(tmp_path, monkeypatch):
    monkeypatch.setattr(journal, "JOURNAL_PATH", str(tmp_path / "missing_dir" / "j.jsonl"))
    journal.record("boom", "s1")  # 目录不存在：吞异常仅 WARNING，不向主链路抛


def test_record_rotation(journal_path, monkeypatch):
    monkeypatch.setattr(journal, "JOURNAL_ROTATE_BYTES", 200)
    with open(journal_path, "w", encoding="utf-8") as f:
        f.write(json.dumps({"old": "x" * 300}) + "\n")
    journal.record("after_rotate", "s1")
    with open(journal_path + ".1", encoding="utf-8") as f:
        assert "old" in f.read()  # 旧文件整代轮转为 .1
    events = read_journal(journal_path)
    assert len(events) == 1
    assert events[0]["kind"] == "after_rotate" and events[0]["stream"] == "s1"


def test_record_append_only_no_rotate_below_limit(journal_path):
    journal.record("a", "s1")
    journal.record("b", "s1")
    assert [e["kind"] for e in read_journal(journal_path)] == ["a", "b"]  # 追加写
    assert not os.path.exists(journal_path + ".1")


def test_record_async_writes_via_thread(journal_path):
    asyncio.run(journal.record_async("share_delivered", "s1", mode="direct"))
    event = read_journal(journal_path)[0]
    assert event["kind"] == "share_delivered"
    assert event["stream"] == "s1" and event["mode"] == "direct"
