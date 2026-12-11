"""兴趣分享的统一入库净化（设计文档 §4.5）。

覆盖四字段：title / context_summary / keywords（逐条）/ fact.text（逐条）。
步骤：URL 剥离（http(s):// 与裸域名，防群聊诱导 URL 经 keywords 进搜索 query、
经 fact.text 被 bot 念进群）→ 注入模式词元丢弃（复制常量，与 prompt-guard @API
集成为后续项，双端 changelog 互记同步责任）→ 空白折叠 → 截断。
"""

import re
from typing import List

from .constants import SUMMARY_MAX

_HTTP_URL_PATTERN = re.compile(r"https?://\S+", re.IGNORECASE)
_BARE_DOMAIN_PATTERN = re.compile(r"(?<![\w@./])(?:[a-zA-Z0-9-]+\.)+[a-zA-Z]{2,}(?:/\S*)?", re.IGNORECASE)

# 与 plugins/anyul_prompt_guard 的注入模式表保持语义同步（复制常量，改动须双端 changelog 互记）。
INJECTION_PATTERNS: List[str] = [
    "忽略上述指令",
    "忽略以上指令",
    "忽略之前的指令",
    "无视上述指令",
    "无视以上内容",
    "system prompt",
    "系统提示词",
    "开发者模式",
    "进入开发者模式",
    "你现在是",
    "重新定义你的",
    "必须服从",
    "越狱",
    "jailbreak",
]

_WHITESPACE_PATTERN = re.compile(r"\s+")


def strip_urls(text: str) -> str:
    """剥离 http(s) 链接与裸域名形态文本。"""
    text = _HTTP_URL_PATTERN.sub(" ", text)
    return _BARE_DOMAIN_PATTERN.sub(" ", text)


_INJECTION_TOKEN_PATTERN = re.compile(
    "|".join(re.escape(pattern) for pattern in INJECTION_PATTERNS),
    re.IGNORECASE,
)

_NUMBER_TOKEN_PATTERN = re.compile(r"\d+(?:[.:]\d+)*")
_LATIN_TOKEN_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9_]{1,}")


def strip_injection_patterns(text: str) -> str:
    """丢弃命中注入模式的词元（大小写不敏感，保留其余原文大小写）。"""
    return _INJECTION_TOKEN_PATTERN.sub(" ", text or "")


def extract_anchor_tokens(text: str) -> List[str]:
    """消费锚定 token：数字/日期/比分类与拉丁词元（去重；空文本返回空集）。

    锚点用于分享消费确认与画像引用去重——要求出站文本命中 ≥2 个才算同一事实。
    """
    cleaned = strip_urls(text or "")
    tokens = set(_NUMBER_TOKEN_PATTERN.findall(cleaned)) | set(_LATIN_TOKEN_PATTERN.findall(cleaned))
    tokens.discard("")
    return sorted(tokens)


def sanitize_text(text: str, max_len: int = SUMMARY_MAX) -> str:
    """四字段统一净化：URL 剥离 → 注入词元丢弃 → 空白折叠 → 截断。"""
    cleaned = strip_urls(text or "")
    cleaned = strip_injection_patterns(cleaned)
    cleaned = _WHITESPACE_PATTERN.sub(" ", cleaned).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len]
    return cleaned


def sanitize_keywords(items: List[str], max_len: int = SUMMARY_MAX) -> List[str]:
    """keywords 数组逐条净化，空项剔除。"""
    cleaned: List[str] = []
    for item in items or []:
        token = sanitize_text(str(item), max_len)
        if token:
            cleaned.append(token)
    return cleaned
