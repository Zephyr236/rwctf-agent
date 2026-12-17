"""Mock driver：用子进程按任务 phase 输出可配置 JSON，用于调度/超时/收尾路径测试。"""

from __future__ import annotations

import sys
from pathlib import Path

from arena.dispatcher.models import WorkerConfig
from arena.dispatcher.workers.base import DriverResult, SeedSessionDriver
from arena.dispatcher.workers.health import HealthResult


class MockDriver(SeedSessionDriver):
    """不访问模型；mock_worker 读取 MOCK_<PHASE>_OUTPUT 输出固定文本。"""

    type_name = "mock"

    def check_health(self, worker: WorkerConfig, *, timeout: float) -> HealthResult:
        return HealthResult(ok=True, status=200)

    def _argv(
        self, worker: WorkerConfig, prompt: str, session: str | None = None, *, resume: bool = False
    ) -> list[str]:
        script = Path(__file__).resolve().parent.parent / "mock_worker.py"
        argv = [sys.executable, str(script), "--prompt", prompt]
        if session:
            argv.extend(["--session-id", session])
        if resume:
            argv.append("--resume")
        return argv

    def build_execute(self, worker: WorkerConfig, prompt: str, session: str | None) -> DriverResult:
        return DriverResult(argv=self._argv(worker, prompt, session), session=session)

    def build_conclude(self, worker: WorkerConfig, prompt: str, session: str) -> list[str]:
        return self._argv(worker, prompt, session, resume=True)
