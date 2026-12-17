"""Fact–Intent Challenge Graph 的数据模型（与 SQLite 存储/HTTP JSON 结构对应）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Fact:
    """只追加、不可修改的事实节点；origin/goal 为特殊 Fact。"""

    id: str
    description: str

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "description": self.description}


@dataclass(frozen=True)
class Intent:
    """意图/任务边：from_facts 多个来源构成超边，to 为结论 Fact 或 goal；worker 字段表示认领租约。"""

    id: str
    from_facts: tuple[str, ...]
    to: str | None
    description: str
    creator: str
    worker: str | None
    last_heartbeat_at: str | None
    created_at: str
    concluded_at: str | None

    @property
    def status(self) -> str:
        if self.to is not None:
            return "concluded"
        if self.worker is not None:
            return "working"
        return "unclaimed"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "from": list(self.from_facts),
            "to": self.to,
            "description": self.description,
            "creator": self.creator,
            "worker": self.worker,
            "status": self.status,
            "created_at": self.created_at,
            "concluded_at": self.concluded_at,
            "last_heartbeat_at": self.last_heartbeat_at,
        }


@dataclass(frozen=True)
class Hint:
    """只追加的提示节点（由 Dispatcher/envcontrol 自动写入，供 Worker 通过图快照读取）。"""

    id: str
    content: str
    creator: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "content": self.content, "creator": self.creator, "created_at": self.created_at}


@dataclass(frozen=True)
class ProjectReason:
    """项目级 reason 租约（同一时刻最多一个 worker 持有）。"""

    worker: str
    trigger: str
    started_at: str
    last_heartbeat_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "worker": self.worker,
            "trigger": self.trigger,
            "started_at": self.started_at,
            "last_heartbeat_at": self.last_heartbeat_at,
        }


@dataclass(frozen=True)
class ProjectMeta:
    """项目元数据：标题、状态（active/completed）、时间与 reason 租约信息。"""

    id: str
    title: str
    status: str
    bootstrap_enabled: bool
    created_at: str
    reason: ProjectReason | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "status": self.status,
            "bootstrap_enabled": self.bootstrap_enabled,
            "created_at": self.created_at,
            "reason": self.reason.to_dict() if self.reason else None,
        }


@dataclass(frozen=True)
class ProjectDetail:
    """项目详情聚合：project + facts + intents + hints。"""

    project: ProjectMeta
    facts: tuple[Fact, ...]
    intents: tuple[Intent, ...]
    hints: tuple[Hint, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "project": self.project.to_dict(),
            "facts": [fact.to_dict() for fact in self.facts],
            "intents": [intent.to_dict() for intent in self.intents],
            "hints": [hint.to_dict() for hint in self.hints],
        }
