"""EmojiTags 归一化测试：VLM 超发标签保序截断 / 去重 / 上下限保留。"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from src.emoji_system.semantic_match import EmojiTags


def test_overlong_tags_truncated_in_order() -> None:
    """VLM 偶发超发（>5 个互异标签）时保序截断，不再触发硬校验拒收。"""
    tags = EmojiTags.model_validate(
        {"emotion_tags": ["喜", "怒", "哀", "惧", "惊", "疑"], "content_tags": ["猫", "狗", "鸟", "鱼", "兔", "鼠"]}
    )
    assert tags.emotion_tags == ["喜", "怒", "哀", "惧", "惊"]
    assert tags.content_tags == ["猫", "狗", "鸟", "鱼", "兔"]


def test_duplicated_tags_deduped_before_truncation() -> None:
    """重复标签先去重再截断，去重后不足上限不误伤。"""
    tags = EmojiTags.model_validate({"emotion_tags": [], "content_tags": ["猫", "猫", " 捂脸 ", ""]})
    assert tags.content_tags == ["猫", "捂脸"]


def test_exactly_five_tags_untouched() -> None:
    tags = EmojiTags.model_validate({"emotion_tags": ["喜", "怒", "哀", "惧", "惊"], "content_tags": ["a", "b", "c", "d", "e"]})
    assert len(tags.emotion_tags) == 5
    assert len(tags.content_tags) == 5


def test_empty_content_tags_still_rejected() -> None:
    """截断只发生在超发方向，content_tags 的 min_length=1 硬约束保持不变。"""
    with pytest.raises(ValidationError):
        EmojiTags.model_validate({"emotion_tags": [], "content_tags": []})
