"""发言者身份与出站正文测试：自己的发言按账号识别，出站正文不混入被引用原话。"""

from __future__ import annotations

from datetime import datetime
from typing import List, Optional, Sequence
import asyncio

import pytest

from src.chat.message_receive.chat_manager import BotChatSession
from src.chat.message_receive.message import SessionMessage
from src.chat.replyer import reply_prompt
from src.chat.replyer.maisaka_generator_base import BaseMaisakaReplyGenerator
from src.common.data_models.mai_message_data_model import GroupInfo, MessageInfo, UserInfo
from src.common.data_models.message_component_data_model import (
    AtComponent,
    MessageSequence,
    ReplyComponent,
    StandardMessageComponents,
    TextComponent,
)
from src.config.config import global_config
from src.maisaka.builtin_tool import reply
from src.maisaka.context import message_adapter, planner_messages
from src.maisaka.context.history import build_session_message_visible_text
from src.maisaka.context.message_adapter import render_at_component_text
from src.maisaka.context.messages import SessionBackedMessage
from src.maisaka.reasoning_engine import MaisakaReasoningEngine
from src.maisaka.scenes import prompting as scene_prompting
from src.services import send_service

BOT_ID = "10000"
BOT_NAME = global_config.bot.nickname
NOW = datetime(2026, 11, 29, 12, 0, 0)
REACTION_NOTICE = "[事件-群消息表情回应] 三花~ 对消息(ID:1)表达了 [赞]"


def _is_bot_account(platform: str, user_id: str) -> bool:
    return user_id == BOT_ID


@pytest.fixture(autouse=True)
def bot_accounts(monkeypatch: pytest.MonkeyPatch) -> None:
    """只把 BOT_ID 视为本实例的 Bot 账号。"""

    monkeypatch.setattr(planner_messages, "is_bot_self", _is_bot_account)
    monkeypatch.setattr(reply_prompt, "is_bot_self", _is_bot_account)
    monkeypatch.setattr(message_adapter, "is_bot_self", _is_bot_account)


def make_message(
    user_id: str,
    nickname: str,
    *,
    cardname: Optional[str] = None,
    is_group: bool = True,
    message_id: str = "m1",
    components: Sequence[StandardMessageComponents] = (TextComponent("吃了"),),
) -> SessionMessage:
    message = SessionMessage(message_id=message_id, timestamp=NOW, platform="qq")
    message.session_id = "group-session"
    message.message_info = MessageInfo(
        user_info=UserInfo(user_id=user_id, user_nickname=nickname, user_cardname=cardname),
        group_info=GroupInfo(group_id="20001", group_name="测试群") if is_group else None,
    )
    message.raw_message = MessageSequence(list(components))
    return message


def history_message(
    original: SessionMessage, source_kind: str = "user"
) -> SessionBackedMessage:
    return SessionBackedMessage(
        raw_message=MessageSequence(list(original.raw_message.components)),
        visible_text="",
        timestamp=original.timestamp,
        message_id=original.message_id,
        original_message=original,
        source_kind=source_kind,
    )


def test_outbound_plain_text_excludes_quoted_original() -> None:
    message = make_message(BOT_ID, BOT_NAME, components=[
        ReplyComponent(
            target_message_id="q1", target_message_content="吃了吗",
            target_message_sender_id="u1", target_message_sender_nickname="路人",
        ),
        AtComponent("u1", target_user_nickname="路人"),
        TextComponent(" "),
        TextComponent("吃了"),
    ])

    assert send_service._build_processed_plain_text(message) == "@路人 吃了"


def test_prepare_message_keeps_own_text_for_quote_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    session = BotChatSession(
        session_id="group-session", platform="qq", group_id="20001", group_name="", account_id=BOT_ID
    )
    monkeypatch.setitem(send_service._chat_manager.sessions, session.session_id, session)
    monkeypatch.setattr(send_service, "get_bot_account", lambda platform, account_id: account_id)
    quoted = make_message("u1", "路人", message_id="q1")
    message = send_service._build_outbound_session_message(
        MessageSequence([TextComponent("吃了")]),
        session.session_id,
        processed_plain_text="[引用消息]q1\n[发言内容]吃了",
    )

    asyncio.run(send_service._prepare_message_for_platform_io(
        message, typing=False, set_reply=True, reply_message_id="q1", reply_message=quoted,
    ))

    assert message is not None
    assert message.processed_plain_text == "吃了"
    reply_component = message.raw_message.components[0]
    assert isinstance(reply_component, ReplyComponent)
    assert reply_component.target_message_id == "q1"
    assert reply_component.target_message_sender_id == "u1"


def test_planner_prefix_marks_bot_account_message() -> None:
    prefix = planner_messages.build_planner_user_prefix_from_session_message(make_message(BOT_ID, BOT_NAME))

    assert 'is_self_message="true"' in prefix


def test_planner_prefix_does_not_mark_user_named_like_bot() -> None:
    prefix = planner_messages.build_planner_user_prefix_from_session_message(make_message("u9", BOT_NAME))

    assert 'is_self_message="true"' not in prefix


def test_reply_line_labels_bot_message_by_account() -> None:
    generator = object.__new__(BaseMaisakaReplyGenerator)
    message = history_message(make_message(BOT_ID, BOT_NAME), source_kind="plugin_send")

    line = generator._render_reply_history_line(message, {})

    assert line.endswith(f"{BOT_NAME}(你)说：吃了")


def test_reply_line_keeps_user_named_like_bot_as_other() -> None:
    generator = object.__new__(BaseMaisakaReplyGenerator)
    message = history_message(make_message("u9", BOT_NAME))

    line = generator._render_reply_history_line(message, {})

    assert f"{BOT_NAME}(你)" not in line
    assert line.endswith(f"{BOT_NAME}（群友）说：吃了")


@pytest.mark.parametrize("is_group, label", [(True, "（群友）"), (False, "（对方）")])
def test_reply_line_bounds_name_ending_with_ni(is_group: bool, label: str) -> None:
    generator = object.__new__(BaseMaisakaReplyGenerator)
    message = history_message(make_message("u2", "林夕你", is_group=is_group))

    line = generator._render_reply_history_line(message, {})

    assert line.endswith(f"林夕你{label}说：吃了")


def test_reply_line_keeps_ordinary_name_unchanged() -> None:
    generator = object.__new__(BaseMaisakaReplyGenerator)
    message = history_message(make_message("u3", "祀意", cardname="肆月的谎言"))

    line = generator._render_reply_history_line(message, {})

    assert line.endswith("肆月的谎言说：吃了")


def test_reply_reference_labels_bot_target_in_history_as_self() -> None:
    generator = object.__new__(BaseMaisakaReplyGenerator)
    target = history_message(make_message(BOT_ID, BOT_NAME, message_id="q1"), source_kind="guided_reply")
    quoting = history_message(make_message("u1", "路人", message_id="m2", components=[
        ReplyComponent(target_message_id="q1"), TextComponent("呢"),
    ]))

    line = generator._render_reply_history_line(quoting, {"q1": target})

    assert f"路人[回复了{BOT_NAME}(你)的消息: 吃了] 说：呢" in line


def test_reply_reference_labels_bot_target_outside_history_as_self() -> None:
    generator = object.__new__(BaseMaisakaReplyGenerator)
    quoting = history_message(make_message("u1", "路人", message_id="m2", components=[
        ReplyComponent(
            target_message_id="old", target_message_content="吃了",
            target_message_sender_id=BOT_ID, target_message_sender_nickname=BOT_NAME,
        ),
        TextComponent("呢"),
    ]))

    line = generator._render_reply_history_line(quoting, {})

    assert f"路人[回复了{BOT_NAME}(你)的消息: 吃了] 说：呢" in line


def test_reply_reference_keeps_user_target_name() -> None:
    generator = object.__new__(BaseMaisakaReplyGenerator)
    target = history_message(make_message("u3", "祀意", message_id="q2", components=[TextComponent("这图好玩吗")]))
    quoting = history_message(make_message("u4", "林夕你", message_id="m3", components=[
        ReplyComponent(target_message_id="q2"), TextComponent("自己探还不错"),
    ]))

    line = generator._render_reply_history_line(quoting, {"q2": target})

    assert "林夕你（群友）[回复了祀意的消息: 这图好玩吗] 说：自己探还不错" in line


def test_reply_target_block_treats_bot_message_as_self_followup() -> None:
    generator = object.__new__(BaseMaisakaReplyGenerator)

    block = generator._build_reply_target_block(make_message(BOT_ID, BOT_NAME, message_id="q1"), [])

    assert block.startswith("你现在想补充说明你刚刚自己的发言内容：")


def test_reply_target_block_bounds_name_ending_with_ni() -> None:
    generator = object.__new__(BaseMaisakaReplyGenerator)
    target = make_message("u2", "林夕你", message_id="q1")

    block = generator._build_reply_target_block(target, [])

    assert block.startswith("现在林夕你（群友）说的：吃了")


def test_reply_line_neutralizes_nickname_embedding_self_marker() -> None:
    generator = object.__new__(BaseMaisakaReplyGenerator)
    message = history_message(make_message("u5", f"{BOT_NAME}(你)"))

    line = generator._render_reply_history_line(message, {})

    assert line.endswith(f"{BOT_NAME}（你）说：吃了")


def test_reply_sender_name_skips_bot_message() -> None:
    generator = object.__new__(BaseMaisakaReplyGenerator)
    history: List[SessionBackedMessage] = []
    for message_id, user_id, nickname, source_kind in (
        ("a", "u2", "林夕你", "user"),
        ("b", BOT_ID, BOT_NAME, "plugin_send"),
    ):
        entry = history_message(make_message(user_id, nickname, message_id=message_id), source_kind)
        entry.visible_text = f"[{nickname}]吃了"
        history.append(entry)

    assert generator._build_reply_sender_name(history, None) == "林夕你"


@pytest.mark.parametrize(
    "locale, suffix",
    [
        ("zh-CN", "(你)"),
        ("en-US", "(you)"),
        ("ja-JP", "(あなた)"),
        ("ru-RU", "(вы)"),
        ("fr-FR", "(vous)"),
    ],
)
def test_self_speaker_label_follows_prompt_locale(
    monkeypatch: pytest.MonkeyPatch, locale: str, suffix: str
) -> None:
    monkeypatch.setattr(scene_prompting, "get_locale", lambda: locale)

    assert reply_prompt.self_speaker_label(BOT_NAME) == f"{BOT_NAME}{suffix}"



def test_bot_visible_text_omits_quote_hint_regardless_of_source_kind() -> None:
    components: Sequence[StandardMessageComponents] = [ReplyComponent(target_message_id="q1"), TextComponent("吃了")]
    sent = make_message(BOT_ID, BOT_NAME, components=components)
    quoted = make_message("u1", "路人", message_id="m2", components=components)

    bot_visible_text = MaisakaReasoningEngine._build_legacy_visible_text(None, sent, sent.raw_message)
    user_visible_text = MaisakaReasoningEngine._build_legacy_visible_text(None, quoted, quoted.raw_message)

    assert bot_visible_text.endswith(f"[{BOT_NAME}]吃了")
    assert "[引用消息]" in user_visible_text


def test_notice_with_bot_account_id_is_not_bot_message() -> None:
    notice = make_message(BOT_ID, "三花~", components=[TextComponent(REACTION_NOTICE)])
    notice.is_notify = True

    assert planner_messages.is_bot_authored_message(notice) is False
    assert 'is_self_message="true"' not in planner_messages.build_planner_user_prefix_from_session_message(notice)




def test_find_recent_reply_to_target_accepts_plugin_send() -> None:
    sent = history_message(make_message(BOT_ID, BOT_NAME, message_id="b", components=[
        ReplyComponent(target_message_id="a"), TextComponent("在"),
    ]), "plugin_send")
    sent.visible_text = f"[{BOT_NAME}]在"

    assert reply._find_recent_reply_to_target([sent], "a") == "在"


def test_at_targeting_bot_renders_self_label_instead_of_cardname() -> None:
    """被@目标的群名片与 bot 昵称不一致时不标注会被当成第三方群友。"""

    message = make_message("u1", "Ｃ.幻化為風", cardname="狒·帝", components=[
        AtComponent(BOT_ID, target_user_cardname="叠姐米孝子混血"),
        TextComponent(" 多来点蔚蓝档案的图"),
    ])

    visible_text = build_session_message_visible_text(message)

    assert "叠姐米孝子混血" not in visible_text
    assert f"@{BOT_NAME}(你) 多来点蔚蓝档案的图" in visible_text


def test_reply_line_marks_at_targeting_bot_as_self() -> None:
    generator = object.__new__(BaseMaisakaReplyGenerator)
    message = history_message(make_message("u1", "Ｃ.幻化為風", cardname="狒·帝", components=[
        AtComponent(BOT_ID, target_user_cardname="叠姐米孝子混血"),
        TextComponent(" 多来点蔚蓝档案的图"),
    ]))

    line = generator._render_reply_history_line(message, {})

    assert f"狒·帝说：@{BOT_NAME}(你) 多来点蔚蓝档案的图" in line
    assert "叠姐米孝子混血" not in line


def test_at_targeting_other_user_keeps_display_name() -> None:
    component = AtComponent("u1", target_user_cardname="路人")

    assert render_at_component_text(component, platform="qq") == "@路人"
    assert render_at_component_text(component) == "@路人"


def test_at_targeting_bot_without_platform_keeps_cardname() -> None:
    component = AtComponent(BOT_ID, target_user_cardname="叠姐米孝子混血")

    assert render_at_component_text(component) == "@叠姐米孝子混血"
