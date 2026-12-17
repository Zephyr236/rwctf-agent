"""本项目 Worker CLI driver：以子进程运行单任务 agent，并用 --resume 复用同一 session 收尾。"""

from __future__ import annotations

import sys

from arena.dispatcher.models import WorkerConfig
from arena.dispatcher.workers.base import DriverResult, SeedSessionDriver
from arena.dispatcher.workers.health import HealthResult, http_ping_health


class AgentCliDriver(SeedSessionDriver):
    """对接 arena.worker.cli：execute 新建 session，conclude 用同一 session 继续对话。"""

    type_name = "agent_cli"

    def check_health(self, worker: WorkerConfig, *, timeout: float) -> HealthResult:
        gateway = str(worker.env.get("ARENA_GATEWAY_URL", "")).strip()
        if not gateway:
            return HealthResult(ok=False, status=0, detail="ARENA_GATEWAY_URL missing")
        return http_ping_health(gateway, timeout)

    def build_execute(self, worker: WorkerConfig, prompt: str, session: str | None) -> DriverResult:
        if not session:
            raise ValueError("session is required")
        argv = [
            sys.executable,
            "-m",
            "arena.worker.cli",
            "--session-id",
            session,
            "--prompt",
            prompt,
        ]
        return DriverResult(argv=argv, session=session)

    def build_conclude(self, worker: WorkerConfig, prompt: str, session: str) -> list[str]:
        return [
            sys.executable,
            "-m",
            "arena.worker.cli",
            "--session-id",
            session,
            "--resume",
            "--prompt",
            prompt,
        ]
