# 用结构化 S 表达式读取、查询、修改和写出 KiCad 文件。
"""Lossless-value S-expression helpers for format adapters.

The layout matches the line-oriented shared KiCad repair utilities.  Strings,
numbers and unknown nodes are retained; only explicitly selected fields change.
"""
from pathlib import Path
from typing import Any

import sexpdata

S = sexpdata.Symbol


# 按类型查找当前节点的直接子节点。
def nodes(node: list, kind: str) -> list[list]:
    return [x for x in node if isinstance(x, list) and x and str(x[0]) == kind]


def one(node: list, kind: str) -> list | None:
    matches = nodes(node, kind)
    return matches[0] if matches else None


def value(node: list, kind: str, default: Any = "") -> Any:
    found = one(node, kind)
    return found[1] if found and len(found) > 1 else default


# 按名称读取 KiCad property 节点中的字符串值。
def prop(node: list, name: str, default: str = "") -> str:
    return next((str(x[2]) for x in nodes(node, "property") if x[1] == name), default)


# 新增或替换指定类型的直接子节点。
def set_value(node: list, kind: str, *values: Any) -> None:
    found = one(node, kind)
    if found is None:
        node.append([S(kind), *values])
    else:
        found[:] = [S(kind), *values]


# 更新已有属性的值，或按当前默认样式创建缺失的属性。
def set_prop(node: list, name: str, text: str) -> None:
    found = next((x for x in nodes(node, "property") if x[1] == name), None)
    if found is None:
        node.append([S("property"), name, text, [S("at"), 0, 0, 0],
                     [S("effects"), [S("font"), [S("size"), 1.27, 1.27]], [S("hide"), S("yes")]]])
    else:
        found[2] = text


def remove(node: list, kind: str) -> None:
    node[:] = [x for x in node if not (isinstance(x, list) and x and str(x[0]) == kind)]


# 深度遍历嵌套的 S 表达式节点。
def walk(node):
    if isinstance(node, list):
        yield node
        for child in node:
            if isinstance(child, list):
                yield from walk(child)


# 保留符号、数值与字符串的序列化形式，并按节点层级排版。
def render(node: Any, depth: int = 0) -> str:
    if not isinstance(node, list):
        return sexpdata.dumps(node)
    if not any(isinstance(x, list) for x in node):
        return "(" + " ".join(sexpdata.dumps(x) for x in node) + ")"
    head = []
    children = []
    nested = False
    for item in node:
        nested = nested or isinstance(item, list)
        (children if nested else head).append(item)
    return ("(" + " ".join(sexpdata.dumps(x) for x in head) + "\n"
            + "\n".join("\t" * (depth + 1) + render(x, depth + 1) for x in children)
            + "\n" + "\t" * depth + ")")


# 读入 UTF-8 文件并解析为节点列表，兼容带 BOM 的输入。
def read(path: Path) -> list:
    return sexpdata.loads(path.read_text(encoding="utf-8-sig"))


# 将结构化文档以 UTF-8 和 LF 换行写入目标文件。
def write(path: Path, document: list) -> None:
    path.write_text(render(document) + "\n", encoding="utf-8", newline="\n")
