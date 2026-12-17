"""Worker driver 抽象：构造执行/收尾命令、session 与响应文本提取。"""

from __future__ import annotations

import abc
import uuid
from dataclasses import dataclass

from arena.dispatcher.models import WorkerConfig
from arena.dispatcher.workers.health import HealthResult


@dataclass(slots=True)
class DriverResult:
    """一次 Worker 调用的命令与 session。"""

    argv: list[str]
    session: str | None = None


class WorkerDriver(abc.ABC):
    """Worker CLI driver 接口（对齐 Cairn 的 claudecode/codex/pi driver）。"""

    type_name: str

    def supports_conclude(self) -> bool:
        return True

    def prepare_session(self) -> str | None:
        return None

    @abc.abstractmethod
    def check_health(self, worker: WorkerConfig, *, timeout: float) -> HealthResult:
        """检查该 Worker 的模型配置是否可用。"""
        raise NotImplementedError

    @abc.abstractmethod
    def build_execute(self, worker: WorkerConfig, prompt: str, session: str | None) -> DriverResult:
        """构造主阶段执行命令；session 为 prepare_session() 返回的会话 id，可为 None。

        需要会话的 driver 在 session 缺失时应抛 ValueError；返回 DriverResult(argv/env)。
        """
        raise NotImplementedError

    @abc.abstractmethod
    def build_conclude(self, worker: WorkerConfig, prompt: str, session: str) -> list[str]:
        """构造收尾阶段命令；session 必须复用 prepare_session() 的会话 id，返回 argv（实现可加 --resume）。"""
        raise NotImplementedError

    def build_resume(self, worker: WorkerConfig, prompt: str, session: str) -> list[str]:
        """构造恢复既有会话的命令；默认与 conclude 一致（同 --session-id + --resume）。"""
        return self.build_conclude(worker, prompt, session)

    def extract_session(self, session: str | None, stdout: str, stderr: str) -> str | None:
        return session

    def extract_response_text(self, stdout: str, stderr: str) -> str:
        return stdout


class SeedSessionDriver(WorkerDriver):
    """预先生成 uuid session id 的 driver（本项目的 Worker CLI 与 mock 共用）。"""

    def prepare_session(self) -> str | None:
        return str(uuid.uuid4())
