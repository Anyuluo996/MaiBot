"""兴趣分享的搜索后端抽象（设计文档 §4.2.1）。

plugin（默认）= `component_query_service.invoke_tool_as_tool` 按组件原始名直调
anyul.web-search 的 `web_search`/`web_fetch` 工具（组件命名空间与核心 provider 无撞名，
deferred 可见性不影响直调）；core = 核心统一联网服务（绕开其 ToolProvider 路径——
provider 路径强制要求 session_id，worker 无会话上下文）。

两后端故障统一抛 `SearchError`，由 enrich 层走指数退避；**不做运行时静默切换**。
"""

import asyncio
from dataclasses import dataclass, field
from typing import Dict

from src.common.logger import get_logger

logger = get_logger("interest_backend")

PLUGIN_TOOL_SEARCH = "web_search"
PLUGIN_TOOL_FETCH = "web_fetch"
PLUGIN_ID = "anyul.web-search"


class SearchError(Exception):
    """搜索/读页失败（含工具缺失、插件未加载、超时、业务失败）。"""


@dataclass
class NormHits:
    """两后端归一化结果：digest LLM 直接消费 `results_text`。"""

    results_text: str
    hit_count: int
    meta: Dict = field(default_factory=dict)


class PluginSearchBackend:
    """默认后端：直调 anyul.web-search 插件工具（content 含引擎 fallback 痕迹头，保留）。"""

    async def search(self, query: str, max_results: int, timeout: float) -> NormHits:
        result = await self._invoke(PLUGIN_TOOL_SEARCH, {"query": query, "max_results": max_results}, timeout)
        text = (result.content or "").strip()
        if not text:
            raise SearchError("插件搜索返回空内容")
        return NormHits(results_text=text, hit_count=max_results, meta={"backend": "plugin", "plugin_id": PLUGIN_ID})

    async def fetch(self, url: str, timeout: float) -> str:
        result = await self._invoke(PLUGIN_TOOL_FETCH, {"url": url}, timeout)
        text = (result.content or "").strip()
        if not text:
            raise SearchError("插件读页返回空内容")
        return text

    async def _invoke(self, tool_name: str, arguments: Dict, timeout: float):
        from src.core.tooling import ToolInvocation
        from src.plugin_runtime.component_query import component_query_service

        try:
            result = await asyncio.wait_for(
                component_query_service.invoke_tool_as_tool(
                    invocation=ToolInvocation(tool_name=tool_name, arguments=arguments),
                    context=None,
                ),
                timeout=timeout,
            )
        except asyncio.TimeoutError as exc:
            raise SearchError(f"插件工具调用超时: {tool_name}") from exc
        except Exception as exc:
            # RPC/传输层异常按契约统一转 SearchError（enrich 层只捕获 SearchError 走退避）
            raise SearchError(f"插件工具调用异常: {tool_name}: {exc}") from exc
        if not result.success:
            raise SearchError(f"插件工具调用失败: {result.error_message or tool_name}")
        return result


class CoreSearchBackend:
    """备选后端：核心统一联网服务（直调 service，不经其 ToolProvider——该路径强制 session_id）。"""

    async def search(self, query: str, max_results: int, timeout: float) -> NormHits:
        from src.mcp_module.service import get_mcp_service
        from src.config.config import model_config
        from src.web_search.config import resolve_web_search_config
        from src.web_search.service import WebSearchService
        from src.core.tooling import ToolInvocation

        service = WebSearchService(get_mcp_service())
        config = resolve_web_search_config(model_config.web, model_config.model_task_config.web_search)
        try:
            result = await asyncio.wait_for(
                service.execute(
                    config,
                    ToolInvocation(tool_name="web_search", arguments={"query": query, "max_results": max_results}),
                ),
                timeout=timeout,
            )
        except asyncio.TimeoutError as exc:
            raise SearchError("核心联网搜索超时") from exc
        except Exception as exc:
            raise SearchError(f"核心联网搜索异常: {exc}") from exc
        hits = list(result.results or [])
        if not hits:
            # 「无结果」不是基础设施故障：返回空 NormHits 让消化面处理（confidence 走 low）
            return NormHits(results_text="（搜索无结果）", hit_count=0, meta={"backend": "core"})
        lines = []
        for index, hit in enumerate(hits, start=1):
            lines.append(
                f"{index}. {hit.title}\n摘要：{hit.snippet}\n"
                + (f"详情：{hit.summary}\n" if hit.summary else "")
                + f"来源：{hit.url}"
                + (f"（发布于 {hit.published_at}）" if hit.published_at else "")
            )
        return NormHits(results_text="\n\n".join(lines), hit_count=len(hits), meta={"backend": "core"})

    async def fetch(self, url: str, timeout: float) -> str:
        from src.mcp_module.service import get_mcp_service
        from src.config.config import model_config
        from src.web_search.config import resolve_web_search_config
        from src.web_search.service import WebSearchService
        from src.core.tooling import ToolInvocation

        service = WebSearchService(get_mcp_service())
        config = resolve_web_search_config(model_config.web, model_config.model_task_config.web_search)
        try:
            result = await asyncio.wait_for(
                service.execute(config, ToolInvocation(tool_name="web_fetch", arguments={"url": url})),
                timeout=timeout,
            )
        except asyncio.TimeoutError as exc:
            raise SearchError("核心联网读页超时") from exc
        except Exception as exc:
            raise SearchError(f"核心联网读页异常: {exc}") from exc
        return result.content or ""


def build_backend(name: str):
    """按配置构造后端；未知取值直接抛错（不静默回退，切换必须显式改配置）。"""
    if name == "plugin":
        return PluginSearchBackend()
    if name == "core":
        return CoreSearchBackend()
    raise ValueError(f"未知搜索后端: {name}（可选 plugin/core）")
