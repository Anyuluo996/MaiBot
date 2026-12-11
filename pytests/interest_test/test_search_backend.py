"""搜索后端适配（设计 §4.2.1）：直调/归一化/失败语义/不静默切换。"""

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest

import src.chat.interest.backend as backend_module
from src.chat.interest.backend import SearchError
from conftest import make_topic

NOW = datetime(2026, 12, 12, 10, 0, 0)


def test_build_backend_unknown_rejects():
    from src.chat.interest.backend import build_backend

    with pytest.raises(ValueError):
        build_backend("mystery")


def test_build_backend_choices():
    from src.chat.interest.backend import build_backend

    assert build_backend("plugin") is not None
    assert build_backend("core") is not None


def test_plugin_invoke_normalize(monkeypatch):
    captured = {}

    class FakeCQ:
        async def invoke_tool_as_tool(self, invocation, context=None):
            captured["tool_name"] = invocation.tool_name
            captured["arguments"] = invocation.arguments
            captured["context"] = context
            return SimpleNamespace(success=True, content="trace header\n1. 结果条目", error_message=None)

    import src.plugin_runtime.component_query as cq
    monkeypatch.setattr(cq, "component_query_service", FakeCQ())
    result = asyncio.run(backend_module.PluginSearchBackend().search("某比赛 赛程", 5, 90))
    assert captured["tool_name"] == "web_search"
    assert captured["arguments"] == {"query": "某比赛 赛程", "max_results": 5}
    assert captured["context"] is None  # 直调无会话上下文
    assert result.results_text.startswith("trace header")  # 痕迹头保留
    assert result.meta["backend"] == "plugin"


def test_plugin_tool_missing_no_silent_switch(monkeypatch):
    class FakeCQ:
        async def invoke_tool_as_tool(self, invocation, context=None):
            return SimpleNamespace(success=False, content="", error_message="tool not found")

    import src.plugin_runtime.component_query as cq
    monkeypatch.setattr(cq, "component_query_service", FakeCQ())
    with pytest.raises(SearchError):
        asyncio.run(backend_module.PluginSearchBackend().search("q", 5, 90))


def test_plugin_timeout(monkeypatch):
    import src.plugin_runtime.component_query as cq

    class FakeCQ:
        async def invoke_tool_as_tool(self, invocation, context=None):
            await asyncio.sleep(5)
            return SimpleNamespace(success=True, content="x", error_message=None)

    monkeypatch.setattr(cq, "component_query_service", FakeCQ())
    with pytest.raises(SearchError):
        asyncio.run(backend_module.PluginSearchBackend().search("q", 5, 0.05))


def test_core_backend_path(monkeypatch):
    class FakeResult:
        results = [SimpleNamespace(title="t", snippet="s", summary="", url="u", published_at=None)]

    class FakeService:
        def __init__(self, mcp):
            pass

        async def execute(self, config, invocation):
            assert invocation.tool_name == "web_search"
            return FakeResult()

    import src.web_search.service as wss
    monkeypatch.setattr(wss, "WebSearchService", FakeService)
    result = asyncio.run(backend_module.CoreSearchBackend().search("q", 5, 90))
    assert result.hit_count == 1 and "u" in result.results_text and result.meta["backend"] == "core"


def test_enrich_no_silent_switch_to_core(patch_db, cfg, monkeypatch):
    """plugin 后端连败走退避，全程零 core 调用（负例断言）。"""
    core_called = {"n": 0}

    class FailingPlugin:
        async def search(self, query, max_results, timeout):
            raise SearchError("plugin down")

        async def fetch(self, url, timeout):
            raise SearchError("plugin down")

    class SpyCore:
        async def search(self, query, max_results, timeout):
            core_called["n"] += 1
            raise SearchError("core should not be called")

    monkeypatch.setattr(
        backend_module, "build_backend",
        lambda name: FailingPlugin() if name == "plugin" else SpyCore(),
    )
    make_topic("s1", now=NOW, dossier={})
    import src.chat.interest.enrich as enrich

    asyncio.run(enrich.run_enrich_stage(
        SimpleNamespace(get_config=lambda: cfg, enrich_inflight=set()), NOW))
    assert core_called["n"] == 0
