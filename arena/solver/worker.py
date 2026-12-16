"""solver 进程：确定性的图任务循环（bootstrap → 未认领 Intent → 项目 reason 租约）。

模型与工具的具体多轮交互交给 execute_task；本模块只负责认领/释放/收尾与优雅退出。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from arena.gateway import ModelClient
from arena.graph.client import GraphClient
from arena.graph.store import (
    BOOTSTRAP_CREATOR,
    BOOTSTRAP_DESCRIPTION,
    GraphError,
)
from arena.platform.base import PlatformClient
from arena.platform.proxy import SubmitProxyClient
from arena.solver import prompts
from arena.solver.runtime_config import SolverRuntimeConfig
from arena.solver.tasks import Heartbeat, TaskOutcome, execute_task
from arena.solver.tools import SolverTools


def _is_bootstrap_intent(intent: dict[str, Any]) -> bool:
    return intent.get("description") == BOOTSTRAP_DESCRIPTION and intent.get("creator") == BOOTSTRAP_CREATOR


class SolverWorker:
    """单个 solver：持有本地图/模型/平台代理客户端，按项目状态循环执行任务。"""

    def __init__(
        self,
        cfg: SolverRuntimeConfig,
        *,
        graph: GraphClient | None = None,
        model_client: Any = None,
        reason_model_client: Any = None,
        platform: PlatformClient | None = None,
        stop_event: threading.Event | None = None,
        clock: Callable[[], float] = time.time,
        log: Callable[[str], None] = print,
    ) -> None:
        self.cfg = cfg
        self.graph = graph or GraphClient(cfg.graph_url)
        self.model_client = model_client or ModelClient(cfg.gateway_url, cfg.model_name, timeout_s=cfg.model_timeout_s)
        if reason_model_client is not None:
            self.reason_model_client = reason_model_client
        elif model_client is None:
            self.reason_model_client = ModelClient(
                cfg.gateway_url, cfg.model_name, timeout_s=cfg.model_timeout_s, priority=True
            )
        else:
            self.reason_model_client = self.model_client
        self.platform = platform if platform is not None else SubmitProxyClient(cfg.platform_proxy_url)
        self.stop_event = stop_event or threading.Event()
        self.clock = clock
        self.log = log

    def _time_left(self) -> int:
        return int(max(0, self.cfg.attempt_deadline - self.clock()))

    def _task_timeout(self, task_kind: str) -> float:
        base = {
            "bootstrap": self.cfg.task.bootstrap_timeout_s,
            "explore": self.cfg.task.explore_timeout_s,
            "reason": self.cfg.task.reason_timeout_s,
        }[task_kind]
        remaining = max(1.0, self.cfg.attempt_deadline - self.clock())
        return max(1.0, min(base, remaining))

    def _wrap_timeout(self) -> float:
        remaining = max(1.0, self.cfg.attempt_deadline - self.clock())
        return max(1.0, min(self.cfg.task.wrap_timeout_s, remaining))

    def _release_intent_quietly(self, intent_id: str) -> None:
        with contextlib.suppress(GraphError):
            self.graph.release_intent(self.cfg.challenge, intent_id, self.cfg.worker_id)

    def _release_reason_quietly(self) -> None:
        with contextlib.suppress(GraphError):
            self.graph.release_reason(self.cfg.challenge, self.cfg.worker_id)

    def _execute(self, task_kind: str, intent_id: str | None, prompt: str) -> TaskOutcome:
        """创建工具集与心跳执行任务；reason 租约总会释放，bootstrap/explore 未结论时释放 Intent。"""
        tools = SolverTools(
            workdir=self.cfg.workdir,
            challenge=self.cfg.challenge,
            worker_id=self.cfg.worker_id,
            graph=self.graph,
            platform=self.platform,
            intent_id=intent_id,
            task_kind=task_kind,
            config=self.cfg.task,
        )
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": prompts.SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ]
        if task_kind == "reason":
            heartbeat = Heartbeat(
                lambda: self.graph.heartbeat_reason(self.cfg.challenge, self.cfg.worker_id),
                self.cfg.task.heartbeat_interval_s,
            )
        else:
            assert intent_id is not None

            def beat(iid: str = intent_id) -> None:
                self.graph.heartbeat_intent(self.cfg.challenge, iid, self.cfg.worker_id)

            heartbeat = Heartbeat(beat, self.cfg.task.heartbeat_interval_s)
        heartbeat.start()
        try:
            outcome = execute_task(
                task_kind=task_kind,
                messages=messages,
                model_client=self.reason_model_client if task_kind == "reason" else self.model_client,
                tools=tools,
                timeout_s=self._task_timeout(task_kind),
                wrap_timeout_s=self._wrap_timeout(),
                max_turns=self.cfg.task.max_turns,
                model_timeout_s=self.cfg.model_timeout_s,
                stop_event=self.stop_event,
                clock=self.clock,
                log=self.log,
            )
        finally:
            heartbeat.stop()
            tools.close()
        if task_kind == "reason":
            self._release_reason_quietly()
        elif outcome.action is None and intent_id is not None:
            self._release_intent_quietly(intent_id)
        self.log(
            f"[{self.cfg.worker_id}] {task_kind} action={outcome.action} turns={outcome.turns} error={outcome.error}"
        )
        return outcome

    def _run_bootstrap(self, intent_id: str, detail: dict[str, Any]) -> None:
        facts = {fact["id"]: fact["description"] for fact in detail["facts"]}
        hints = [{"content": hint["content"], "creator": hint["creator"]} for hint in detail["hints"]]
        try:
            graph_yaml = str(self.graph.export(self.cfg.challenge, "yaml"))
        except GraphError:
            self._release_intent_quietly(intent_id)
            return
        prompt = prompts.bootstrap_prompt(
            facts.get("origin", ""),
            facts.get("goal", ""),
            json.dumps(hints, ensure_ascii=False),
            graph_yaml,
            self._time_left(),
        )
        self._execute("bootstrap", intent_id, prompt)

    def _run_explore(self, intent_id: str, description: str) -> None:
        try:
            graph_yaml = str(self.graph.export(self.cfg.challenge, "yaml"))
        except GraphError:
            self._release_intent_quietly(intent_id)
            return
        prompt = prompts.explore_prompt(intent_id, description, graph_yaml, self._time_left())
        self._execute("explore", intent_id, prompt)

    def _reason_graph_summary(self, detail: dict[str, Any]) -> str:
        """构建 reason 用的精简图摘要：Fact 描述截断，减少 token 与延迟（完整图可用 read_graph 工具读取）。"""
        lines = ["# 图摘要（完整内容可用 read_graph 查看）"]
        lines.append("## facts")
        for fact in detail["facts"]:
            text = fact["description"].replace("\n", " ")
            if len(text) > 400:
                text = text[:400] + " …"
            lines.append(f"- {fact['id']}: {text}")
        lines.append("## intents")
        for intent in detail["intents"]:
            status = (
                "concluded->" + str(intent.get("to") or "goal")
                if intent.get("to")
                else ("working" if intent.get("worker") else "unclaimed")
            )
            lines.append(f"- {intent['id']} [{status}] {(intent.get('description') or '')[:160]}")
        hints = detail.get("hints") or []
        if hints:
            lines.append("## hints")
            for hint in hints:
                lines.append(f"- {str(hint.get('content') or '')[:200]}")
        return "\n".join(lines)

    def _run_reason(self, detail: dict[str, Any]) -> None:
        graph_yaml = self._reason_graph_summary(detail)
        fact_ids = [fact["id"] for fact in detail["facts"]]
        open_intents = [
            {
                "id": intent["id"],
                "description": intent["description"],
                "worker": intent.get("worker"),
                "status": intent.get("status"),
            }
            for intent in detail["intents"]
            if intent.get("to") is None
        ]
        prompt = prompts.reason_prompt(
            graph_yaml,
            json.dumps(fact_ids, ensure_ascii=False),
            json.dumps(open_intents, ensure_ascii=False),
            self._time_left(),
        )
        self._execute("reason", None, prompt)

    def _step(self) -> str:
        """决定下一步：完成→返回；初始态→bootstrap；有未认领 Intent→认领 explore；否则抢 reason。"""
        detail = self.graph.get_project(self.cfg.challenge)
        project = detail["project"]
        if project["status"] == "completed":
            return "completed"
        facts = detail["facts"]
        intents = detail["intents"]
        fact_ids = {fact["id"] for fact in facts}
        ordinary = [intent for intent in intents if not _is_bootstrap_intent(intent)]
        if fact_ids <= {"origin", "goal"} and not ordinary:
            bootstrap = next((i for i in intents if _is_bootstrap_intent(i)), None)
            if bootstrap is None:
                with contextlib.suppress(GraphError):
                    self.graph.create_intent(self.cfg.challenge, ["origin"], BOOTSTRAP_DESCRIPTION, BOOTSTRAP_CREATOR)
                return "idle"
            try:
                self.graph.heartbeat_intent(self.cfg.challenge, bootstrap["id"], self.cfg.worker_id)
            except GraphError:
                return "idle"
            self._run_bootstrap(bootstrap["id"], detail)
            return "worked"
        unclaimed = [intent for intent in intents if intent.get("to") is None and intent.get("worker") is None]
        for intent in unclaimed:
            try:
                self.graph.heartbeat_intent(self.cfg.challenge, intent["id"], self.cfg.worker_id)
            except GraphError:
                continue
            self._run_explore(intent["id"], intent["description"])
            return "worked"
        try:
            self.graph.claim_reason(self.cfg.challenge, self.cfg.worker_id, "no_unclaimed_intents")
        except GraphError:
            return "idle"
        self._run_reason(detail)
        return "worked"

    def step(self) -> str:
        """执行一步并吞掉 GraphError（记日志返回 idle），避免单题图错误终止进程。"""
        try:
            return self._step()
        except GraphError as exc:
            self.log(f"[{self.cfg.worker_id}] graph error: {exc}")
            return "idle"

    def run(self) -> str:
        """主循环直到 completed、attempt 截止或收到 stop_event；idle 时按配置退避。"""
        while not self.stop_event.is_set():
            if self.clock() >= self.cfg.attempt_deadline:
                return "deadline"
            result = self.step()
            if result == "completed":
                return "completed"
            if result == "idle":
                wait_s = min(self.cfg.task.idle_backoff_s, max(0.0, self.cfg.attempt_deadline - self.clock()))
                self.stop_event.wait(wait_s)
        return "stopped"


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：解析参数、注册 SIGTERM/SIGINT 优雅停止并运行 SolverWorker。"""
    parser = argparse.ArgumentParser(description="Solver worker process")
    parser.add_argument("--challenge", required=True)
    parser.add_argument("--lane", type=int, default=0)
    parser.add_argument("--worker-id", default="")
    parser.add_argument("--workdir", default="")
    args = parser.parse_args(argv)
    worker_id = args.worker_id or f"solver-{args.challenge}-{args.lane}-{os.getpid()}"
    workdir = Path(args.workdir) if args.workdir else Path.cwd()
    cfg = SolverRuntimeConfig.from_env(challenge=args.challenge, worker_id=worker_id, lane=args.lane, workdir=workdir)
    stop_event = threading.Event()

    def handle_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    worker = SolverWorker(cfg, stop_event=stop_event, log=lambda msg: print(msg, flush=True))
    status = worker.run()
    print(f"[{worker_id}] exit: {status}", flush=True)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
