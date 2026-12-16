"""单个 solver 进程的运行配置（全部由 runner 通过环境变量注入）。

配置里只有本地图/网关/平台代理地址与运行参数，不包含平台 token 或模型密钥。
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from arena.config import ConfigError, SolverConfig


@dataclass(frozen=True)
class SolverRuntimeConfig:
    """solver 的挑战、worker/lane、工作目录、本地服务地址与 attempt 截止时间。"""

    challenge: str
    worker_id: str
    lane: int
    workdir: Path
    graph_url: str
    gateway_url: str
    model_name: str
    platform_proxy_url: str
    attempt_deadline: float
    task: SolverConfig = field(default_factory=SolverConfig)
    model_timeout_s: float = 600.0

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        challenge: str,
        worker_id: str,
        lane: int,
        workdir: str | Path,
    ) -> SolverRuntimeConfig:
        """从环境变量解析运行配置；ARENA_* 必需项缺失或数字非法时抛 ConfigError。"""
        env = os.environ if environ is None else environ

        def required(name: str) -> str:
            value = env.get(name, "").strip()
            if not value:
                raise ConfigError(f"missing required environment variable {name}")
            return value

        def number(name: str, default: float) -> float:
            raw = env.get(name, "").strip()
            if not raw:
                return default
            try:
                return float(raw)
            except ValueError as exc:
                raise ConfigError(f"{name} must be a number") from exc

        def integer(name: str, default: int) -> int:
            raw = env.get(name, "").strip()
            if not raw:
                return default
            try:
                return int(raw)
            except ValueError as exc:
                raise ConfigError(f"{name} must be an integer") from exc

        defaults = SolverConfig()
        task = SolverConfig(
            bootstrap_timeout_s=number("ARENA_BOOTSTRAP_TIMEOUT_S", defaults.bootstrap_timeout_s),
            explore_timeout_s=number("ARENA_EXPLORE_TIMEOUT_S", defaults.explore_timeout_s),
            reason_timeout_s=number("ARENA_REASON_TIMEOUT_S", defaults.reason_timeout_s),
            wrap_timeout_s=number("ARENA_WRAP_TIMEOUT_S", defaults.wrap_timeout_s),
            heartbeat_interval_s=number("ARENA_HEARTBEAT_INTERVAL_S", defaults.heartbeat_interval_s),
            max_turns=integer("ARENA_MAX_TURNS", defaults.max_turns),
            bash_auto_bg_s=number("ARENA_BASH_AUTO_BG_S", defaults.bash_auto_bg_s),
            bash_max_timeout_s=number("ARENA_BASH_MAX_TIMEOUT_S", defaults.bash_max_timeout_s),
            idle_backoff_s=number("ARENA_IDLE_BACKOFF_S", defaults.idle_backoff_s),
            jobs_limit=integer("ARENA_JOBS_LIMIT", defaults.jobs_limit),
        )
        task.validate()
        return cls(
            challenge=challenge,
            worker_id=worker_id,
            lane=lane,
            workdir=Path(workdir),
            graph_url=required("ARENA_GRAPH_URL"),
            gateway_url=required("ARENA_GATEWAY_URL"),
            model_name=required("ARENA_MODEL_NAME"),
            platform_proxy_url=required("ARENA_PLATFORM_PROXY_URL"),
            attempt_deadline=number("ARENA_ATTEMPT_DEADLINE", 0.0),
            task=task,
            model_timeout_s=number("ARENA_MODEL_TIMEOUT_S", 600.0),
        )
