"""Dispatcher LLM prompt, output parsing and validation."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from typing import Any

from arena.gateway import ModelClient, ModelError

SYSTEM_PROMPT = """你是整个 CTF 比赛的 Dispatcher（调度者）。你唯一负责两件事：
1. 决定打开哪些在线环境（最多 max_online_envs 个，只能从在线题里选）；
2. 决定每道未解出的题分配几个 solver 进程（可以是 0；总数由你根据机器内存资源和剩余时间决定，尽可能利用内存资源）。

你会看到：实测资源（可用/总内存、CPU、load、当前 solver 进程数量及其内存）、已用/剩余时间、
每道题的图状态（是否初始态、facts、未认领/进行中 intents、hint、最近 Fact）、在线环境状态和当前 solver 数。

要求：
- 在线题需要环境才能推进；没有可用环境时把它加入 envs；同时开启的在线环境不能超过 max_online_envs。
- 优先把 solver 分配给有进展、能推进的题；同一道题可以放多个 solver 并行探索不同 Intent。
- 初始态、正在进行 bootstrap 的题只需要 1 个 solver；未解出且还有大量工作可做的题可以多给。
- 内存不足时减少 solver 数量；资源充足时增加 solver 数量，尽量用满可用内存。
- 只输出一个 JSON 对象，不要输出任何其他文字：
{"solvers": {"<challenge_code>": <非负整数>, ...}, "envs": ["<online_challenge_code>", ...], "reason": "一句话理由"}
- 每道题的 <challenge_code> 都必须出现在 solvers 里（不需要时写 0）。"""


def _match_code(key: str, codes: Iterable[str]) -> str | None:
    key = key.strip()
    if not key:
        return None
    code_list = list(codes)
    if key in code_list:
        return key
    candidates = [code for code in code_list if code.startswith(key)]
    if len(candidates) == 1:
        return candidates[0]
    return None


def _coerce_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def parse_allocation(
    text: str, *, codes: Iterable[str], online_codes: Iterable[str], max_envs: int
) -> dict[str, Any] | None:
    if not isinstance(text, str):
        return None
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    solvers_raw = data.get("solvers")
    if not isinstance(solvers_raw, dict):
        return None
    code_list = list(codes)
    online_list = list(online_codes)
    solvers: dict[str, int] = {}
    for raw_key, raw_value in solvers_raw.items():
        code = _match_code(str(raw_key), code_list)
        if code is None:
            continue
        count = _coerce_int(raw_value)
        if count is None or count < 0:
            continue
        solvers[code] = count
    envs_raw = data.get("envs", [])
    if envs_raw is None:
        envs_raw = []
    if not isinstance(envs_raw, list):
        return None
    envs: list[str] = []
    for item in envs_raw:
        if not isinstance(item, str):
            continue
        code = _match_code(item, online_list)
        if code is None or code in envs:
            continue
        envs.append(code)
        if len(envs) >= max(0, max_envs):
            break
    reason_raw = data.get("reason", "")
    reason = reason_raw.strip() if isinstance(reason_raw, str) else ""
    return {"solvers": solvers, "envs": envs, "reason": reason}


def decide(
    model_client: ModelClient,
    state_text: str,
    *,
    codes: Iterable[str],
    online_codes: Iterable[str],
    max_envs: int,
    timeout_s: float,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any] | None:
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": state_text},
    ]
    try:
        response = model_client.chat(messages, timeout_s=timeout_s)
    except ModelError as exc:
        if log:
            log(f"dispatcher model error: {exc}")
        return None
    try:
        content = response["choices"][0]["message"].get("content")
    except (KeyError, IndexError, TypeError):
        return None
    if not isinstance(content, str):
        return None
    return parse_allocation(content, codes=codes, online_codes=online_codes, max_envs=max_envs)
