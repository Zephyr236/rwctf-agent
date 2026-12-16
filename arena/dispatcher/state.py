"""Render the Dispatcher's view of the whole attempt as text."""

from __future__ import annotations

from typing import Any


def _fmt_seconds(value: float | None) -> str:
    if value is None:
        return "-"
    return f"{value:.0f}s"


def render_state(state: dict[str, Any]) -> str:
    """把 Dispatcher 状态字典渲染为模型可读文本（资源/安全阀/swap/OOM/时间/环境/图/solver）。"""
    lines: list[str] = []
    resources = state.get("resources") or {}
    solvers = state.get("solvers") or {}
    timing = state.get("time") or {}
    lines.append("## 资源")
    lines.append(
        f"- 可用内存: {resources.get('available_mb', '?')} MB / 总内存: {resources.get('total_mb', '?')} MB "
        f"({resources.get('source', '?')})"
    )
    lines.append(f"- CPU: {resources.get('cpu_count', '?')} 核, load1: {resources.get('load1', '?')}")
    processes = solvers.get("processes") or []
    lines.append(f"- 当前运行 solver 进程数: {solvers.get('count', len(processes))}")
    if processes:
        detail = ", ".join(
            f"{item.get('worker_id')}({item.get('challenge')}, {item.get('rss_mb', 0):.0f}MB)" for item in processes
        )
        lines.append(f"- solver 进程: {detail}")
    lines.append(
        f"- 时间: 已用 {_fmt_seconds(timing.get('elapsed_s'))}, 剩余 {_fmt_seconds(timing.get('remaining_s'))}"
    )
    lines.append(f"- 在线环境并发上限: {state.get('max_online_envs', '?')}")
    swap_total = resources.get("swap_total_mb") or 0
    if swap_total:
        lines.append(
            f"- Swap: 已用 {resources.get('swap_used_mb', 0)} MB / 共 {swap_total} MB（只作应急缓冲，不计入分配预算）"
        )
    if resources.get("oom_kills"):
        lines.append(f"- 容器 OOM 次数: {resources.get('oom_kills')}")
    gate = state.get("memory_gate")
    if gate:
        lines.append(
            f"- 内存安全阀: 预留 {gate.get('reserve_mb', '?')} MB, 每 solver 估算 {gate.get('per_solver_mb', '?')} MB, "
            f"按当前可用内存最多还可新增约 {gate.get('max_new_solvers', '?')} 个 solver"
        )
    gateway = state.get("gateway") or {}
    stats = gateway.get("stats") if isinstance(gateway, dict) else None
    if isinstance(stats, dict):
        lines.append(
            f"- 模型网关: 硬上限 {gateway.get('max_concurrency', '?')}, 当前有效并发 "
            f"{gateway.get('effective_concurrency', gateway.get('max_concurrency', '?'))}, "
            f"在途 {stats.get('in_flight', '?')}, 排队 {stats.get('waiting', '?')}, 请求 {stats.get('requests', '?')}/"
            f"完成 {stats.get('completed', '?')}/错误 {stats.get('errors', '?')}/重试 {stats.get('retries', '?')}/"
            f"限流 {stats.get('rate_limits', 0)}"
        )
    lines.append("")
    lines.append("## 每道题状态")
    for index, challenge in enumerate(state.get("challenges") or [], start=1):
        graph = challenge.get("graph") or {}
        env = challenge.get("env")
        title = challenge.get("title") or ""
        kind = "在线" if challenge.get("online") else "离线"
        status = "已解出" if challenge.get("solved") else "进行中"
        lines.append(
            f"{index}. [{challenge.get('code')}] {title} · {kind} · {challenge.get('category') or '-'} · "
            f"{status} · 当前 solver: {challenge.get('solver_count', 0)}"
        )
        lines.append(
            f"   - 图: 初始态={'是' if graph.get('initial') else '否'}, facts={graph.get('fact_count', 0)}, "
            f"未认领 intent={graph.get('unclaimed_intents', 0)}, 进行中 intent={graph.get('working_intents', 0)}, "
            f"hints={graph.get('hint_count', 0)}"
        )
        recent = graph.get("recent_facts") or []
        if recent:
            lines.append(f"   - 最近 Fact: {' | '.join(recent)}")
        if env:
            lines.append(
                f"   - 环境: {env.get('status')}, 已运行 {_fmt_seconds(env.get('elapsed_s'))}, "
                f"剩余 {_fmt_seconds(env.get('remaining_s'))}, epoch={env.get('epoch', 0)}"
                + (f", 最近错误={env.get('last_error')}" if env.get("last_error") else "")
            )
        if challenge.get("error"):
            lines.append(f"   - 状态读取错误: {challenge.get('error')}")
    last = state.get("last_allocation")
    if last:
        lines.append("")
        lines.append("## 上一次调度")
        lines.append(f"- solvers: {last.get('solvers')}")
        lines.append(f"- envs: {last.get('envs')}")
        lines.append(f"- reason: {last.get('reason', '')}")
    return "\n".join(lines) + "\n"
