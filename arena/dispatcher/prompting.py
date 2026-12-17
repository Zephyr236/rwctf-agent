"""Prompt 模板加载、占位符替换与列表格式化。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

PROMPT_ROOT = Path(__file__).resolve().parent / "prompts"


def load_prompt(group: str, name: str) -> str:
    """读取指定 prompt 组中的 markdown 模板文本。"""
    return (PROMPT_ROOT / group / name).read_text(encoding="utf-8")


def render_prompt(template: str, replacements: dict[str, str]) -> str:
    """用 {key} 占位符替换渲染模板。"""
    text = template
    for key, value in replacements.items():
        text = text.replace("{" + key + "}", value)
    return text


def format_fact_ids(fact_ids: list[str]) -> str:
    return format_json_block(fact_ids)


def format_open_intents(intents: list[dict[str, Any]]) -> str:
    return format_json_block(intents)


def format_hints(hints: list[dict[str, Any]]) -> str:
    return format_json_block(hints)


def format_json_block(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2)
