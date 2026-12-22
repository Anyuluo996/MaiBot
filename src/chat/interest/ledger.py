"""兴趣话题台账的同步 DB 操作层。

全部函数为同步实现（SQLite + get_db_session 惯例），服务循环负责 asyncio.to_thread
包裹；测试可直接同步调用并注入 tmp 引擎。
"""

import hashlib
import json
import uuid
from datetime import date, datetime
from typing import Dict, List, Optional, Tuple

from sqlmodel import select

from . import journal
from .clock import ledger_day
from .constants import (
    AS_OF_FORMAT,
    DATE_REQUIRED_BUCKETS,
    EXPIRED_ROW_RETENTION_DAYS,
    FACT_BUCKETS,
    SEARCH_RECENT_WINDOW_SECONDS,
    SUMMARY_MAX,
    TOPIC_CATEGORIES,
    TOPIC_TITLE_MAX,
)
from .purify import sanitize_keywords, sanitize_text
from src.common.database.database import get_db_session
from src.common.database.database_model import ChatSession, InterestStreamState, InterestTopic
from src.common.logger import get_logger
from src.config.official_configs import InterestShareConfig

logger = get_logger("interest_ledger")

LOG_TAG = "interest"


# ---------------------------------------------------------------------------
# JSON 小工具
# ---------------------------------------------------------------------------

def _loads(text: str, default):
    try:
        return json.loads(text) if text else default
    except (TypeError, ValueError):
        return default


def _dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def get_topic(topic_id: str) -> Optional[InterestTopic]:
    with get_db_session() as session:
        return session.get(InterestTopic, topic_id)


def parse_dossier(topic: InterestTopic) -> Dict:
    return _loads(topic.dossier, {})


def dossier_facts(topic: InterestTopic) -> List[Dict]:
    return parse_dossier(topic).get("facts", []) or []


def dossier_confidence(topic: InterestTopic) -> str:
    return str(parse_dossier(topic).get("confidence", "low"))


def consumed_bucket_texts(topic: InterestTopic) -> List[Dict]:
    return _loads(topic.shared_buckets, []) or []


# TODO(P1 预约卡投递): 设计 §6 事件预约主动跟进启用本读取入口（当前 P0 仅解析落库）
def pending_events(topic: InterestTopic) -> List[Dict]:
    return [
        event
        for event in (parse_dossier(topic).get("upcoming_events", []) or [])
        if event.get("status", "pending") == "pending"
    ]


def _text_hash(text: str) -> str:
    return hashlib.sha1((text or "").encode("utf-8")).hexdigest()


def parse_as_of(value: str) -> Optional[date]:
    """fact.as_of 严格 YYYY-MM-DD 解析（取前 10 字符）；非法/缺失返回 None。"""
    text = (value or "").strip()[:10]
    try:
        return datetime.strptime(text, AS_OF_FORMAT).date()
    except ValueError:
        return None


def fact_is_stale(fact: Dict, now: datetime, max_age_days: float) -> bool:
    """fact 时效判定：as_of 距今超过 max_age_days 过时；新闻类 bucket 缺可解析 as_of
    一律按过时（fail-closed，等例行刷新重覆盖）；trivia/other 无日期属常青知识不判过时。
    生产实锤：无限暖暖话题曾把 as_of=2026-11-11 的知乎讨论在 12-17 当新闻分享。"""
    as_of = parse_as_of(str(fact.get("as_of", "")))
    if as_of is None:
        return str(fact.get("bucket", "")) in DATE_REQUIRED_BUCKETS
    return (now.date() - as_of).days > max_age_days


def _unconsumed_rotation_bucket(topic: InterestTopic, cfg: InterestShareConfig, now: datetime) -> Optional[Tuple[str, Dict]]:
    """角度轮换取未消费且未过时的 bucket；「新 fact」判定 = text hash 与该 bucket 已消费集合均不同。"""
    consumed_pairs = {
        (entry.get("bucket", ""), entry.get("hash", ""))
        for entry in consumed_bucket_texts(topic)
    }
    for bucket in FACT_BUCKETS:
        for fact in dossier_facts(topic):
            if fact.get("bucket") != bucket:
                continue
            if (bucket, _text_hash(str(fact.get("text", "")))) in consumed_pairs:
                continue
            if fact_is_stale(fact, now, cfg.fact_max_age_days):
                continue
            return bucket, fact
    return None


# ---------------------------------------------------------------------------
# 流状态（提取水位 / 配额计数）
# ---------------------------------------------------------------------------

def get_stream_state(session_id: str) -> InterestStreamState:
    with get_db_session() as session:
        state = session.exec(
            select(InterestStreamState).where(InterestStreamState.session_id == session_id)
        ).first()
        if state is None:
            state = InterestStreamState(session_id=session_id)
            session.add(state)
        return state


def save_stream_state(state: InterestStreamState) -> None:
    with get_db_session() as session:
        session.add(state)


_COUNTER_FIELDS = {
    "extract": ("extract_count_today", "extract_date"),
    "search": ("search_count_today", "search_date"),
    "digest": ("digest_count_today", "digest_date"),
    "share": ("share_count_today", "share_date"),
}


def get_daily_counter(scope: str, kind: str, today: str) -> int:
    """读取日计数（scope=会话 ID 或 GLOBAL_STATE_KEY；kind=extract/search/digest/share），日期不匹配视为 0。"""
    count_field, date_field = _COUNTER_FIELDS[kind]
    with get_db_session() as session:
        state = session.exec(
            select(InterestStreamState).where(InterestStreamState.session_id == scope)
        ).first()
        if state is None:
            return 0
        return getattr(state, count_field) if getattr(state, date_field) == today else 0


def add_daily_counter(scope: str, kind: str, today: str, delta: int) -> None:
    """累加日计数；负值用于放弃回滚。跨日自动复位。"""
    count_field, date_field = _COUNTER_FIELDS[kind]
    with get_db_session() as session:
        state = session.exec(
            select(InterestStreamState).where(InterestStreamState.session_id == scope)
        ).first()
        if state is None:
            state = InterestStreamState(session_id=scope)
            session.add(state)
        if getattr(state, date_field) != today:
            setattr(state, date_field, today)
            setattr(state, count_field, 0)
        setattr(state, count_field, max(0, getattr(state, count_field) + delta))
        session.add(state)


# ---------------------------------------------------------------------------
# 提取增量应用（合并规则）
# ---------------------------------------------------------------------------

def _keyword_overlap(keywords_a: List[str], keywords_b: List[str]) -> int:
    set_a = {kw.strip().lower() for kw in keywords_a if kw.strip()}
    set_b = {kw.strip().lower() for kw in keywords_b if kw.strip()}
    return len(set_a & set_b)


def _is_similar(topic: InterestTopic, title: str, keywords: List[str]) -> bool:
    if topic.title.strip() == title.strip():
        return True
    return _keyword_overlap(_loads(topic.keywords, []), keywords) >= 2


def apply_extract_delta(session_id: str, topics_payload: List[Dict], now: datetime) -> Tuple[int, int]:
    """应用提取 delta，返回 (新建数, 合并数)。

    合并规则：与现存 open 话题（candidate/longterm/archived）相似 → 同日 bump、跨日
    seen_days+1；相似命中 7 天内 expired 行 → 复活为 candidate（保留 dossier，重置计时）；
    否则新建 candidate。所有入库文本过统一净化；非法 category 丢弃该条并 WARNING。
    """
    created = 0
    merged = 0
    with get_db_session() as session:
        rows: List[InterestTopic] = list(
            session.exec(select(InterestTopic).where(InterestTopic.chat_id == session_id)).all()
        )
        for payload in topics_payload:
            title = sanitize_text(str(payload.get("title", "")), TOPIC_TITLE_MAX)
            category = str(payload.get("category", "other")).strip()
            if not title:
                continue
            if category not in TOPIC_CATEGORIES:
                logger.warning(f"{LOG_TAG} 非法 category，丢弃该话题: {category}")
                continue
            keywords = sanitize_keywords([str(kw) for kw in (payload.get("keywords") or [])])
            summary = sanitize_text(str(payload.get("context_summary", "")), SUMMARY_MAX)
            signals = sanitize_text(str(payload.get("interest_signals", "")), 32)

            target: Optional[InterestTopic] = None
            revived = False
            for row in rows:
                if row.status in ("candidate", "longterm", "archived") and _is_similar(row, title, keywords):
                    target = row
                    break
            if target is None:
                for row in rows:
                    if row.status != "expired":
                        continue
                    if (now - row.last_seen_at).days > EXPIRED_ROW_RETENTION_DAYS:
                        continue
                    if _is_similar(row, title, keywords):
                        target = row
                        revived = True
                        break
            if target is None:
                # 入池门槛（防低质话题挤占搜索预算）：新建必须有可搜索 keywords 与上下文
                # summary；merge 不受限（老话题 bump seen 不依赖两者）
                if not keywords or not summary:
                    logger.info(
                        f"{LOG_TAG} 话题入池拦截（keywords/summary 缺失）: stream={session_id} "
                        f"title={title} keywords={bool(keywords)} summary={bool(summary)}"
                    )
                    journal.record(
                        "topic_rejected", session_id, title=title,
                        reason="keywords_empty" if not keywords else "summary_empty",
                    )
                    continue
                row = InterestTopic(
                    id=f"it_{uuid.uuid4().hex[:12]}",
                    chat_id=session_id,
                    title=title,
                    category=category,
                    keywords=_dumps(keywords),
                    context_summary=summary,
                    interest_signals=signals,
                    status="candidate",
                    first_seen_at=now,
                    last_seen_at=now,
                )
                session.add(row)
                rows.append(row)
                journal.record("topic_created", session_id, topic_id=row.id, title=title, category=category)
                created += 1
                continue

            merged += 1
            if revived:
                # 复活重置计时：seen_days=1 且跳过本次跨日 bump（旧 last_seen 与今天必不同日）
                target.status = "candidate"
                target.seen_days = 1
                target.seen_count += 1
                target.first_seen_at = now
            elif target.status == "archived":
                target.status = "longterm"  # archived 复活：保持 longterm（画像语义）
            elif ledger_day(target.last_seen_at) == ledger_day(now):
                target.seen_count += 1
            else:
                target.seen_days += 1
                target.seen_count += 1
            target.last_seen_at = now
            target.updated_at = now  # 状态变更/合并时间锚点（清理保留期以它计）
            if summary:
                target.context_summary = summary
            if keywords:
                target.keywords = _dumps(keywords)
            if signals:
                target.interest_signals = signals
            session.add(target)
    return created, merged


# ---------------------------------------------------------------------------
# 生命周期转移与清理
# ---------------------------------------------------------------------------

def promote_and_decay(cfg: InterestShareConfig, now: datetime) -> None:
    """candidate 过期/晋升、longterm 衰减（ledger 级转移；画像注入为 P1 面）。"""
    with get_db_session() as session:
        rows = session.exec(select(InterestTopic)).all()
        for row in rows:
            if row.status == "candidate":
                if (now - row.last_seen_at).days >= cfg.candidate_ttl_days:
                    row.status = "expired"
                    row.updated_at = now  # 保留期锚点：expired 7 天内可复活
                    session.add(row)
                elif row.seen_days >= cfg.promote_days:
                    row.status = "longterm"
                    row.updated_at = now
                    session.add(row)
            elif row.status == "longterm":
                if (now - row.last_seen_at).days >= cfg.longterm_silent_days:
                    row.status = "archived"
                    row.updated_at = now  # archived archive_days 保留期锚点
                    session.add(row)


def cleanup_rows(cfg: InterestShareConfig, now: datetime) -> None:
    """expired 行保留 7 天、archived 行保留 archive_days 后物理删除。"""
    with get_db_session() as session:
        rows = session.exec(select(InterestTopic)).all()
        removed = 0
        for row in rows:
            if row.status == "expired" and (now - row.updated_at).days >= EXPIRED_ROW_RETENTION_DAYS:
                session.delete(row)
                removed += 1
            elif row.status == "archived" and (now - row.updated_at).days >= cfg.archive_days:
                session.delete(row)
                removed += 1
        if removed:
            logger.info(f"{LOG_TAG} 台账清理终态行 {removed} 条")


# ---------------------------------------------------------------------------
# 增强面
# ---------------------------------------------------------------------------

def select_enrich_candidates(cfg: InterestShareConfig, now: datetime) -> List[Tuple[InterestTopic, int]]:
    """worker 选序四档（返回 (topic, priority)，priority 小者优先，同级 last_seen 降序）。

    ① 从未建档 candidate（判据=dossier 无 facts）→ ④ 已建档例行刷新（仅 last_seen ≤48h 可分享期）；
    ② 分享前刷新 / ③ 赛果卡强制刷新为调用面优先级，不在本函数排队。
    per-topic 互斥短路：last_searched_at 距今 <5min 直接跳过（复用刚刷档案）；
    退避期（backoff.next_at 未到）跳过。
    """
    candidates: List[Tuple[InterestTopic, int]] = []
    with get_db_session() as session:
        rows = session.exec(
            select(InterestTopic).where(InterestTopic.status.in_(["candidate", "longterm"]))
        ).all()
        for row in rows:
            dossier = parse_dossier(row)
            last_searched = _parse_iso(dossier.get("last_searched_at"))
            if last_searched is not None and (now - last_searched).total_seconds() < SEARCH_RECENT_WINDOW_SECONDS:
                continue
            backoff = dossier.get("backoff", {}) or {}
            next_at = _parse_iso(backoff.get("next_at"))
            if next_at is not None and next_at > now:
                continue
            if next_at is None and int(backoff.get("count", 0)) >= 3:
                continue  # 连败当日停：next_at 为空即当日不再重试
            fresh = (now - row.last_seen_at).total_seconds() <= cfg.topic_fresh_hours * 3600
            if not dossier_facts(row) and row.status == "candidate":
                # candidate 从未建档（判据=无 facts，防 touch 写入 last_searched_at 后误判已建档）：
                # 建档档（正常 1；排队 >48h 仍无档案保底插 0，防饿不压新话题常档）；
                # longterm 无 facts 视为档案丢失，回落 fresh 门例行刷新档
                queued_hours = (now - row.first_seen_at).total_seconds() / 3600
                candidates.append((row, 0 if queued_hours > 48 else 1))
            elif fresh:
                interval_hours = (
                    cfg.longterm_refresh_hours if row.status == "longterm" else cfg.candidate_refresh_hours
                )
                if last_searched is None or (now - last_searched).total_seconds() >= interval_hours * 3600:
                    candidates.append((row, 4))
    candidates.sort(key=lambda pair: (pair[1], -pair[0].last_seen_at.timestamp()))
    return candidates


def _parse_iso(value) -> Optional[datetime]:
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def touch_search_started(topic_id: str, now: datetime) -> None:
    """发起搜索**前**写入 last_searched_at（并发第二路见 <5min 即复用短路，防双花预算）。"""
    with get_db_session() as session:
        row = session.get(InterestTopic, topic_id)
        if row is None:
            return
        dossier = _loads(row.dossier, {})
        dossier["last_searched_at"] = now.isoformat()
        row.dossier = _dumps(dossier)
        row.updated_at = now
        session.add(row)


def commit_dossier(topic_id: str, dossier: Dict, now: datetime) -> None:
    """提交消化后的档案（backoff 计数清零）。"""
    with get_db_session() as session:
        row = session.get(InterestTopic, topic_id)
        if row is None:
            return
        existing = _loads(row.dossier, {})
        existing.update(dossier)
        existing["last_searched_at"] = now.isoformat()
        existing["backoff"] = {"count": 0, "next_at": ""}
        row.dossier = _dumps(existing)
        row.updated_at = now
        session.add(row)


def set_search_backoff(topic_id: str, count: int, next_at: Optional[datetime], now: datetime) -> None:
    """失败退避：count 达阈值且 next_at 为当日终 → 当日停；next_at=None 表示当日停。"""
    with get_db_session() as session:
        row = session.get(InterestTopic, topic_id)
        if row is None:
            return
        dossier = _loads(row.dossier, {})
        dossier["backoff"] = {"count": count, "next_at": next_at.isoformat() if next_at else ""}
        dossier.setdefault("last_searched_at", now.isoformat())
        row.dossier = _dumps(dossier)
        row.updated_at = now
        session.add(row)


# ---------------------------------------------------------------------------
# 分享面
# ---------------------------------------------------------------------------

def pick_share_candidate(session_id: str, cfg: InterestShareConfig, now: datetime) -> Optional[Tuple[InterestTopic, str, Dict]]:
    """按排序选一个可分享话题，返回 (topic, bucket, fact) 或 None。

    ledger 级门：dossier 就绪、confidence ≥ medium、未消费且未过时 bucket（新 fact 规则 +
    fact_max_age_days 时效门）、share_backoff_until、话题新鲜度。排序：longterm 优先 >
    last_seen 降序 > 无响应优先。
    """
    with get_db_session() as session:
        rows = session.exec(
            select(InterestTopic).where(
                InterestTopic.chat_id == session_id,
                InterestTopic.status.in_(["candidate", "longterm"]),
            )
        ).all()

    eligible: List[Tuple[InterestTopic, str, Dict]] = []
    today = ledger_day(now)
    for row in rows:
        if row.share_backoff_until is not None and row.share_backoff_until > now:
            continue
        if (now - row.last_seen_at).total_seconds() > cfg.topic_fresh_hours * 3600:
            continue
        if (not row.responded) and row.last_shared_at is not None and ledger_day(row.last_shared_at) == today:
            continue  # 无响应话题当日不再进候选（设计 §4.4）
        facts = dossier_facts(row)
        if not facts:
            continue
        if dossier_confidence(row) not in ("high", "medium"):
            continue
        hit = _unconsumed_rotation_bucket(row, cfg, now)
        if hit is None:
            continue
        eligible.append((row, hit[0], hit[1]))

    if not eligible:
        return None
    eligible.sort(
        key=lambda triple: (
            0 if triple[0].status == "longterm" else 1,
            -triple[0].last_seen_at.timestamp(),
            0 if triple[0].responded else 1,  # 有响应历史优先，无响应降级
        )
    )
    return eligible[0]


def commit_share(topic_id: str, bucket: str, fact_text: str, now: datetime) -> None:
    """消费确认：bucket 入 shared_buckets（text hash 幂等）、last_shared_at、responded 复位。"""
    with get_db_session() as session:
        row = session.get(InterestTopic, topic_id)
        if row is None:
            return
        consumed = _loads(row.shared_buckets, []) or []
        text_hash = _text_hash(fact_text)
        if not any(c.get("bucket") == bucket and c.get("hash") == text_hash for c in consumed):
            consumed.append({"bucket": bucket, "hash": text_hash, "at": now.isoformat()})
        row.shared_buckets = _dumps(consumed)
        row.last_shared_at = now
        row.responded = False
        row.updated_at = now
        session.add(row)


def get_stream_last_shared_at(session_id: str) -> Optional[datetime]:
    """流级最近一次出站/分享时间（冷却共账）。

    取 max(本流话题 last_shared_at 最大值, 流级 last_outbound_at)——后者由发送成功
    内部通知写入，覆盖 scheduler 等插件发言（防早安窗 + 分享连击）。
    """
    with get_db_session() as session:
        rows = session.exec(
            select(InterestTopic).where(InterestTopic.chat_id == session_id)
        ).all()
    shared = [row.last_shared_at for row in rows if row.last_shared_at is not None]
    candidates = shared + [get_stream_outbound_at(session_id)]
    timed = [value for value in candidates if value is not None]
    return max(timed) if timed else None


def list_chat_session_ids() -> List[str]:
    """群聊流 session_id（提取阶段的流枚举数据源；设计 §1.3 不做私聊，group_id 为空的私聊过滤）。"""
    with get_db_session() as session:
        rows = session.exec(
            select(ChatSession.session_id).where(ChatSession.group_id.is_not(None))
        ).all()
    return [row for row in rows if row]


def list_open_topic_lines(session_id: str) -> str:
    """本流 open 话题的「标题 | 状态」行列表（注入提取 prompt，防 LLM 命名漂移重复建档）。"""
    with get_db_session() as session:
        rows = session.exec(
            select(InterestTopic).where(InterestTopic.chat_id == session_id)
        ).all()
    lines = [f"{row.title} | {row.status}" for row in rows if row.status in ("candidate", "longterm")]
    return "\n".join(lines[:20])


def record_outbound(session_id: str, now: datetime) -> None:
    """记录流级最近出站时间（scheduler 等插件发言共账，供冷却读取）。"""
    state = get_stream_state(session_id)
    state.last_outbound_at = now
    save_stream_state(state)


def get_stream_outbound_at(session_id: str) -> Optional[datetime]:
    state = get_stream_state(session_id)
    return state.last_outbound_at


def set_share_backoff(topic_id: str, until: Optional[datetime], reason: str, now: datetime) -> None:
    with get_db_session() as session:
        row = session.get(InterestTopic, topic_id)
        if row is None:
            return
        row.share_backoff_until = until
        row.share_backoff_reason = (reason or "")[:32]
        row.updated_at = now
        session.add(row)


def mark_responded(topic_id: str, responded: bool, now: datetime) -> None:
    with get_db_session() as session:
        row = session.get(InterestTopic, topic_id)
        if row is None:
            return
        row.responded = responded
        row.updated_at = now
        session.add(row)
