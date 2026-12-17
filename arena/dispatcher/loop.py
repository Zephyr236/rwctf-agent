"""Dispatcher 主循环：观察全 attempt 状态，询问调度 LLM，并把分配落到环境与 solver。

模型失败或输出非法时沿用上一次分配；已解出题（平台确认集合）的分配自动归零。
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
import traceback
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from arena.config import DispatcherConfig
from arena.dispatcher.allocator import SolverAllocator
from arena.dispatcher.envcontrol import OnlineEnvController
from arena.dispatcher.llm import decide
from arena.dispatcher.state import render_state
from arena.gateway import ModelClient, ModelError
from arena.graph.client import GraphClient
from arena.graph.store import BOOTSTRAP_CREATOR, BOOTSTRAP_DESCRIPTION, GraphError
from arena.platform.base import ChallengeMeta
from arena.resources import ResourceProbe


def _is_bootstrap(intent: dict[str, Any]) -> bool:
    return intent.get("description") == BOOTSTRAP_DESCRIPTION and intent.get("creator") == BOOTSTRAP_CREATOR


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Dispatcher:
    """唯一调度者：组合资源探测、图状态、环境控制器与 solver 分配器。"""

    def __init__(
        self,
        *,
        config: DispatcherConfig,
        challenges: list[ChallengeMeta],
        graph: GraphClient,
        model_client: ModelClient,
        probe: ResourceProbe,
        allocator: SolverAllocator,
        env_controller: OnlineEnvController,
        run_started_at: float,
        deadline: float,
        runlog: Callable[[str, dict[str, Any]], None] | None = None,
        dispatcher_json_path: Path | None = None,
        solved_provider: Callable[[], set[str] | None] | None = None,
        clock: Callable[[], float] = time.time,
        log: Callable[[str], None] = print,
    ) -> None:
        self.config = config
        self.challenges = challenges
        self.graph = graph
        self.model_client = model_client
        self.probe = probe
        self.allocator = allocator
        self.env_controller = env_controller
        self.run_started_at = run_started_at
        self.deadline = deadline
        self._runlog = runlog
        self.dispatcher_json_path = dispatcher_json_path
        self.solved_provider = solved_provider
        self.clock = clock
        self.log = log
        self.last_allocation: dict[str, Any] | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _event(self, name: str, payload: dict[str, Any]) -> None:
        if self._runlog is not None:
            self._runlog(name, payload)

    def _graph_state(self, code: str) -> tuple[dict[str, Any], bool, str]:
        """读取单题图摘要（初始态/计数/进行中与最近 Fact）；图错误时返回保守空摘要。"""
        try:
            detail = self.graph.get_project(code)
        except GraphError as exc:
            return (
                {
                    "initial": False,
                    "fact_count": 0,
                    "unclaimed_intents": 0,
                    "working_intents": 0,
                    "reason_active": False,
                    "recent_concluded": 0,
                    "hint_count": 0,
                    "recent_facts": [],
                },
                False,
                str(exc),
            )
        facts = detail["facts"]
        intents = detail["intents"]
        hints = detail["hints"]
        fact_ids = {fact["id"] for fact in facts}
        ordinary = [intent for intent in intents if not _is_bootstrap(intent)]
        initial = fact_ids <= {"origin", "goal"} and not ordinary
        unclaimed = sum(1 for i in intents if i.get("to") is None and i.get("worker") is None)
        working = sum(1 for i in intents if i.get("to") is None and i.get("worker") is not None)
        reason = detail["project"].get("reason")
        reason_active = isinstance(reason, dict) and bool(reason.get("worker"))
        # 除 bootstrap 收尾（i001）外已有探索结论，说明该题正在推进而不是刚建图。
        recent_concluded = sum(1 for i in intents if i.get("to") is not None and i.get("id") != "i001")
        recent = [fact["description"][:160] for fact in facts[-2:]]
        completed = detail["project"]["status"] == "completed"
        return (
            {
                "initial": initial,
                "fact_count": len(facts),
                "unclaimed_intents": unclaimed,
                "working_intents": working,
                "reason_active": reason_active,
                "recent_concluded": recent_concluded,
                "hint_count": len(hints),
                "recent_facts": recent,
            },
            completed,
            "",
        )

    def build_state(self) -> tuple[str, dict[str, Any], set[str]]:
        """采集资源/安全阀/环境/各题图摘要/solver 进程，返回（渲染文本, 状态字典, 已解出题集合）。"""
        try:
            resources = self.probe.snapshot().to_dict()
        except Exception as exc:
            resources = {"available_mb": 0.0, "total_mb": 0.0, "cpu_count": 1, "load1": 0.0, "source": f"error: {exc}"}
        processes = self.allocator.stats()
        counts = self.allocator.running_counts()
        env_states = self.env_controller.state_view()
        try:
            memory_gate = self.allocator.memory_view() if hasattr(self.allocator, "memory_view") else None
        except Exception:
            memory_gate = None
        gateway = None
        health = getattr(self.model_client, "health", None)
        if callable(health):
            try:
                gateway = health()
            except Exception:
                gateway = None
        platform_solved: set[str] = set()
        if self.solved_provider is not None:
            try:
                provided = self.solved_provider()
            except Exception:
                provided = None
            if provided is not None:
                platform_solved = set(provided)
        now = self.clock()
        state: dict[str, Any] = {
            "resources": resources,
            "time": {"elapsed_s": max(0.0, now - self.run_started_at), "remaining_s": max(0.0, self.deadline - now)},
            "solvers": {"count": len(processes), "processes": processes},
            "memory_gate": memory_gate,
            "gateway": gateway,
            "max_online_envs": self.env_controller.max_online,
            "challenges": [],
            "last_allocation": self.last_allocation,
        }
        solved: set[str] = set()
        for challenge in self.challenges:
            graph_state, _completed, error = self._graph_state(challenge.code)
            is_solved = challenge.code in platform_solved
            if is_solved:
                solved.add(challenge.code)
            entry: dict[str, Any] = {
                "code": challenge.code,
                "title": challenge.title,
                "category": challenge.category,
                "online": challenge.online,
                "points": challenge.points,
                "solved": is_solved,
                "graph": graph_state,
                "env": env_states.get(challenge.code) if challenge.online else None,
                "solver_count": counts.get(challenge.code, 0),
                "error": error,
            }
            state["challenges"].append(entry)
        return render_state(state), state, solved

    def _write_dispatcher_json(self, payload: dict[str, Any]) -> None:
        """原子写 dispatcher.json（临时文件 + replace）。"""
        if self.dispatcher_json_path is None:
            return
        path = Path(self.dispatcher_json_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        with contextlib.suppress(OSError):
            tmp.chmod(0o600)
        os.replace(tmp, path)

    def _sticky_envs(
        self,
        proposed: list[str],
        state: dict[str, Any],
        solved: set[str],
        solvers: dict[str, int] | None = None,
    ) -> list[str]:
        """未解出、有实际干活 solver 且仍有活跃 Intent/reason/探索结论的题，其已有环境优先保留。

        若该题当前和拟分配都没有 solver（例如全部 solver 已撤走），则释放其环境，避免阻塞的题白占槽位。
        """
        previous = list((self.last_allocation or {}).get("envs", []))
        entries = {entry["code"]: entry for entry in state.get("challenges", [])}
        sticky: list[str] = []
        for code in previous:
            if code in solved or code in sticky:
                continue
            entry = entries.get(code)
            if not entry or not entry.get("online"):
                continue
            has_worker = int(entry.get("solver_count", 0)) > 0 or int((solvers or {}).get(code, 0)) > 0
            if not has_worker:
                continue
            graph_state = entry.get("graph") or {}
            active = (
                int(graph_state.get("working_intents", 0)) > 0
                or int(graph_state.get("unclaimed_intents", 0)) > 0
                or bool(graph_state.get("reason_active"))
                or int(graph_state.get("recent_concluded", 0)) > 0
            )
            if active:
                sticky.append(code)
        result = list(sticky)
        for code in dict.fromkeys(proposed):
            if code not in result:
                result.append(code)
        return result[: self.env_controller.max_online]

    def _write_env_state(self) -> None:
        """把当前环境状态快照写入 dispatcher.json 同目录的 env-state.json（仅 runner 可读）。"""
        if self.dispatcher_json_path is None:
            return
        path = Path(self.dispatcher_json_path).with_name("env-state.json")
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.env_controller.state_view(), ensure_ascii=False, indent=2), encoding="utf-8")
        with contextlib.suppress(OSError):
            tmp.chmod(0o600)
        os.replace(tmp, path)

    def tick(self) -> dict[str, Any] | None:
        """执行一次调度：构建状态→调模型→校验补全→调和环境与 solver→写 dispatcher.json。"""
        state_text, _state, solved = self.build_state()
        if self.last_allocation is not None:
            # 先用上一次 desired 调和环境，避免模型慢/超时期间环境维护被阻塞。
            self.env_controller.reconcile(self.last_allocation.get("envs", []))
        codes = [challenge.code for challenge in self.challenges]
        online_codes = [challenge.code for challenge in self.challenges if challenge.online]
        allocation = decide(
            self.model_client,
            state_text,
            codes=codes,
            online_codes=online_codes,
            max_envs=self.env_controller.max_online,
            timeout_s=self.config.model_timeout_s,
            log=self.log,
        )
        previous = self.last_allocation or {"solvers": {}, "envs": [], "reason": ""}
        if allocation is None:
            if self.last_allocation is None:
                self._event("dispatcher_no_decision", {"reason": "no previous allocation"})
                return None
            allocation = {
                "solvers": dict(previous["solvers"]),
                "envs": list(previous["envs"]),
                "reason": "reuse previous allocation (invalid or failed model output)",
            }
        else:
            for code in codes:
                if code not in allocation["solvers"]:
                    allocation["solvers"][code] = int(previous["solvers"].get(code, 0))
        proposed_envs = list(allocation["envs"])
        allocation["envs"] = self._sticky_envs(proposed_envs, _state, solved, allocation.get("solvers", {}))
        if allocation["envs"] != proposed_envs:
            self._event(
                "env_sticky_kept",
                {"proposed": proposed_envs, "final": list(allocation["envs"])},
            )
        self.last_allocation = allocation
        self.env_controller.reconcile(allocation["envs"])
        summary = self.allocator.reconcile(allocation["solvers"], solved)
        payload = {
            "ts": _utc_now(),
            "solvers": allocation["solvers"],
            "envs": allocation["envs"],
            "reason": allocation["reason"],
            "applied": summary,
        }
        self._write_dispatcher_json(payload)
        self._write_env_state()
        self._event("dispatcher_decision", payload)
        allocation_text = ", ".join(f"{code[:8]}x{count}" for code, count in allocation["solvers"].items() if count > 0)
        self.log(
            f"  dispatcher: {allocation_text or 'no solvers'} | envs={len(allocation['envs'])} | "
            f"spawned={summary['spawned']} stopped={summary['stopped']} | {allocation['reason'][:120]}"
        )
        return payload

    def _loop(self) -> None:
        """后台循环：按 interval_s 调 tick；异常记录 dispatcher_error 后继续。"""
        while not self._stop.is_set():
            try:
                self.tick()
            except (ModelError, GraphError) as exc:
                self.log(f"dispatcher error: {exc}")
                self._event("dispatcher_error", {"error": str(exc)[:300]})
            except Exception as exc:
                self.log(f"dispatcher unexpected error: {exc}")
                self._event("dispatcher_error", {"error": str(exc)[:300], "traceback": traceback.format_exc()[-1500:]})
            self._stop.wait(self.config.interval_s)

    def start(self) -> None:
        """启动后台线程周期性执行 tick。"""
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """停止后台线程并等待退出。"""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
