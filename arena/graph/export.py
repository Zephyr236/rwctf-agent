"""把 Challenge Graph 快照渲染为 YAML（供 solver prompt 与 /export 使用）。"""

from __future__ import annotations

import json
from typing import Any


def _scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(str(value), ensure_ascii=False)


def _is_container(value: Any) -> bool:
    return isinstance(value, (dict, list))


def _emit_mapping(value: dict[str, Any], indent: int, lines: list[str]) -> None:
    pad = " " * indent
    for key, item in value.items():
        if _is_container(item):
            if not item:
                lines.append(f"{pad}{key}: {'{}' if isinstance(item, dict) else '[]'}")
            else:
                lines.append(f"{pad}{key}:")
                _emit(item, indent + 2, lines)
        else:
            lines.append(f"{pad}{key}: {_scalar(item)}")


def _emit_sequence(value: list[Any], indent: int, lines: list[str]) -> None:
    pad = " " * indent
    if not value:
        lines.append(f"{pad}[]")
        return
    for item in value:
        if isinstance(item, dict) and item:
            entries = list(item.items())
            first_key, first_value = entries[0]
            if _is_container(first_value):
                if not first_value:
                    empty = "{}" if isinstance(first_value, dict) else "[]"
                    lines.append(f"{pad}- {first_key}: {empty}")
                else:
                    lines.append(f"{pad}- {first_key}:")
                    _emit(first_value, indent + 4, lines)
            else:
                lines.append(f"{pad}- {first_key}: {_scalar(first_value)}")
            for key, sub in entries[1:]:
                if _is_container(sub):
                    if not sub:
                        lines.append(f"{pad}  {key}: {'{}' if isinstance(sub, dict) else '[]'}")
                    else:
                        lines.append(f"{pad}  {key}:")
                        _emit(sub, indent + 4, lines)
                else:
                    lines.append(f"{pad}  {key}: {_scalar(sub)}")
        elif isinstance(item, dict):
            lines.append(f"{pad}- {{}}")
        elif isinstance(item, list):
            if not item:
                lines.append(f"{pad}- []")
            else:
                lines.append(f"{pad}-")
                _emit(item, indent + 2, lines)
        else:
            lines.append(f"{pad}- {_scalar(item)}")


def _emit(value: Any, indent: int, lines: list[str]) -> None:
    if isinstance(value, dict):
        _emit_mapping(value, indent, lines)
    elif isinstance(value, list):
        _emit_sequence(value, indent, lines)
    else:
        lines.append(" " * indent + _scalar(value))


def to_yaml(value: Any) -> str:
    """把嵌套 dict/list/标量渲染为缩进 YAML 文本。"""
    lines: list[str] = []
    _emit(value, 0, lines)
    return "\n".join(lines) + "\n"
