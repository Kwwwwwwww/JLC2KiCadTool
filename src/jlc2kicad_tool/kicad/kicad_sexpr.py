# 按原文件文本范围定位并替换局部 KiCad S 表达式。
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Iterable


REFERENCE_PATTERN = re.compile(
    r'^\s*\(property "Reference" "([^"]*)"',
    re.MULTILINE,
)
INSTANCE_REFERENCE_PATTERN = re.compile(
    r'^\s*\(reference "([^"]*)"',
    re.MULTILINE,
)


# 记录顶层节点在原文本中的起止行及其文本。
@dataclass(frozen=True)
class NodeRange:
    start: int
    end: int
    text: str


# 计算一行的括号深度变化，忽略引号字符串里的括号。
def parenthesis_delta(line: str) -> int:
    depth = 0
    quoted = False
    escaped = False
    for character in line:
        if quoted:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                quoted = False
            continue
        if character == '"':
            quoted = True
        elif character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
    return depth


# 按深度定位指定类型的顶层节点，供局部替换使用。
def top_level_nodes(lines: list[str], token: str) -> list[NodeRange]:
    nodes: list[NodeRange] = []
    depth = 0
    start: int | None = None
    start_depth = 0
    token_pattern = re.compile(rf"^\s*\({re.escape(token)}(?:\s|$)")
    for index, line in enumerate(lines):
        if start is None and depth == 1 and token_pattern.match(line):
            start = index
            start_depth = depth
        depth += parenthesis_delta(line)
        if start is not None and depth == start_depth:
            nodes.append(
                NodeRange(
                    start=start,
                    end=index + 1,
                    text="".join(lines[start : index + 1]),
                )
            )
            start = None
    return nodes


# 按行范围替换选定节点，保留其余文本。
def replace_nodes(
    lines: list[str],
    replacements: Iterable[tuple[NodeRange, str]],
) -> list[str]:
    updated = list(lines)
    for node, text in sorted(
        replacements,
        key=lambda item: item[0].start,
        reverse=True,
    ):
        updated[node.start : node.end] = text.splitlines(keepends=True)
    return updated


# 从节点文本里读取元件位号，兼容属性和封装文字的写法。
def reference(node: str) -> str:
    match = REFERENCE_PATTERN.search(node)
    if (
        match
        and match.group(1)
        and not match.group(1).endswith("?")
        and not match.group(1).startswith("#")
    ):
        return match.group(1)
    instances = INSTANCE_REFERENCE_PATTERN.findall(node)
    unique = sorted(
        {
            item
            for item in instances
            if item and not item.endswith("?") and not item.startswith("#")
        }
    )
    return unique[0] if len(unique) == 1 else ""


# 分开比较文字和数字片段，使位号按自然顺序排列。
def natural_key(value: str) -> tuple[Any, ...]:
    return tuple(
        (0, int(part)) if part.isdigit() else (1, part.casefold())
        for part in re.split(r"(\d+)", value)
        if part
    )
