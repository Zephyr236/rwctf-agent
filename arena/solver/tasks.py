"""任务执行：模型工具调用循环、超时 wrap-up 与后台心跳续租。"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from arena.gateway import ModelClient, ModelError
from arena.solver import prompts
from arena.solver.tools import SolverTools, ToolError, tool_schemas


@dataclass
class TaskOutcome:
    """任务结果：final action/result、轮数与错误（timeout/stopped/wrap_fallback 等）。"""

    action: str | None = None
    result: dict[str, Any] | None = None
    turns: int = 0
    error: str = ""


class Heartbeat:
    """后台定时调用续租函数，任务结束时 stop() 等待线程退出。"""

    def __init__(self, fn: Callable[[], Any], interval_s: float) -> None:
        self._fn = fn
        self._interval = max(0.05, float(interval_s))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                self._fn()
            except Exception:
                continue

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None


def _extract_message(response: Any) -> dict[str, Any] | None:
    if not isinstance(response, dict):
        return None
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    message = choices[0].get("message")
    return message if isinstance(message, dict) else None


def _tool_calls(message: dict[str, Any]) -> list[Any]:
    calls = message.get("tool_calls")
    return calls if isinstance(calls, list) else []


def _assistant_entry(message: dict[str, Any]) -> dict[str, Any]:
    entry: dict[str, Any] = {"role": "assistant", "content": message.get("content") or ""}
    if message.get("tool_calls"):
        entry["tool_calls"] = message["tool_calls"]
    return entry


def _run_tool_calls(tools: SolverTools, calls: list[Any], messages: list[dict[str, Any]]) -> bool:
    """执行模型返回的 tool_calls 并把结果写回 messages；遇到 final_action 返回 True。"""
    for call in calls:
        if not isinstance(call, dict):
            continue
        function = call.get("function") or {}
        name = str(function.get("name") or "")
        raw_arguments = function.get("arguments")
        try:
            if isinstance(raw_arguments, dict):
                arguments: Any = raw_arguments
            elif isinstance(raw_arguments, str) and raw_arguments.strip():
                arguments = json.loads(raw_arguments)
            else:
                arguments = {}
            if not isinstance(arguments, dict):
                raise ValueError("arguments must be an object")
            content = tools.dispatch(name, arguments)
        except (ValueError, json.JSONDecodeError) as exc:
            content = json.dumps({"error": f"invalid arguments for {name}: {exc}"})
        except ToolError as exc:
            content = json.dumps({"error": str(exc)})
        messages.append({"role": "tool", "tool_call_id": str(call.get("id") or ""), "content": content})
        if tools.final_action is not None:
            return True
    return False


def _wrap_up(
    *,
    task_kind: str,
    messages: list[dict[str, Any]],
    model_client: ModelClient,
    tools: SolverTools,
    model_timeout_s: float,
    wrap_timeout_s: float,
    stop_event: threading.Event,
    clock: Callable[[], float],
    turns: int,
    log: Callable[[str], None] | None,
) -> TaskOutcome:
    """超时收尾：只允许调用该任务类型的最终动作工具；仍无结论则按类型兜底（release_intent/noop）。"""
    deadline = clock() + max(1.0, wrap_timeout_s)
    messages.append({"role": "user", "content": prompts.WRAP_PROMPT})
    final_names = (
        {"conclude_fact", "release_intent"}
        if task_kind != "reason"
        else {
            "complete_project",
            "declare_intent",
            "declare_intents",
            "noop",
        }
    )
    wrap_schema = [s for s in tool_schemas(task_kind) if s["function"]["name"] in final_names]
    nudged = False
    while clock() < deadline:
        if stop_event.is_set():
            return TaskOutcome(None, None, turns, "stopped")
        remaining = max(1.0, min(model_timeout_s, deadline - clock()))
        try:
            response = model_client.chat(messages, tools=wrap_schema, tool_choice="auto", timeout_s=remaining)
        except ModelError as exc:
            if log:
                log(f"wrap-up model error: {exc}")
            break
        message = _extract_message(response)
        if message is None:
            break
        messages.append(_assistant_entry(message))
        calls = _tool_calls(message)
        if not calls:
            if nudged:
                break
            nudged = True
            messages.append({"role": "user", "content": prompts.NUDGE_PROMPT})
            continue
        if _run_tool_calls(tools, calls, messages):
            return TaskOutcome(tools.final_action, tools.final_result, turns)
    if task_kind == "reason":
        try:
            tools.dispatch("noop", {})
            return TaskOutcome(tools.final_action or "noop", tools.final_result, turns, "wrap_fallback")
        except ToolError as exc:
            return TaskOutcome(None, None, turns, f"wrap_failed: {exc}")
    try:
        tools.dispatch("release_intent", {"reason": "wrap-up produced no conclusion"})
        return TaskOutcome(tools.final_action or "release", tools.final_result, turns, "wrap_fallback")
    except ToolError as exc:
        return TaskOutcome(None, None, turns, f"wrap_failed: {exc}")


def execute_task(
    *,
    task_kind: str,
    messages: list[dict[str, Any]],
    model_client: ModelClient,
    tools: SolverTools,
    timeout_s: float,
    wrap_timeout_s: float,
    max_turns: int,
    model_timeout_s: float,
    stop_event: threading.Event | None = None,
    clock: Callable[[], float] = time.time,
    log: Callable[[str], None] | None = None,
) -> TaskOutcome:
    """在 timeout/max_turns 内运行工具调用循环；连续无工具调用时 nudge（最多 3 次），到期转 wrap-up。"""
    stop_event = stop_event or threading.Event()
    schema = tool_schemas(task_kind)
    deadline = clock() + max(1.0, timeout_s)
    turns = 0
    nudges = 0
    while clock() < deadline and turns < max_turns:
        if stop_event.is_set():
            return TaskOutcome(None, None, turns, "stopped")
        remaining = max(1.0, min(model_timeout_s, deadline - clock()))
        try:
            response = model_client.chat(messages, tools=schema, tool_choice="auto", timeout_s=remaining)
        except ModelError as exc:
            if log:
                log(f"model error: {exc}")
            stop_event.wait(min(1.0, max(0.0, deadline - clock())))
            continue
        message = _extract_message(response)
        if message is None:
            stop_event.wait(min(1.0, max(0.0, deadline - clock())))
            continue
        turns += 1
        messages.append(_assistant_entry(message))
        calls = _tool_calls(message)
        if not calls:
            nudges += 1
            if nudges > 3:
                break
            messages.append({"role": "user", "content": prompts.NUDGE_PROMPT})
            continue
        nudges = 0
        if _run_tool_calls(tools, calls, messages):
            return TaskOutcome(tools.final_action, tools.final_result, turns)
    if stop_event.is_set():
        return TaskOutcome(None, None, turns, "stopped")
    return _wrap_up(
        task_kind=task_kind,
        messages=messages,
        model_client=model_client,
        tools=tools,
        model_timeout_s=model_timeout_s,
        wrap_timeout_s=wrap_timeout_s,
        stop_event=stop_event,
        clock=clock,
        turns=turns,
        log=log,
    )
