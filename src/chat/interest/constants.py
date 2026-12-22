"""兴趣分享模块的代码常量（设计文档 §4.8「代码常量」区，docs/内容驱动主动消息-设计方案.md）。

数值不设配置键；调整须同步设计文档。
"""

LOG_PREFIX = "[interest]"
"""日志统一前缀。"""

SOURCE_KIND = "interest_share"
"""enqueue_internal_task 的 source_kind 固定字面量（出站通知匹配与 WebUI 筛别依赖）。"""

GLOBAL_STATE_KEY = "__global__"
"""InterestStreamState 表中全局计数单行的主键。"""

QUIET_JITTER_MAX_MINUTES = 60.0
"""quiet hours 结束顺延的 jitter 上限（按流确定性散列）。"""

RESULT_CARD_GRACE_HOURS = 2.0
"""赛果卡错过补跑宽限（P1 投递面）。"""

SEARCH_BACKOFF_BASE_MINUTES = 30.0
"""搜索/消化失败的指数退避基数。"""

SEARCH_BACKOFF_MAX_MINUTES = 6 * 60.0
"""搜索/消化失败退避上限。"""

SEARCH_FAIL_SUSPEND_THRESHOLD = 3
"""连续失败多少次后 ERROR 并当日不再重试。"""

SEARCH_RECENT_WINDOW_SECONDS = 5 * 60
"""last_searched_at 距今小于该窗口时，并发第二路直接复用刚刷档案（per-topic 互斥短路）。"""

CONSUME_ANCHOR_MIN = 2
"""出站文本须命中的 fact 锚点 token 数下限。"""

CONSUME_WINDOW_EXTEND_MINUTES = 5.0
"""锚定失败时消费窗顺延一次的延长量。"""

CONSUME_WINDOW_EXTEND_LIMIT = 1
"""消费窗最多顺延次数。"""

SHARE_TEXT_SNIPPET_LEN = 10
"""fact 无锚点 token 时的全文包含兜底匹配长度。"""

EXTRACT_WINDOW_CAP = 200
"""单次提取取数上限，超出推水位余量下轮。"""

MAX_TOPICS_PER_EXTRACT = 5
"""单次提取最多入池话题数（取 LLM 输出顺序即信号强度前 N），防低质话题挤占搜索预算。"""

WATERMARK_STALE_HOURS = 24.0
"""重启后水位陈旧阈值：超过则推到 now-1h，陈旧增量不回放。"""

DAY_BOUNDARY_SHIFT_HOURS = 5
"""自然日切日偏移：05:00 切日（seen_days/日配额/日预算统一走该边界）。"""

EXPIRED_ROW_RETENTION_DAYS = 7
"""expired 行保留天数后清理。"""

TOPIC_TITLE_MAX = 20
"""话题标题字数上限。"""

SUMMARY_MAX = 60
"""context_summary 与 fact.text 字数上限。"""

TOPIC_CATEGORIES = ("match", "game", "show", "product", "person", "event", "other")
"""提取允许的话题类别枚举。"""

FACT_BUCKETS = ("time", "result", "performance", "trivia")
"""参与分享角度轮换的语义 bucket。"""

ALL_FACT_BUCKETS = ("time", "result", "performance", "trivia", "other")
"""fact.bucket 全枚举（other 仅入档案，不参与轮换）。"""

SHARE_ROTATION_BUCKETS = FACT_BUCKETS

DATE_REQUIRED_BUCKETS = ("time", "result", "performance")
"""新闻类 bucket：as_of 必填（来源无可判定日期则不收录/不分享，时效 fail-closed）；
trivia/other 无日期属常青知识，不受此限。"""

AS_OF_FORMAT = "%Y-%m-%d"
"""fact.as_of 的严格日期格式。"""

EVENT_TIME_FORMAT = "%Y-%m-%d %H:%M"
"""upcoming_events.at 的严格格式。"""

EVENT_DEDUP_REPLACE_MINUTES = 30.0
"""同 kind pending 预约：新 at 与旧差小于该值忽略，否则替换。"""

CONFIDENCE_LEVELS = ("high", "medium", "low")
"""档案互证置信枚举；low 不分享。"""
