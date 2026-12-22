"""兴趣分享测试基建：tmp sqlite + get_db_session 注入 + 可控时钟 + 配置桥桩。

自包含：不依赖宿主 config/真实 DB/真实 LLM/真实网络（对齐设计文档 §7.1）。
"""

import contextlib
import json
import uuid
from datetime import datetime, timedelta
from typing import Dict, Optional

import pytest
from sqlalchemy import create_engine
from sqlmodel import Session, SQLModel

import src.chat.interest.clock as interest_clock
import src.chat.interest.journal as interest_journal
import src.chat.interest.ledger as interest_ledger
import src.chat.interest.service as interest_service_module
from src.common.database.database_model import InterestStreamState, InterestTopic  # noqa: F401 注册表
from src.config.official_configs import InterestShareConfig


class FakeClock:
    """可控时钟：interest_clock.now 指向 self.current，advance 推进。"""

    def __init__(self, start: datetime):
        self.current = start

    def advance(self, **kwargs) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


@pytest.fixture()
def fake_now(monkeypatch) -> FakeClock:
    clock = FakeClock(datetime(2026, 12, 12, 10, 0, 0))
    monkeypatch.setattr(interest_clock, "now", lambda: clock.current)
    return clock


@pytest.fixture()
def patch_db(tmp_path, monkeypatch):
    """tmp sqlite 引擎 + create_all 全部表 + ledger.get_db_session 注入。"""
    engine = create_engine(f"sqlite:///{tmp_path / 'interest_test.db'}")
    SQLModel.metadata.create_all(engine)

    @contextlib.contextmanager
    def fake_get_db_session(*args, **kwargs):
        with Session(engine, expire_on_commit=False) as session:
            yield session
            session.commit()

    monkeypatch.setattr(interest_ledger, "get_db_session", fake_get_db_session)
    return engine


@pytest.fixture()
def cfg() -> InterestShareConfig:
    return InterestShareConfig(enabled=True)


@pytest.fixture()
def patch_cfg(monkeypatch, cfg):
    """配置桥注入；返回可变覆盖函数（测试里直接改 cfg 字段即可）。"""
    monkeypatch.setattr(interest_service_module, "get_config", lambda: cfg)
    return cfg


@pytest.fixture()
def fresh_service() -> "interest_service_module.InterestService":
    """全新服务实例（不共用单例状态；notify 路径的测试显式挂回单例）。"""
    return interest_service_module.InterestService()


@pytest.fixture(autouse=True)
def journal_path(tmp_path, monkeypatch):
    """事件账本重定向到 tmp：测试零写真实 data/ 目录；返回路径供断言读取。"""
    path = str(tmp_path / "interest_events.jsonl")
    monkeypatch.setattr(interest_journal, "JOURNAL_PATH", path)
    return path


@pytest.fixture(autouse=True)
def _reset_singleton():
    """防单例串状态。"""
    singleton = interest_service_module.interest_service
    inflight: Dict = singleton.inflight
    inflight.clear()
    singleton.postshare.clear()
    singleton.enrich_inflight.clear()
    yield
    inflight.clear()
    singleton.postshare.clear()
    singleton.enrich_inflight.clear()


def read_journal(path: str) -> list:
    """读账本全部事件行（JSON 解码；文件不存在返回空列表）。"""
    try:
        with open(path, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]
    except OSError:
        return []


def make_stream(session_id: str) -> None:
    """写一条 ChatSession 行（提取/分享阶段的流枚举数据源）。"""
    from src.common.database.database_model import ChatSession

    with interest_ledger.get_db_session() as session:
        session.add(ChatSession(session_id=session_id, platform="qq", group_id=session_id))


def make_topic(session_id: str, title: str = "某比赛", *, status: str = "candidate",
               seen_days: int = 1, last_seen_offset_days: float = 0.0, now: Optional[datetime] = None,
               dossier: Optional[dict] = None, keywords=("比赛", "赛程"), shared_buckets=()):
    """测试用台账行工厂（直接构造入台账表）。"""
    now = now or datetime(2026, 12, 12, 10, 0, 0)
    row = InterestTopic(
        id=f"it_{uuid.uuid4().hex[:12]}",
        chat_id=session_id,
        title=title,
        category="match",
        keywords=json.dumps(list(keywords), ensure_ascii=False),
        context_summary="群友在问谁赢面大",
        interest_signals="提问",
        status=status,
        seen_days=seen_days,
        first_seen_at=now - timedelta(days=last_seen_offset_days),
        last_seen_at=now - timedelta(days=last_seen_offset_days),
        dossier=json.dumps(dossier, ensure_ascii=False) if dossier else "",
        shared_buckets=json.dumps(list(shared_buckets), ensure_ascii=False),
    )
    with interest_ledger.get_db_session() as session:
        session.add(row)
    return row
