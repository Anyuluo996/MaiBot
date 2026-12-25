"""静态检查插件 @Tool 描述质量（WARNING 级，只报告不改行为）。

背景：宿主对 description 只归一不校验（normalize_tool_description 归一
优先级 description > brief_description > detailed_description，全空兜底
「工具 {name}」），而下游两个消费者实际依赖描述质量——toolgate 语义闸门
按「用户消息 ↔ 工具名+描述」embedding 排序决定工具可见性，tool_search
词法检索按「描述包含」打分。描述差 = 工具被静默裁掉（Alma 借鉴 C4，
见 docs/Alma借鉴分析报告.md §C4）。

检查项（全部 WARNING，不影响退出码）：
  1. 最终生效描述为空（会兜底成「工具 {name}」）；
  2. 生效描述 < 20 字（过短，LLM 无从判断触发时机）；
  3. 生效描述缺「何时用」语义标记（启发式关键词，宁漏报不误报）。

用法：
    python scripts/check_tool_descriptions.py [paths...]
    # 默认扫 ./plugins 下全部插件；跳过 __pycache__、隐藏目录、备份目录
"""

from __future__ import annotations

import argparse
import ast
import sys
from dataclasses import dataclass, field
from pathlib import Path

# 「何时用」启发式标记：生效描述不含任一标记则 WARNING（宁漏报不误报）
_WHEN_HINTS = ("时", "当", "触发", "适用", "用于", "场景", "何时", "when", "use when")

_MIN_DESC_CHARS = 20
_SKIP_DIRS = {"__pycache__", ".git", ".venv", "node_modules"}


def _is_skipped_dir(name: str) -> bool:
    """跳过缓存/隐藏/备份目录：备份目录按子串匹配（覆盖 plugin-backups 等形态）。"""

    return name.startswith(".") or name in _SKIP_DIRS or "backup" in name.lower()


@dataclass
class Finding:
    """一条描述质量告警。"""

    plugin: str
    file: Path
    line: int
    tool_name: str
    kind: str
    message: str


@dataclass
class PluginReport:
    """单插件的检查结果。"""

    plugin: str
    tools: int = 0
    findings: list = field(default_factory=list)


def _effective_description(keywords: dict) -> tuple[str, str]:
    """按归一优先级取生效描述，返回 (生效描述, 来源字段)。"""

    for key in ("description", "brief_description", "detailed_description"):
        value = keywords.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip(), key
    return "", ""


def _extract_decorator_keywords(decorator: ast.AST) -> dict | None:
    """从 @Tool(...) 装饰器提取关键字实参常量；非调用型装饰器返回 None。"""

    if not isinstance(decorator, ast.Call):
        return None
    func = decorator.func
    func_name = getattr(func, "id", "") or getattr(func, "attr", "")
    if func_name != "Tool":
        return None
    keywords: dict = {}
    for keyword in decorator.keywords:
        if keyword.arg is None:  # **kwargs 展开，静态无法穿透
            continue
        try:
            keywords[keyword.arg] = ast.literal_eval(keyword.value)
        except (ValueError, SyntaxError):
            # 非常量实参（f-string/变量/拼接）：记 None，宁漏报不误报
            keywords[keyword.arg] = None
    return keywords


def _tool_name(keywords: dict, args: list) -> str:
    name = keywords.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    if args:
        try:
            value = ast.literal_eval(args[0])
        except (ValueError, SyntaxError):
            value = None
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "<unknown>"


def _check_tool(plugin: str, file: Path, decorator: ast.Call) -> tuple[int, list]:
    keywords = _extract_decorator_keywords(decorator)
    if keywords is None:
        return 0, []
    tool_name = _tool_name(keywords, decorator.args)
    effective, source = _effective_description(keywords)
    findings: list = []
    if (
        source == "detailed_description"
        and keywords.get("description") == ""
        and keywords.get("brief_description") == ""
    ):
        findings.append(
            Finding(plugin, file, decorator.lineno, tool_name, "only-detailed",
                    "仅 detailed_description 生效（会被与参数 Schema 合并拉长），建议把核心一句话提到 description")
        )
    if not effective:
        findings.append(
            Finding(plugin, file, decorator.lineno, tool_name, "empty",
                    "生效描述为空，运行时会兜底成「工具 <name>」，LLM 无从判断用途与时机")
        )
        return 1, findings
    if len(effective) < _MIN_DESC_CHARS:
        findings.append(
            Finding(plugin, file, decorator.lineno, tool_name, "short",
                    f"生效描述仅 {len(effective)} 字（<{_MIN_DESC_CHARS}），无法支撑语义裁剪与词法检索")
        )
    if not any(hint in effective.lower() for hint in _WHEN_HINTS):
        findings.append(
            Finding(plugin, file, decorator.lineno, tool_name, "no-when",
                    "描述缺「何时用」语义标记：应写清触发时机/触发词（做什么 + 什么时候用）")
        )
    return 1, findings


def check_file(plugin: str, file: Path) -> tuple[int, list]:
    try:
        tree = ast.parse(file.read_text(encoding="utf-8"), filename=str(file))
    except (OSError, SyntaxError) as exc:
        return 0, [Finding(plugin, file, 0, "<file>", "parse-error", f"解析失败: {exc}")]
    tools = 0
    findings: list = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            count, tool_findings = _check_tool(plugin, file, decorator)
            tools += count
            findings.extend(tool_findings)
    return tools, findings


def iter_plugin_dirs(roots: list):
    for root in roots:
        root_path = Path(root)
        if not root_path.is_dir():
            continue
        if (root_path / "_manifest.json").is_file():
            # 显式传入单插件目录：它本身就是插件根，不再向下遍历
            yield root_path.name, root_path
            continue
        for child in sorted(root_path.iterdir()):
            if not child.is_dir() or _is_skipped_dir(child.name):
                continue
            yield child.name, child


def main() -> int:
    parser = argparse.ArgumentParser(description="静态检查插件 @Tool 描述质量（WARNING 级）")
    parser.add_argument("paths", nargs="*", default=["plugins"], help="插件根目录（默认 ./plugins）")
    args = parser.parse_args()

    total_tools = 0
    total_findings: list = []
    reports: list = []
    for plugin, plugin_dir in iter_plugin_dirs(args.paths):
        report = PluginReport(plugin=plugin)
        for py_file in sorted(plugin_dir.rglob("*.py")):
            if any(_is_skipped_dir(part) for part in py_file.parts):
                continue
            tools, findings = check_file(plugin, py_file)
            report.tools += tools
            report.findings.extend(findings)
        reports.append(report)
        total_tools += report.tools
        total_findings.extend(report.findings)

    for report in reports:
        if not report.findings:
            continue
        print(f"\n[{report.plugin}] {report.tools} 个工具, {len(report.findings)} 条 WARNING:")
        for finding in report.findings:
            location = f"{finding.file}:{finding.line}" if finding.line else str(finding.file)
            print(f"  {location} [{finding.tool_name}/{finding.kind}] {finding.message}")

    print(f"\n结论: 共扫描 {len(reports)} 个插件, {total_tools} 个 @Tool, {len(total_findings)} 条 WARNING（不阻断）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
