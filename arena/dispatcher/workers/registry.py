"""Worker driver 注册表：按 worker.type 取对应 driver。"""

from __future__ import annotations

from arena.dispatcher.workers.adapters import AgentCliDriver, MockDriver
from arena.dispatcher.workers.base import WorkerDriver

_AGENT = AgentCliDriver()
_MOCK = MockDriver()

DRIVERS: dict[str, WorkerDriver] = {
    "agent_cli": _AGENT,
    "mock": _MOCK,
}


def get_driver(name: str) -> WorkerDriver:
    """返回指定 type 的 driver；未知类型抛 ValueError。"""
    if name not in DRIVERS:
        raise ValueError(f"unknown worker driver type: {name!r}")
    return DRIVERS[name]
