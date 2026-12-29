"""群聊启发式召回查询蒸馏测试（Alma 借鉴 C1）。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

import src.maisaka.memory.heuristic_injector as injector_module
from src.maisaka.memory.heuristic_injector import QUERY_DISTILL_MAX_CHARS, HeuristicMemoryInjector


def _make_config(**overrides: Any) -> SimpleNamespace:
    fields: dict[str, Any] = dict(
        heuristic_memory_recall_enabled=True,
        heuristic_memory_query_distill_enabled=False,
        heuristic_memory_cross_chat_enabled=False,
        heuristic_memory_recall_window_size=5,
        heuristic_memory_recall_limit=3,
        heuristic_memory_recall_max_chars=900,
        heuristic_memory_recall_min_interval_seconds=0,
        heuristic_memory_recall_min_new_messages=1,
        heuristic_memory_recall_cache_ttl_seconds=0,
    )
    fields.update(overrides)
    return SimpleNamespace(
        a_memorix=SimpleNamespace(
            plugin=SimpleNamespace(enabled=True),
            integration=SimpleNamespace(**fields),
        )
    )


def _make_message(text: str, nickname: str = "alice") -> SimpleNamespace:
    return SimpleNamespace(
        processed_plain_text=text,
        message_info=SimpleNamespace(
            user_info=SimpleNamespace(user_cardname="", user_nickname=nickname, user_id="u1"),
        ),
        raw_message=SimpleNamespace(components=[]),
        platform="qq",
    )


def _prepare(
    monkeypatch: pytest.MonkeyPatch,
    *,
    config: SimpleNamespace,
    distill_response: str | None = "",
    distill_delay: float = 0.0,
) -> tuple[HeuristicMemoryInjector, dict[str, Any]]:
    """构造打桩后的注入器与调用记录。"""

    monkeypatch.setattr(injector_module, "global_config", config)
    monkeypatch.setattr(injector_module, "load_prompt", lambda name, **kwargs: f"prompt:{name}")
    monkeypatch.setattr(injector_module, "get_person_id", lambda platform, user_id: f"{platform}:{user_id}")
    monkeypatch.setattr(injector_module, "QUERY_DISTILL_TIMEOUT_SECONDS", 0.05)

    session = SimpleNamespace(
        session_id="group-1",
        is_group_session=True,
        group_id="g1",
        user_id="",
        platform="qq",
    )
    chat_manager = SimpleNamespace(
        get_session_by_session_id=lambda sid: session,
        get_existing_session_by_session_id=lambda sid: session,
        get_session_name=lambda sid: "测试群",
    )
    monkeypatch.setattr(injector_module, "chat_manager", chat_manager)
    monkeypatch.setattr(injector_module, "count_messages", lambda session_id: 20)
    messages = [_make_message(f"m{index}") for index in range(5)]
    monkeypatch.setattr(injector_module, "find_messages", lambda **kwargs: messages)

    calls: dict[str, Any] = {"distill": 0, "search_queries": [], "recent": 0}

    class _DistillClient:
        async def generate_response(self, prompt: str) -> SimpleNamespace:
            calls["distill"] += 1
            if distill_delay:
                await asyncio.sleep(distill_delay)
            return SimpleNamespace(response=distill_response)

    async def _recent(**kwargs: Any) -> SimpleNamespace:
        calls["recent"] += 1
        return SimpleNamespace(success=True, retrieval_status="ok", hits=[])

    async def _search(query: str, **kwargs: Any) -> SimpleNamespace:
        calls["search_queries"].append(query)
        return SimpleNamespace(success=True, retrieval_status="ok", filtered=False, hits=[])

    monkeypatch.setattr(
        injector_module,
        "memory_service",
        SimpleNamespace(retrieve_recent_chat_context=_recent, search=_search),
    )

    injector = HeuristicMemoryInjector()
    injector._query_distill_client = _DistillClient()
    return injector, calls


@pytest.mark.asyncio
async def test_distill_disabled_keeps_original_path(monkeypatch: pytest.MonkeyPatch) -> None:
    injector, calls = _prepare(monkeypatch, config=_make_config(heuristic_memory_query_distill_enabled=False))

    await injector.build_injection_message(session_id="group-1")

    assert calls["distill"] == 0
    assert calls["recent"] == 1
    assert calls["search_queries"] == []


@pytest.mark.asyncio
async def test_distill_success_routes_to_search(monkeypatch: pytest.MonkeyPatch) -> None:
    injector, calls = _prepare(
        monkeypatch,
        config=_make_config(heuristic_memory_query_distill_enabled=True),
        distill_response="新角色强度讨论",
    )

    await injector.build_injection_message(session_id="group-1")

    assert calls["distill"] == 1
    assert calls["recent"] == 0
    assert calls["search_queries"] == ["新角色强度讨论"]


@pytest.mark.asyncio
async def test_distill_query_normalized(monkeypatch: pytest.MonkeyPatch) -> None:
    raw_query = f"主题A\n主题B\t{'长' * QUERY_DISTILL_MAX_CHARS}"
    injector, calls = _prepare(
        monkeypatch,
        config=_make_config(heuristic_memory_query_distill_enabled=True),
        distill_response=raw_query,
    )

    await injector.build_injection_message(session_id="group-1")

    assert len(calls["search_queries"]) == 1
    query = calls["search_queries"][0]
    assert "\n" not in query and "\t" not in query
    assert len(query) <= QUERY_DISTILL_MAX_CHARS


@pytest.mark.asyncio
async def test_distill_timeout_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    injector, calls = _prepare(
        monkeypatch,
        config=_make_config(heuristic_memory_query_distill_enabled=True),
        distill_response="迟到的蒸馏结果",
        distill_delay=1.0,
    )

    await injector.build_injection_message(session_id="group-1")

    assert calls["distill"] == 1
    assert calls["recent"] == 1
    assert calls["search_queries"] == []


@pytest.mark.asyncio
async def test_distill_empty_response_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    injector, calls = _prepare(
        monkeypatch,
        config=_make_config(heuristic_memory_query_distill_enabled=True),
        distill_response="   ",
    )

    await injector.build_injection_message(session_id="group-1")

    assert calls["distill"] == 1
    assert calls["recent"] == 1
    assert calls["search_queries"] == []


@pytest.mark.asyncio
async def test_cache_hit_round_skips_distill(monkeypatch: pytest.MonkeyPatch) -> None:
    """缓存命中轮不重复蒸馏：成本声明（每轮注入至多一次 fast_model）的前提。"""

    injector, calls = _prepare(
        monkeypatch,
        config=_make_config(heuristic_memory_query_distill_enabled=True, heuristic_memory_recall_cache_ttl_seconds=60),
        distill_response="蒸馏查询",
    )

    first = await injector.build_injection_message(session_id="group-1")
    second = await injector.build_injection_message(session_id="group-1")

    assert first == second
    # 蒸馏路径走 memory_service.search（recent 恒 0）；缓存命中轮零重复蒸馏
    assert calls["distill"] == 1
    assert len(calls["search_queries"]) == 1
    assert calls["recent"] == 0


@pytest.mark.asyncio
async def test_distill_non_timeout_exception_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    injector, calls = _prepare(
        monkeypatch,
        config=_make_config(heuristic_memory_query_distill_enabled=True),
        distill_response=None,
    )

    # distill_response=None 时桩会构造 response=None → 空响应回退；这里改成直接抛异常
    class _BoomClient:
        async def generate_response(self, prompt: str) -> SimpleNamespace:
            calls["distill"] += 1
            raise RuntimeError("fast_model pool misconfigured")

    injector._query_distill_client = _BoomClient()

    await injector.build_injection_message(session_id="group-1")

    assert calls["distill"] == 1
    assert calls["recent"] == 1
    assert calls["search_queries"] == []


@pytest.mark.asyncio
async def test_private_path_unaffected_by_distill_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    """私聊路径与蒸馏开关无关：始终走印象检索。"""

    config = _make_config(heuristic_memory_query_distill_enabled=True)
    monkeypatch.setattr(injector_module, "global_config", config)
    monkeypatch.setattr(injector_module, "load_prompt", lambda name, **kwargs: f"prompt:{name}")
    monkeypatch.setattr(injector_module, "get_person_id", lambda platform, user_id: f"{platform}:{user_id}")

    session = SimpleNamespace(
        session_id="private-1",
        is_group_session=False,
        group_id="",
        user_id="u2",
        platform="qq",
    )
    monkeypatch.setattr(
        injector_module,
        "chat_manager",
        SimpleNamespace(
            get_session_by_session_id=lambda sid: session,
            get_existing_session_by_session_id=lambda sid: session,
            get_session_name=lambda sid: "私聊",
        ),
    )
    monkeypatch.setattr(injector_module, "count_messages", lambda session_id: 20)
    messages = [_make_message(f"m{index}") for index in range(5)]
    monkeypatch.setattr(injector_module, "find_messages", lambda **kwargs: messages)

    calls: dict[str, Any] = {"search_queries": [], "recent": 0}

    async def _recent(**kwargs: Any) -> SimpleNamespace:
        calls["recent"] += 1
        return SimpleNamespace(success=True, retrieval_status="ok", hits=[])

    async def _search(query: str, **kwargs: Any) -> SimpleNamespace:
        calls["search_queries"].append(query)
        return SimpleNamespace(success=True, retrieval_status="ok", filtered=False, hits=[])

    monkeypatch.setattr(
        injector_module,
        "memory_service",
        SimpleNamespace(retrieve_recent_chat_context=_recent, search=_search),
    )

    injector = HeuristicMemoryInjector()

    async def _impression(prompt: str) -> SimpleNamespace:
        return SimpleNamespace(response="聊天印象文本")

    injector._impression_client = SimpleNamespace(generate_response=_impression)

    await injector.build_injection_message(session_id="private-1")

    assert calls["recent"] == 0
    assert calls["search_queries"] == ["聊天印象文本"]
