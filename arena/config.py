"""环境配置：全部通过注入的环境变量读取，不写死环境相关数值（INV-13）。

模型白名单、平台限额、凭据来源、任务超时、Dispatcher 并发与 Worker 配置都属于环境变量。
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from arena.dispatcher.models import DispatchSettings, RuntimeConfig, TasksConfig, WorkerConfig

RUN_MODES = ("local-interactive", "hosted")
PROBE_MODES = ("host", "cgroup")


class ConfigError(ValueError):
    """Raised when the injected configuration is missing or invalid."""


@dataclass(frozen=True)
class ModelConfig:
    """模型接入配置；allowed_models 为白名单（INV-1），api_key 不进入 repr 与 public_view。

    max_concurrency 是环境注入的硬上限；initial_concurrency=0 表示从硬上限起步，否则为网关自适应并发初值。
    """

    name: str
    base_url: str
    api_key: str = field(repr=False)
    allowed_models: tuple[str, ...] = ()
    timeout_s: float = 600.0
    max_concurrency: int = 8
    max_retries: int = 3
    retry_backoff_s: float = 1.0
    extra_headers: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    initial_concurrency: int = 0

    def validate(self) -> None:
        if not self.name.strip():
            raise ConfigError("model name is empty")
        if not self.base_url.strip():
            raise ConfigError("model base url is empty")
        if not self.api_key:
            raise ConfigError("model api key is missing")
        if not self.allowed_models:
            raise ConfigError("allowed models list is empty")
        if self.name not in self.allowed_models:
            raise ConfigError(f"model {self.name!r} is not in the allowed models list")
        if self.timeout_s <= 0:
            raise ConfigError("model timeout must be positive")
        if self.max_concurrency < 1:
            raise ConfigError("model max concurrency must be at least 1")
        if self.max_retries < 0:
            raise ConfigError("model max retries must not be negative")
        if self.initial_concurrency < 0 or self.initial_concurrency > self.max_concurrency:
            raise ConfigError("model initial concurrency must be between 0 and max concurrency")

    def public_view(self) -> dict[str, object]:
        return {
            "name": self.name,
            "base_url": self.base_url,
            "allowed_models": list(self.allowed_models),
            "timeout_s": self.timeout_s,
            "max_concurrency": self.max_concurrency,
            "max_retries": self.max_retries,
            "initial_concurrency": self.initial_concurrency,
        }


@dataclass(frozen=True)
class Limits:
    """平台限制（来自平台元数据/注入配置，INV-7）：在线并发、环境时长、attempt 时长（秒）。"""

    max_online_envs: int
    env_duration_s: float
    attempt_duration_s: float

    def validate(self) -> None:
        if self.max_online_envs < 0:
            raise ConfigError("max online envs must not be negative")
        if self.env_duration_s < 0:
            raise ConfigError("env duration must not be negative (0 means no expiry, rely on platform)")
        if self.attempt_duration_s <= 0:
            raise ConfigError("attempt duration must be positive")


@dataclass(frozen=True)
class WorkerCliConfig:
    """Worker CLI 进程内部工具参数（bash 自动转后台、后台 job 上限、最大轮数）。"""

    max_turns: int = 200
    bash_auto_bg_s: float = 45.0
    bash_max_timeout_s: float = 120.0
    jobs_limit: int = 4

    def validate(self) -> None:
        for name in ("bash_auto_bg_s", "bash_max_timeout_s"):
            if float(getattr(self, name)) <= 0:
                raise ConfigError(f"{name} must be positive")
        if self.max_turns < 1:
            raise ConfigError("max_turns must be at least 1")
        if self.jobs_limit < 1:
            raise ConfigError("jobs_limit must be at least 1")


@dataclass(frozen=True)
class EnvConfig:
    """一次运行的全部注入配置；public_view 只输出脱敏信息。"""

    run_mode: str
    solver_api_base: str
    solver_token: str = field(repr=False)
    model: ModelConfig
    limits: Limits
    tasks: TasksConfig
    runtime: RuntimeConfig
    worker: WorkerConfig
    worker_cli: WorkerCliConfig = field(default_factory=WorkerCliConfig)
    env_retry_s: float = 10.0
    close_grace_s: float = 15.0
    solver_uid: int | None = None
    solver_gid: int | None = None
    resource_probe: str = "host"
    runs_dir: str = "runs"

    def validate(self) -> None:
        if self.run_mode not in RUN_MODES:
            raise ConfigError(f"unsupported run mode {self.run_mode!r}")
        if not self.solver_api_base.strip():
            raise ConfigError("solver api base is empty")
        if not self.solver_token:
            raise ConfigError("solver token is missing")
        if self.resource_probe not in PROBE_MODES:
            raise ConfigError(f"unsupported resource probe {self.resource_probe!r}")
        if not self.runs_dir.strip():
            raise ConfigError("runs dir is empty")
        if self.env_retry_s <= 0 or self.close_grace_s <= 0:
            raise ConfigError("env retry/close grace must be positive")
        if self.solver_uid is not None and self.solver_uid <= 0:
            raise ConfigError("solver_uid must be positive when set")
        if self.solver_gid is not None and self.solver_gid <= 0:
            raise ConfigError("solver_gid must be positive when set")
        self.model.validate()
        self.limits.validate()
        self.worker_cli.validate()
        try:
            self.runtime.validate()
            self.tasks.validate()
            self.worker.validate()
            DispatchSettings(runtime=self.runtime, tasks=self.tasks, workers=(self.worker,)).validate()
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc

    def dispatch_settings(self, workers: tuple[WorkerConfig, ...] | None = None) -> DispatchSettings:
        """构建 Dispatcher 运行配置（Worker 可带运行时环境覆盖）。"""
        return DispatchSettings(runtime=self.runtime, tasks=self.tasks, workers=workers or (self.worker,))

    def public_view(self) -> dict[str, object]:
        return {
            "run_mode": self.run_mode,
            "solver_api_base": self.solver_api_base,
            "solver_token_present": bool(self.solver_token),
            "model": self.model.public_view(),
            "limits": {
                "max_online_envs": self.limits.max_online_envs,
                "env_duration_s": self.limits.env_duration_s,
                "attempt_duration_s": self.limits.attempt_duration_s,
            },
            "runtime": {
                "interval_s": self.runtime.interval_s,
                "max_workers": self.runtime.max_workers,
                "max_project_workers": self.runtime.max_project_workers,
                "worker_healthcheck": self.runtime.worker_healthcheck,
            },
            "tasks": {
                "bootstrap_timeout_s": self.tasks.bootstrap_timeout_s,
                "reason_timeout_s": self.tasks.reason_timeout_s,
                "explore_timeout_s": self.tasks.explore_timeout_s,
                "reason_max_intents": self.tasks.reason_max_intents,
            },
            "resource_probe": self.resource_probe,
            "runs_dir": self.runs_dir,
        }


def _required(environ: Mapping[str, str], name: str) -> str:
    value = environ.get(name, "").strip()
    if not value:
        raise ConfigError(f"missing required environment variable {name}")
    return value


def _secret(environ: Mapping[str, str], name: str, file_name: str) -> str:
    value = environ.get(name, "").strip()
    if value:
        return value
    path = environ.get(file_name, "").strip()
    if not path:
        raise ConfigError(f"missing {name} or {file_name}")
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ConfigError(f"cannot read {file_name}: {exc}") from exc


def _float(environ: Mapping[str, str], name: str, default: float) -> float:
    raw = environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number") from exc


def _int(environ: Mapping[str, str], name: str, default: int) -> int:
    raw = environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer") from exc


def _optional_int(environ: Mapping[str, str], name: str) -> int | None:
    raw = environ.get(name, "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer") from exc


def _extra_headers(environ: Mapping[str, str], name: str) -> tuple[tuple[str, str], ...]:
    raw = environ.get(name, "").strip()
    if not raw:
        return ()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{name} must be a JSON object") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{name} must be a JSON object")
    headers: list[tuple[str, str]] = []
    for key, value in data.items():
        if not isinstance(key, str) or not isinstance(value, str) or not key.strip():
            raise ConfigError(f"{name} keys/values must be strings")
        headers.append((key.strip(), value))
    return tuple(headers)


def _required_float(environ: Mapping[str, str], name: str) -> float:
    raw = _required(environ, name)
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number") from exc


def _required_int(environ: Mapping[str, str], name: str) -> int:
    raw = _required(environ, name)
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer") from exc


def _bool(env: Mapping[str, str], name: str, default: bool = False) -> bool:
    raw = env.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _load_runtime(env: Mapping[str, str], model: ModelConfig) -> RuntimeConfig:
    max_workers = _int(env, "ARENA_MAX_WORKERS", model.max_concurrency)
    return RuntimeConfig(
        interval_s=_float(env, "ARENA_DISPATCH_INTERVAL_S", 3.0),
        max_workers=max_workers,
        max_running_projects=_int(env, "ARENA_MAX_RUNNING_PROJECTS", 0),
        max_project_workers=_int(env, "ARENA_MAX_PROJECT_WORKERS", 4),
        healthcheck_timeout_s=_float(env, "ARENA_HEALTHCHECK_TIMEOUT_S", 20.0),
        worker_healthcheck=env.get("ARENA_WORKER_HEALTHCHECK", "startup_only").strip() or "startup_only",
        prompt_group=env.get("ARENA_PROMPT_GROUP", "default").strip() or "default",
        unhealthy_retry_s=_float(env, "ARENA_UNHEALTHY_RETRY_S", 5.0),
        rejected_retry_s=_float(env, "ARENA_REJECTED_RETRY_S", 5.0),
        env_slot_max_s=_float(env, "ARENA_ENV_SLOT_MAX_S", 0.0),
        persistent_solver=_bool(env, "ARENA_PERSISTENT_SOLVER", False),
        platform_check_s=_float(env, "ARENA_PLATFORM_CHECK_S", 10.0),
    )


def _load_tasks(env: Mapping[str, str]) -> TasksConfig:
    wrap_default = _float(env, "ARENA_WRAP_TIMEOUT_S", 180.0)
    return TasksConfig(
        bootstrap_timeout_s=_float(env, "ARENA_BOOTSTRAP_TIMEOUT_S", 900.0),
        bootstrap_conclude_timeout_s=_float(env, "ARENA_BOOTSTRAP_CONCLUDE_TIMEOUT_S", wrap_default),
        reason_timeout_s=_float(env, "ARENA_REASON_TIMEOUT_S", 180.0),
        reason_max_intents=_int(env, "ARENA_REASON_MAX_INTENTS", 3),
        explore_timeout_s=_float(env, "ARENA_EXPLORE_TIMEOUT_S", 900.0),
        explore_conclude_timeout_s=_float(env, "ARENA_EXPLORE_CONCLUDE_TIMEOUT_S", wrap_default),
        solve_timeout_s=_float(env, "ARENA_SOLVE_TIMEOUT_S", 1800.0),
    )


def _load_worker(env: Mapping[str, str], runtime: RuntimeConfig) -> WorkerConfig:
    return WorkerConfig(
        name=env.get("ARENA_WORKER_NAME", "arena-agent").strip() or "arena-agent",
        type=env.get("ARENA_WORKER_TYPE", "agent_cli").strip() or "agent_cli",
        max_running=_int(env, "ARENA_WORKER_MAX_RUNNING", runtime.max_workers),
        priority=_int(env, "ARENA_WORKER_PRIORITY", 0),
    )


def load_env_config(environ: Mapping[str, str] | None = None) -> EnvConfig:
    """从环境变量加载并校验配置；缺少必需项或校验失败时抛 ConfigError。"""
    env = os.environ if environ is None else environ
    model_name = _required(env, "ARENA_MODEL_NAME")
    allowed_raw = env.get("ARENA_ALLOWED_MODELS", "").strip()
    if not allowed_raw:
        raise ConfigError("missing required environment variable ARENA_ALLOWED_MODELS")
    allowed = tuple(item.strip() for item in allowed_raw.split(",") if item.strip())
    model = ModelConfig(
        name=model_name,
        base_url=_required(env, "ARENA_MODEL_BASE_URL"),
        api_key=_secret(env, "ARENA_MODEL_API_KEY", "ARENA_MODEL_API_KEY_FILE"),
        allowed_models=allowed,
        timeout_s=_float(env, "ARENA_MODEL_TIMEOUT_S", 600.0),
        max_concurrency=_int(env, "ARENA_MODEL_MAX_CONCURRENCY", 8),
        max_retries=_int(env, "ARENA_MODEL_MAX_RETRIES", 3),
        retry_backoff_s=_float(env, "ARENA_MODEL_RETRY_BACKOFF_S", 1.0),
        extra_headers=_extra_headers(env, "ARENA_MODEL_EXTRA_HEADERS"),
        initial_concurrency=_int(env, "ARENA_MODEL_INITIAL_CONCURRENCY", 0),
    )
    limits = Limits(
        max_online_envs=_required_int(env, "ARENA_MAX_ONLINE_ENVS"),
        env_duration_s=_required_float(env, "ARENA_ENV_DURATION_S"),
        attempt_duration_s=_required_float(env, "ARENA_ATTEMPT_DURATION_S"),
    )
    runtime = _load_runtime(env, model)
    tasks = _load_tasks(env)
    worker = _load_worker(env, runtime)
    worker_cli = WorkerCliConfig(
        max_turns=_int(env, "ARENA_MAX_TURNS", 200),
        bash_auto_bg_s=_float(env, "ARENA_BASH_AUTO_BG_S", 45.0),
        bash_max_timeout_s=_float(env, "ARENA_BASH_MAX_TIMEOUT_S", 120.0),
        jobs_limit=_int(env, "ARENA_JOBS_LIMIT", 4),
    )
    config = EnvConfig(
        run_mode=env.get("ARENA_RUN_MODE", "local-interactive").strip(),
        solver_api_base=_required(env, "ARENA_SOLVER_API_BASE"),
        solver_token=_secret(env, "ARENA_SOLVER_TOKEN", "ARENA_SOLVER_TOKEN_FILE"),
        model=model,
        limits=limits,
        tasks=tasks,
        runtime=runtime,
        worker=worker,
        worker_cli=worker_cli,
        env_retry_s=_float(env, "ARENA_ENV_RETRY_S", 10.0),
        close_grace_s=_float(env, "ARENA_CLOSE_GRACE_S", 15.0),
        solver_uid=_required_int(env, "ARENA_SOLVER_UID"),
        solver_gid=_optional_int(env, "ARENA_SOLVER_GID"),
        resource_probe=env.get("ARENA_RESOURCE_PROBE", "host").strip(),
        runs_dir=env.get("ARENA_RUNS_DIR", "runs").strip() or "runs",
    )
    config.validate()
    return config
