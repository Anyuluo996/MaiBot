"""Maisaka 文本与消息片段适配工具。"""

from copy import deepcopy
from datetime import datetime
from typing import Optional

import re

from src.chat.utils.utils import is_bot_self
from src.common.data_models.message_component_data_model import (
    AtComponent,
    EmojiComponent,
    FileComponent,
    ImageComponent,
    MessageSequence,
    ReplyComponent,
    TextComponent,
    VoiceComponent,
)
from src.config.config import global_config
from src.maisaka.context.message_id_alias import to_display_message_id
from src.maisaka.scenes.prompting import localized_text

SPEAKER_PREFIX_PATTERN = re.compile(
    r"^(?:(?P<timestamp>\d{2}:\d{2}:\d{2}))?(?:\[msg_id:(?P<message_id>[^\]]+)\])?\[(?P<speaker>[^\]]+)\](?P<content>.*)$",
    re.DOTALL,
)


def format_speaker_content(
    speaker_name: str,
    content: str,
    timestamp: Optional[datetime] = None,
    message_id: Optional[str] = None,
) -> str:
    """将可见文本格式化为带说话人前缀的样式。"""

    time_prefix = timestamp.strftime("%H:%M:%S") if timestamp is not None else ""
    message_id_prefix = f"[msg_id:{to_display_message_id(message_id)}]" if message_id else ""
    return f"{time_prefix}{message_id_prefix}[{speaker_name}]{content}"


def parse_speaker_content(content: str) -> tuple[Optional[str], str]:
    """解析形如 `[speaker]message` 的可见文本。"""

    match = SPEAKER_PREFIX_PATTERN.match(content or "")
    if not match:
        return None, content or ""
    return match.group("speaker"), match.group("content")


def clone_message_sequence(message_sequence: MessageSequence) -> MessageSequence:
    """复制消息片段序列。"""

    return MessageSequence([deepcopy(component) for component in message_sequence.components])


def self_speaker_label(bot_name: str) -> str:
    """自身发言的说话人标记，与回复模板「标注 {bot_name}(你) 的发言是你自己的发言」一致。"""

    return localized_text(
        {
            "zh-CN": f"{bot_name}(你)",
            "en-US": f"{bot_name}(you)",
            "ja-JP": f"{bot_name}(あなた)",
            "ru-RU": f"{bot_name}(вы)",
            "fr-FR": f"{bot_name}(vous)",
        }
    )


def render_at_component_text(component: AtComponent, platform: Optional[str] = None) -> str:
    """将 AtComponent 渲染为文本；@ 指向自身时按「{bot_name}(你)」惯例标注。

    被@目标的群名片与 bot 昵称不一致时（如群名片「叠姐米孝子混血」、昵称「岸宝」），
    不标注会被模型当成第三方群友。
    """

    if platform and is_bot_self(platform, component.target_user_id):
        bot_nickname = global_config.bot.nickname.strip()
        if bot_nickname:
            return f"@{self_speaker_label(bot_nickname)}".strip()
    target_name = component.target_user_cardname or component.target_user_nickname or component.target_user_id
    return f"@{target_name}".strip()


def _render_voice_component_text(component: VoiceComponent) -> str:
    """将 VoiceComponent 渲染为文本。"""

    normalized_content = component.content.strip()
    if normalized_content:
        return normalized_content
    return "[语音消息]"


def build_visible_text_from_sequence(message_sequence: MessageSequence, *, platform: Optional[str] = None) -> str:
    """从消息片段序列提取可见文本。"""

    parts: list[str] = []
    pending_reply_body_prefix = False

    def append_visible_part(text: str) -> None:
        nonlocal pending_reply_body_prefix
        if not text:
            return
        if pending_reply_body_prefix:
            parts.append(f"\n[发言内容]{text}")
            pending_reply_body_prefix = False
            return
        parts.append(text)

    for component in message_sequence.components:
        if isinstance(component, TextComponent):
            match = SPEAKER_PREFIX_PATTERN.match(component.text or "")
            if not match:
                append_visible_part(component.text)
                continue

            normalized_parts: list[str] = []
            if match.group("timestamp"):
                normalized_parts.append(match.group("timestamp"))
            message_id = match.group("message_id")
            if message_id:
                normalized_parts.append(f"[msg_id:{to_display_message_id(message_id)}]")
            normalized_parts.append(f"[{match.group('speaker')}]")
            normalized_parts.append(match.group("content"))
            append_visible_part("".join(normalized_parts))
            continue

        if isinstance(component, EmojiComponent):
            append_visible_part(component.content.strip() or "[表情包]")
            continue

        if isinstance(component, ImageComponent):
            append_visible_part(component.content.strip() or "[图片，识别中.....]")
            continue

        if isinstance(component, VoiceComponent):
            append_visible_part(_render_voice_component_text(component))
            continue

        if isinstance(component, FileComponent):
            append_visible_part(component.to_plain_text())
            continue

        if isinstance(component, AtComponent):
            append_visible_part(render_at_component_text(component, platform))
            continue

        if isinstance(component, ReplyComponent):
            target_message_id = component.target_message_id.strip()
            if target_message_id:
                parts.append(f"[引用消息]{to_display_message_id(target_message_id)}")
                pending_reply_body_prefix = True

    return "".join(parts)
