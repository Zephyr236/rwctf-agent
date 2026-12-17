"""Dispatcher 运行期配置与任务状态数据类（对齐 Cairn 的 runtime/tasks/workers 分段）。"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class TasksConfig:
    """三类任务的超时与 reason 新 Intent 上限（全部由环境注入）。"""

    bootstrap_timeout_s: float = 900.0
    bootstrap_conclude_timeout_s: float = 180.0
    reason_timeout_s: float = 180.0
    reason_max_intents: int = 3
    explore_timeout_s: float = 900.0
    explore_conclude_timeout_s: float = 180.0
    solve_timeout_s: float = 1800.0

    def validate(self) -> None:
        for name in (
            "bootstrap_timeout_s",
            "bootstrap_conclude_timeout_s",
            "reason_timeout_s",
            "explore_timeout_s",
            "explore_conclude_timeout_s",
            "solve_timeout_s",
        ):
            if float(getattr(self, name)) <= 0:
                raise ValueError(f"{name} must be positive")
        if int(self.reason_max_intents) < 1:
            raise ValueError("reason_max_intents must be at least 1")


@dataclass(frozen=True)
class RuntimeConfig:
    """Dispatcher 调度节拍、全局/单项目并发上限与 Worker 健康检查设置。"""

    interval_s: float = 3.0
    max_workers: int = 8
    max_running_projects: int = 0
    max_project_workers: int = 4
    healthcheck_timeout_s: float = 20.0
    worker_healthcheck: str = "startup_only"
    prompt_group: str = "default"
    unhealthy_retry_s: float = 5.0
    rejected_retry_s: float = 5.0
    env_slot_max_s: float = 0.0
    persistent_solver: bool = False
    platform_check_s: float = 10.0

    def validate(self) -> None:
        for name in (
            "interval_s",
            "healthcheck_timeout_s",
            "unhealthy_retry_s",
            "rejected_retry_s",
            "platform_check_s",
        ):
            if float(getattr(self, name)) <= 0:
                raise ValueError(f"{name} must be positive")
        for name in ("max_workers", "max_project_workers"):
            if int(getattr(self, name)) < 1:
                raise ValueError(f"{name} must be at least 1")
        if int(self.max_running_projects) < 0:
            raise ValueError("max_running_projects must not be negative (0 means all)")
        if float(self.env_slot_max_s) < 0:
            raise ValueError("env_slot_max_s must not be negative (0 disables rotation)")
        if self.worker_healthcheck not in ("startup_and_task", "startup_only", "disabled"):
            raise ValueError(f"unsupported worker_healthcheck: {self.worker_healthcheck!r}")
        if not self.prompt_group.strip():
            raise ValueError("prompt_group must not be empty")


@dataclass(frozen=True)
class WorkerConfig:
    """一个 Worker 池（独立 LLM 并发配额单元）的配置。"""

    name: str
    type: str = "agent_cli"
    task_types: tuple[str, ...] = ("bootstrap", "reason", "explore", "solve")
    max_running: int = 1
    priority: int = 0
    env: dict[str, str] = field(default_factory=dict)

    def validate(self) -> None:
        if not self.name.strip():
            raise ValueError("worker name must not be empty")
        if not self.task_types:
            raise ValueError("worker task_types must not be empty")
        allowed = {"bootstrap", "reason", "explore", "solve"}
        if any(item not in allowed for item in self.task_types):
            raise ValueError("unsupported worker task type")
        if int(self.max_running) < 1:
            raise ValueError("worker max_running must be at least 1")
        if int(self.priority) < 0:
            raise ValueError("worker priority must not be negative")


@dataclass(slots=True)
class RunningTask:
    """Dispatcher 正在跟踪的一个运行中任务（future 映射值）。"""

    project_id: str
    task_type: str
    worker_name: str
    cancellation: object
    intent_id: str | None = None
    fact_count: int | None = None
    hint_count: int | None = None
    open_intent_count: int | None = None


@dataclass(slots=True)
class ReasonCheckpoint:
    """上一次成功 reason 时的图态势快照，用于只在出现新态势时重触发 reason。"""

    fact_count: int
    hint_count: int
    open_intent_count: int


@dataclass(frozen=True)
class DispatchSettings:
    """Dispatcher 的完整运行配置（runtime + tasks + workers）。"""

    runtime: RuntimeConfig = field(default_factory=RuntimeConfig)
    tasks: TasksConfig = field(default_factory=TasksConfig)
    workers: tuple[WorkerConfig, ...] = ()

    def validate(self) -> None:
        self.runtime.validate()
        self.tasks.validate()
        if not self.workers:
            raise ValueError("at least one worker must be configured")
        names: set[str] = set()
        for worker in self.workers:
            worker.validate()
            if worker.name in names:
                raise ValueError(f"duplicate worker name: {worker.name!r}")
            names.add(worker.name)
